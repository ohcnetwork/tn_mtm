"""Bulk upsert of PDS households, their member patients and facility links.

Payloads name organizations by LGD source key (``lgd:body:6425``) or Care UUID, and
facilities by ``extensions.core.slug`` or Care UUID. The same payload therefore
works on any Care instance that has run ``import_tn_lsg`` and
``import_tn_facilities``.

Households are identified by the same keyed hashes as the PDS lookup screens, so a
later ration-card lookup in the UI finds the imported household and its members.
"""

from collections import Counter
from uuid import UUID

from django.conf import settings
from django.db import IntegrityError, transaction
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from care.emr.models.organization import Organization
from care.emr.resources.patient.spec import GenderChoices
from care.facility.models.facility import Facility
from care.security.authorization import AuthorizationHandler
from care.security.permissions.patient import PatientPermissions
from care.utils.lock import ObjectLocked
from care_tn.identifiers import require_smart_card_config, smart_card_config
from care_tn.models import HOUSEHOLD_TAG_MAX_LENGTH, normalize_shop_code
from care_tn.pds_households import (
    MAX_ADDRESS_LENGTH,
    MAX_MEMBERS,
    MAX_RELATIONSHIP_LENGTH,
)
from care_tn.pds_import import (
    PDS_DETAIL_FIELDS,
    UNSET,
    PDSFamily,
    PDSImportConflict,
    complete_members,
    fill_member_phones,
    identity_secret,
    patient_create_lock,
    save_pds_family,
)
from care_tn.permissions import HouseholdPermissions
from care_tn.provider_errors import HouseholdProviderUnavailable
from care_tn.ration_shops import facility_shops

MAX_BATCH = 200
MAX_TAGS = 20
MAX_REFERENCES = 2000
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


def result(ref, status, household=None, counts=None, detail=None):
    counts = counts or {}
    return {
        "ref": ref,
        "status": status,
        "household": household.external_id if household else None,
        "patients_created": counts.get("created", 0),
        "members_matched": counts.get("matched", 0),
        "members_updated": counts.get("member_updated", 0),
        "primary_facilities_set": counts.get("primary_facilities", 0),
        "identifiers_set": counts.get("identifiers", 0),
        "detail": detail,
    }


class HouseholdImporter:
    """Validates bulk payloads and saves each family through save_pds_family."""

    def __init__(self, user, *, dry_run=True, move=False, update_address=False):
        self.user = user
        self.dry_run = dry_run
        self.move = move
        self.update_address = update_address
        # Fail the whole request early when the instance is not set up.
        identity_secret()
        require_smart_card_config()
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
        if not code:
            raise ItemError(
                "invalid",
                {"ration_shop_code": ["Required to link the household to a facility."]},
            )
        if code not in self.shops[facility.pk]:
            raise ItemError(
                "invalid",
                {
                    "ration_shop_code": [
                        f"Shop {code} is not mapped to {facility.name}."
                    ]
                },
            )

    def can_import_into(self, organization):
        if organization.pk not in self.access:
            self.access[organization.pk] = has_import_access(self.user, organization)
        return self.access[organization.pk]

    def check_access(self, organization):
        if not self.can_import_into(organization):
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
            family = self.family(item)
        except ItemError as error:
            return result(ref, error.status, detail=error.detail)
        return self.save(ref, item, family, organization, facility)

    def family(self, item):
        members = fill_member_phones(
            [
                {
                    "name": member["name"],
                    "gender": member["gender"],
                    "date_of_birth": member["date_of_birth"],
                    "phone_number": member["phone_number"],
                    "relationship": member["relationship"],
                    "name_tamil": member["name_tamil"],
                }
                for member in item["members"]
            ]
        )
        try:
            members = complete_members(members, (), item["phone_number"] or None)
        except ValidationError as error:
            raise ItemError("invalid", error.detail) from None
        return PDSFamily(
            card_number=item["card_number"],
            address=item["address"],
            members=members,
            # Supplied PDS details replace stored ones; omitted ones are kept.
            details={key: item[key] for key in PDS_DETAIL_FIELDS if key in item},
            pincode=int(item["pincode"]) if item["pincode"] else None,
        )

    def save(self, ref, item, family, organization, facility):
        try:
            with patient_create_lock(), transaction.atomic():
                household, status, counts = save_pds_family(
                    family,
                    organization,
                    self.user,
                    facility=facility,
                    tags=item["tags"],
                    replace_address=self.update_address,
                    move=self.move,
                    can_move=self.can_import_into,
                )
        except ObjectLocked:
            return result(
                ref, "busy", detail="Another patient registration is in progress."
            )
        except PDSImportConflict as error:
            return result(ref, "conflict", detail=str(error.detail))
        except PermissionDenied as error:
            return result(ref, "forbidden", detail=str(error.detail))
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
        return result(ref, status, household, counts)


def summarize(results):
    return dict(Counter(item["status"] for item in results))
