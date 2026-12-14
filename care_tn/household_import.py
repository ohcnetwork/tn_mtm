"""Bulk upsert of PDS households, their member patients and facility links.

Payloads name organizations by LGD source key (``lgd:body:6425``) or Care UUID, and
facilities by ``extensions.core.slug`` or Care UUID. The same payload therefore
works on any Care instance that has run ``import_tn_lsg`` and
``import_tn_facilities``.

Households are identified by the same keyed hashes as the PDS lookup screens, so a
later ration-card lookup in the UI finds the imported household and its members.
"""

import time
from collections import Counter
from uuid import UUID

from django.conf import settings
from django.db import IntegrityError, transaction
from rest_framework import serializers
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.status import HTTP_503_SERVICE_UNAVAILABLE

from care.emr.locks.billing import PatientCreateLock
from care.emr.models.organization import Organization
from care.emr.models.patient import Patient
from care.emr.resources.patient.spec import GenderChoices
from care.facility.models.facility import Facility
from care.security.authorization import AuthorizationHandler
from care.security.permissions.patient import PatientPermissions
from care.utils.lock import ObjectLocked
from care_tn.identifiers import set_smart_card, smart_card_config
from care_tn.models import (
    HOUSEHOLD_TAG_MAX_LENGTH,
    Household,
    PatientPrimaryFacility,
    PDSHouseholdMember,
    normalize_household_tag,
    normalize_shop_code,
    refresh_family_head,
)
from care_tn.pds_households import (
    MAX_ADDRESS_LENGTH,
    MAX_MEMBERS,
    MAX_RELATIONSHIP_LENGTH,
)
from care_tn.pds_import import (
    PDS_DETAIL_FIELDS,
    PDSImportConflict,
    apply_pds_details,
    complete_members,
    family_source_key,
    identity_secret,
    member_source_key,
    normalize_phone,
    save_members,
)
from care_tn.permissions import HouseholdPermissions
from care_tn.provider_errors import HouseholdProviderUnavailable
from care_tn.ration_shops import facility_shops
from care_tn.serializers import HouseholdSerializer

MAX_BATCH = 200
MAX_TAGS = 20
MAX_REFERENCES = 2000
LOCK_WAIT_SECONDS = 10
LOCK_RETRY_DELAY = 0.2
IMPORT_PERMISSIONS = (
    HouseholdPermissions.can_import_tn_households.name,
    PatientPermissions.can_create_patient.name,
    PatientPermissions.can_list_patients.name,
)
# Item outcomes. Only `busy` is worth retrying unchanged.
STATUSES = (
    "created",
    "updated",
    "unchanged",
    "invalid",
    "forbidden",
    "conflict",
    "busy",
    "error",
)
UNSET = object()


class SmartCardIdentifierUnavailable(APIException):
    status_code = HTTP_503_SERVICE_UNAVAILABLE
    default_detail = (
        "The smart card patient identifier is not configured. "
        "Run `python manage.py create_tn_patient_identifiers`."
    )
    default_code = "smart_card_identifier_unavailable"


class ImportMemberSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=settings.PATIENT_NAME_MAX_LENGTH)
    gender = serializers.ChoiceField(choices=[gender.value for gender in GenderChoices])
    date_of_birth = serializers.DateField()
    phone_number = serializers.CharField(
        max_length=30, required=False, allow_blank=True, default=""
    )
    relationship = serializers.CharField(
        max_length=MAX_RELATIONSHIP_LENGTH,
        required=False,
        allow_blank=True,
        default="",
    )
    name_tamil = serializers.CharField(
        max_length=200, required=False, allow_blank=True, default=""
    )


class ImportHouseholdSerializer(serializers.Serializer):
    ref = serializers.CharField(max_length=100)
    card_number = serializers.RegexField(
        r"\A[0-9]{12}\Z",
        max_length=12,
        error_messages={"invalid": "Enter the ration card number as 12 digits."},
    )
    organization = serializers.CharField(max_length=200)
    facility = serializers.CharField(max_length=200, required=False, allow_null=True)
    address = serializers.CharField(max_length=MAX_ADDRESS_LENGTH)
    village_name = serializers.CharField(
        max_length=200, required=False, allow_blank=True
    )
    taluk_name = serializers.CharField(max_length=200, required=False, allow_blank=True)
    district_name = serializers.CharField(
        max_length=200, required=False, allow_blank=True
    )
    ration_shop_code = serializers.CharField(
        max_length=20, required=False, allow_blank=True
    )
    phone_number = serializers.CharField(
        max_length=30, required=False, allow_blank=True, default=""
    )
    pincode = serializers.RegexField(
        r"\A[1-9][0-9]{5}\Z", required=False, allow_null=True, default=None
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=HOUSEHOLD_TAG_MAX_LENGTH),
        required=False,
        max_length=MAX_TAGS,
        default=list,
    )
    members = ImportMemberSerializer(
        many=True, allow_empty=False, max_length=MAX_MEMBERS
    )

    def validate_ration_shop_code(self, value):
        return normalize_shop_code(value)


class HouseholdImportRequestSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField(default=True)
    move = serializers.BooleanField(
        default=False,
        help_text="Move a household found in another organization to the given one.",
    )
    update_address = serializers.BooleanField(
        default=False,
        help_text="Replace the address of existing households. New households always use it.",
    )
    households = serializers.ListField(
        child=serializers.DictField(), allow_empty=False, max_length=MAX_BATCH
    )


class HouseholdImportItemResultSerializer(serializers.Serializer):
    ref = serializers.CharField()
    status = serializers.ChoiceField(choices=STATUSES)
    household = serializers.UUIDField(allow_null=True)
    patients_created = serializers.IntegerField()
    members_matched = serializers.IntegerField()
    members_updated = serializers.IntegerField()
    primary_facilities_set = serializers.IntegerField()
    identifiers_set = serializers.IntegerField()
    detail = serializers.JSONField(allow_null=True)


class HouseholdImportResultSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField()
    summary = serializers.DictField(child=serializers.IntegerField())
    results = HouseholdImportItemResultSerializer(many=True)


class ImportReferencesRequestSerializer(serializers.Serializer):
    organizations = serializers.ListField(
        child=serializers.CharField(max_length=200),
        max_length=MAX_REFERENCES,
        default=list,
    )
    facilities = serializers.ListField(
        child=serializers.CharField(max_length=200),
        max_length=MAX_REFERENCES,
        default=list,
    )


class ItemError(Exception):
    def __init__(self, status, detail):
        super().__init__(status)
        self.status = status
        self.detail = detail


def _uuid(value):
    try:
        return UUID(value)
    except ValueError:
        return None


def resolve_organization(ref):
    organizations = Organization.objects.filter(org_type="govt", active=True)
    if ref.startswith("lgd:"):
        organizations = organizations.filter(metadata__care_tn_geography__key=ref)
    elif uuid := _uuid(ref):
        organizations = organizations.filter(external_id=uuid)
    else:
        return None
    matches = list(organizations[:2])
    return matches[0] if len(matches) == 1 else None


def resolve_facility(ref):
    facilities = Facility.objects.all()
    if uuid := _uuid(ref):
        facilities = facilities.filter(external_id=uuid)
    else:
        facilities = facilities.filter(extensions__core__slug=ref)
    matches = list(facilities[:2])
    return matches[0] if len(matches) == 1 else None


def has_import_access(user, organization=None):
    """Whether the user can bulk import into the organization, or anywhere."""
    handler = AuthorizationHandler()
    organizations = (
        [organization.pk, *organization.parent_cache] if organization else None
    )
    return all(
        handler.check_permission_in_organization([permission], user, organizations)
        for permission in IMPORT_PERMISSIONS
    )


def describe_references(data):
    organizations = {}
    for ref in dict.fromkeys(data["organizations"]):
        organization = resolve_organization(ref)
        organizations[ref] = organization and {
            "id": organization.external_id,
            "name": organization.name,
            "type": organization.metadata.get("govt_org_type"),
        }
    facilities = {}
    for ref in dict.fromkeys(data["facilities"]):
        facility = resolve_facility(ref)
        facilities[ref] = facility and {
            "id": facility.external_id,
            "name": facility.name,
        }
    try:
        identity_secret()
        identity_configured = True
    except HouseholdProviderUnavailable:
        identity_configured = False
    return {
        "organizations": organizations,
        "facilities": facilities,
        "pds_identity_key_configured": identity_configured,
        "smart_card_identifier_configured": smart_card_config() is not None,
    }


def acquire_patient_lock():
    # Care's patient creation lock fails at once when held, so wait briefly.
    lock = PatientCreateLock()
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            lock.acquire()
        except ObjectLocked:
            if time.monotonic() >= deadline:
                raise ItemError(
                    "busy", "Another patient registration is in progress. Retry."
                ) from None
            time.sleep(LOCK_RETRY_DELAY)
        else:
            return lock


def result(ref, status, household=None, counts=None, primary=0, detail=None):
    counts = counts or {}
    return {
        "ref": ref,
        "status": status,
        "identifiers_set": counts.get("identifiers", 0),
        "household": household.external_id if household else None,
        "patients_created": counts.get("created", 0),
        "members_matched": counts.get("matched", 0),
        "members_updated": counts.get("member_updated", 0),
        "primary_facilities_set": primary,
        "detail": detail,
    }


class HouseholdImporter:
    def __init__(self, user, *, dry_run=True, move=False, update_address=False):
        self.user = user
        self.dry_run = dry_run
        self.move = move
        self.update_address = update_address
        self.secret = identity_secret()
        self.smart_card = smart_card_config()
        if self.smart_card is None:
            raise SmartCardIdentifierUnavailable
        self.organizations = {}
        self.facilities = {}
        self.access = {}
        self.shops = {}

    def run(self, items):
        if not self.dry_run:
            return [self.import_item(item) for item in items]
        # A dry run does all the work, then discards it.
        with transaction.atomic():
            results = [self.import_item(item) for item in items]
            transaction.set_rollback(True)
        return results

    def organization(self, ref):
        if ref not in self.organizations:
            self.organizations[ref] = resolve_organization(ref)
        organization = self.organizations[ref]
        if organization is None:
            raise ItemError(
                "invalid", {"organization": ["Unknown or ambiguous organization."]}
            )
        return organization

    def facility(self, ref):
        if ref not in self.facilities:
            self.facilities[ref] = resolve_facility(ref)
        facility = self.facilities[ref]
        if facility is None:
            raise ItemError("invalid", {"facility": ["Unknown or ambiguous facility."]})
        return facility

    def check_ration_shop(self, facility, code):
        # A household joins a facility only through a shop that facility serves.
        if facility.pk not in self.shops:
            self.shops[facility.pk] = facility_shops(facility)
        shops = self.shops[facility.pk]
        if not code:
            raise ItemError(
                "invalid",
                {"ration_shop_code": ["Required to link the household to a facility."]},
            )
        if code not in shops:
            raise ItemError(
                "invalid",
                {
                    "ration_shop_code": [
                        f"Shop {code} is not mapped to {facility.name}."
                    ]
                },
            )

    def check_access(self, organization):
        if organization.pk not in self.access:
            self.access[organization.pk] = has_import_access(self.user, organization)
        if not self.access[organization.pk]:
            raise ItemError(
                "forbidden",
                f"You cannot import households into {organization.name}.",
            )

    def import_item(self, raw):
        ref = str(raw.get("ref", ""))[:100]
        serializer = ImportHouseholdSerializer(data=raw)
        if not serializer.is_valid():
            return result(ref, "invalid", detail=serializer.errors)
        item = serializer.validated_data
        try:
            organization = self.organization(item["organization"])
            self.check_access(organization)
            facility = UNSET
            if "facility" in item:
                facility = item["facility"] and self.facility(item["facility"])
            if facility is not UNSET and facility is not None:
                self.check_ration_shop(facility, item.get("ration_shop_code", ""))
            family_key, member_keys, members = self.prepare_members(item)
            return self.save(
                ref, item, organization, facility, family_key, member_keys, members
            )
        except ItemError as error:
            return result(ref, error.status, detail=error.detail)

    def prepare_members(self, item):
        family_key = family_source_key(item["card_number"], self.secret)
        member_keys = [
            member_source_key(
                family_key, None, member["name"], member["date_of_birth"], self.secret
            )
            for member in item["members"]
        ]
        if len(set(member_keys)) != len(member_keys):
            raise ItemError(
                "invalid",
                {"members": ["Two members share a name and date of birth."]},
            )
        phones = [normalize_phone(member["phone_number"]) for member in item["members"]]
        shared_phone = next((phone for phone in phones if phone), "")
        members = [
            {
                "name": member["name"],
                "gender": member["gender"],
                "date_of_birth": member["date_of_birth"],
                "phone_number": phone or shared_phone,
                "relationship": member["relationship"],
                "name_tamil": member["name_tamil"],
            }
            for member, phone in zip(item["members"], phones, strict=True)
        ]
        try:
            members = complete_members(members, (), item["phone_number"] or None)
        except ValidationError as error:
            raise ItemError("invalid", error.detail) from None
        return family_key, member_keys, members

    def save(self, ref, item, organization, facility, family_key, member_keys, members):
        lock = acquire_patient_lock()
        try:
            with transaction.atomic():
                household, status = self.upsert_household(
                    item, organization, facility, family_key
                )
                pincode = int(item["pincode"]) if item["pincode"] else None
                counts = save_members(
                    household, organization, self.user, member_keys, members, pincode
                )
                family_head_changed = refresh_family_head(household)
                primary = self.link_primary_facility(household, member_keys)
                counts["identifiers"] = set_smart_card(
                    self.member_patients(household, member_keys),
                    item["card_number"],
                    self.smart_card,
                    self.user,
                )
        except PDSImportConflict as error:
            return result(ref, "conflict", detail=str(error.detail))
        except ValidationError as error:
            return result(ref, "invalid", detail=error.detail)
        except IntegrityError as error:
            constraint = getattr(
                getattr(error.__cause__, "diag", None), "constraint_name", None
            )
            if constraint and "pds_family_key" in constraint:
                # A concurrent import created the same family first.
                return result(
                    ref, "busy", detail="A concurrent import conflicted. Retry."
                )
            return result(
                ref,
                "error",
                detail=f"Database constraint {constraint or '(unknown)'} failed.",
            )
        finally:
            lock.release()
        if status == "unchanged" and (
            family_head_changed
            or primary
            or any(
                counts[key]
                for key in ("created", "matched", "member_updated", "identifiers")
            )
        ):
            status = "updated"
        return result(ref, status, household, counts, primary)

    def upsert_household(self, item, organization, facility, family_key):
        # PDS details are owned by the source: supplied values replace stored ones.
        details = {field: item[field] for field in PDS_DETAIL_FIELDS if field in item}
        household = (
            Household._base_manager.select_for_update()  # noqa: SLF001
            .filter(pds_family_key=family_key)
            .first()
        )
        if household is None:
            serializer = HouseholdSerializer(
                data={"address": item["address"], "tags": item["tags"]}
            )
            serializer.is_valid(raise_exception=True)
            household = serializer.save(
                organization=organization,
                facility=None if facility is UNSET else facility,
                pds_family_key=family_key,
                created_by=self.user,
                updated_by=self.user,
                **details,
            )
            return household, "created"

        if household.deleted:
            raise ItemError(
                "conflict", "This PDS family is linked to a deleted household."
            )
        changed = False
        if household.organization_id != organization.pk:
            if not self.move:
                raise ItemError(
                    "conflict",
                    "This PDS family belongs to a household in another organization.",
                )
            self.check_access(household.organization)
            self.move_household(household, organization)
            changed = True

        updates = {}
        if self.update_address and household.address != item["address"]:
            updates["address"] = item["address"]
        current = household.tag_names
        known = {normalize_household_tag(name) for name in current}
        added = [
            name for name in item["tags"] if normalize_household_tag(name) not in known
        ]
        if added:
            updates["tags"] = [*current, *added]
        if updates:
            serializer = HouseholdSerializer(household, data=updates, partial=True)
            serializer.is_valid(raise_exception=True)
            household = serializer.save(updated_by=self.user)
            changed = True

        if apply_pds_details(household, details):
            changed = True
        if facility is not UNSET and household.facility_id != (
            facility and facility.pk
        ):
            household.facility = facility
            household.updated_by = self.user
            household.save(update_fields=["facility", "updated_by", "modified_date"])
            changed = True
        return household, "updated" if changed else "unchanged"

    def move_household(self, household, organization):
        previous = household.organization
        household.organization = organization
        household.updated_by = self.user
        household.save(update_fields=["organization", "updated_by", "modified_date"])
        # Tags belong to the household's organization.
        HouseholdSerializer.replace_tags(household, household.tag_names)
        # Members registered at the previous location follow the household.
        for patient in Patient.objects.filter(
            pk__in=household.patients.values("pk"), geo_organization=previous
        ):
            patient.geo_organization = organization
            patient.save()

    @staticmethod
    def member_patients(household, member_keys):
        return list(
            PDSHouseholdMember.objects.filter(
                household=household, source_key__in=member_keys
            ).values_list("patient_id", flat=True)
        )

    def link_primary_facility(self, household, member_keys):
        if household.facility_id is None:
            return 0
        patient_ids = self.member_patients(household, member_keys)
        changed = 0
        for patient_id in patient_ids:
            link, created = PatientPrimaryFacility.objects.get_or_create(
                patient_id=patient_id, defaults={"facility_id": household.facility_id}
            )
            if created:
                changed += 1
            elif link.facility_id != household.facility_id:
                link.facility_id = household.facility_id
                link.save(update_fields=["facility", "modified_date"])
                changed += 1
        return changed


def summarize(results):
    return dict(Counter(item["status"] for item in results))
