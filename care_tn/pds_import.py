import json
import os
import re
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from unicodedata import normalize
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables
from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError
from rest_framework import status
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from care.emr.locks.billing import PatientCreateLock
from care.emr.models.organization import Organization
from care.emr.models.patient import Patient
from care.emr.resources.base import PhoneNumber
from care.emr.resources.patient_identifier.default_expression_evaluator import (
    evaluate_patient_instance_default_values,
)
from care.security.authorization import AuthorizationController
from care.utils.lock import ObjectLocked
from care_tn.identifiers import require_smart_card_config, set_smart_card
from care_tn.models import (
    Household,
    PatientPrimaryFacility,
    PDSHouseholdMember,
    normalize_household_tag,
    patients_in_organization,
    refresh_family_head,
)
from care_tn.pds_households import (
    MIN_BIRTH_YEAR,
    PDSLookupError,
    fetch_pds_household,
    fetch_pds_household_by_ration_card,
)
from care_tn.provider_errors import HouseholdProviderUnavailable, ProviderFailure
from care_tn.ration_shops import facility_for_shop
from care_tn.serializers import HouseholdSerializer

PREVIEW_TTL = 600
LOCK_WAIT_SECONDS = 10
LOCK_RETRY_DELAY = 0.2
UNSET = object()
MIN_IDENTITY_KEY_LENGTH = 32
MAX_PHONE_LENGTH = 14
PHONE_NUMBER = TypeAdapter(PhoneNumber)


class PDSPreviewExpired(APIException):
    status_code = status.HTTP_410_GONE
    default_detail = "This household preview has expired. Look up the household again."


class PDSImportConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "This PDS family is already linked to another or deleted household."
    )


def canonical(value):
    return " ".join(normalize("NFKC", value).casefold().split())


def normalize_phone(value):
    if not value:
        return ""
    if re.fullmatch(r"[0-9]{10}", value):
        value = f"+91{value}"
    try:
        number = PHONE_NUMBER.validate_python(value)
    except PydanticValidationError:
        return ""
    return number if len(number) <= MAX_PHONE_LENGTH else ""


def source_key(namespace, values, secret):
    return salted_hmac(
        f"care_tn.pds.{namespace}",
        json.dumps(values),
        secret=secret,
        algorithm="sha256",
    ).hexdigest()


def preview_key(token):
    return f"care_tn:pds-preview:{token}"


PDS_DETAIL_FIELDS = ("village_name", "taluk_name", "district_name", "ration_shop_code")


def pds_details(**values):
    """Household details from PDS, limited to the model's field lengths."""
    details = {}
    for field in PDS_DETAIL_FIELDS:
        value = (values.get(field) or "").strip()
        limit = Household._meta.get_field(field).max_length  # noqa: SLF001
        details[field] = value if len(value) <= limit else ""
    return details


def apply_pds_details(household, details):
    """Set the PDS details that changed. Returns the changed field names."""
    changed = [
        field
        for field in PDS_DETAIL_FIELDS
        if field in details and getattr(household, field) != details[field]
    ]
    for field in changed:
        setattr(household, field, details[field])
    if changed:
        household.save(update_fields=[*changed, "modified_date"])
    return changed


def identity_secret():
    secret = os.getenv("PDS_IDENTITY_KEY", "")
    if len(secret) < MIN_IDENTITY_KEY_LENGTH:
        raise HouseholdProviderUnavailable("PDS", ProviderFailure.CONFIGURATION)
    return secret


def family_source_key(card_number, secret):
    return source_key("family", canonical(card_number), secret)


def member_source_key(family_key, source_reference, name, date_of_birth, secret):
    # Every import path passes None: members are known by name and date of birth
    # within the family. Members saved by Aadhaar lookups before that used the
    # last four Aadhaar digits; save_members re-keys them when they next match.
    return source_key(
        "member",
        (family_key, source_reference, canonical(name), str(date_of_birth or "")),
        secret,
    )


@sensitive_variables(
    "aadhaar", "ration_card_number", "family", "members", "stored", "secret"
)
def create_pds_preview(
    organization, user, *, aadhaar=None, ration_card_number=None, household_id=None
):
    secret = identity_secret()
    if household_id is not None:
        get_object_or_404(
            Household, organization=organization, external_id=household_id
        )

    family = (
        fetch_pds_household(aadhaar)
        if aadhaar is not None
        else fetch_pds_household_by_ration_card(ration_card_number)
    )
    members = fill_member_phones(
        [
            {
                "name": member.name,
                "gender": member.gender,
                "date_of_birth": member.date_of_birth,
                "phone_number": member.phone_number,
                "relationship": member.relationship or "",
                "name_tamil": member.name_tamil or "",
            }
            for member in family.members
        ]
    )
    try:
        family_identity(family.card_number, members, secret)
    except ValidationError:
        message = "PDS returned members whose identities could not be distinguished."
        raise PDSLookupError(message, failure=ProviderFailure.RESPONSE) from None
    token = uuid4()
    stored = {
        "organization_id": organization.pk,
        "user_id": user.pk,
        "household_id": household_id,
        # Saved on each member as the smart card identifier when confirmed.
        "card_number": family.card_number,
        # Keep the area layout so previously cached previews remain readable.
        "area": (
            canonical(family.district),
            canonical(family.taluk),
            canonical(family.village),
            family.pincode,
        ),
        "address": family.address,
        "details": pds_details(
            village_name=family.village,
            taluk_name=family.taluk,
            district_name=family.district,
            ration_shop_code=family.ration_shop_code,
        ),
        "members": members,
    }
    if not cache.add(preview_key(token), stored, timeout=PREVIEW_TTL):
        raise HouseholdProviderUnavailable("PDS", ProviderFailure.PREVIEW_CACHE)
    return {"token": token, "address": family.address, "members": members}


def load_pds_preview(token, organization, user):
    preview = cache.get(preview_key(token))
    if (
        preview is None
        or preview["user_id"] != user.pk
        or preview["organization_id"] != organization.pk
    ):
        raise PDSPreviewExpired
    return preview


def complete_members(members, details, phone_number):
    corrections = {item["index"]: item for item in details}
    if len(corrections) != len(details) or any(
        index >= len(members) for index in corrections
    ):
        raise ValidationError(
            {"member_details": "Use each member's preview index once."}
        )

    today = timezone.localdate()
    completed = []
    for index, member in enumerate(members):
        correction = corrections.get(index, {})
        birth_date = member["date_of_birth"] or correction.get("date_of_birth")
        gender = member["gender"] or correction.get("gender")
        phone = member["phone_number"] or normalize_phone(
            correction.get("phone_number") or phone_number
        )
        if (
            not gender
            or not birth_date
            or birth_date.year < MIN_BIRTH_YEAR
            or birth_date > today
            or not phone
        ):
            raise ValidationError(
                {
                    "member_details": f"Provide a valid gender, date of birth and contact number for member {index + 1}."
                }
            )
        if len(member["name"]) > settings.PATIENT_NAME_MAX_LENGTH:
            raise ValidationError(
                {
                    "member_details": f"The name of member {index + 1} exceeds the Care limit."
                }
            )
        completed.append(
            {
                **member,
                "gender": gender,
                "date_of_birth": birth_date,
                "phone_number": phone,
            }
        )
    return completed


def patient_details(name, birth_date, phone):
    return canonical(name), birth_date, normalize_phone(phone)


def save_members(household, organization, user, member_keys, members, pincode):
    """Link each member to the household, creating patients when needed.

    Returns counts of `created` patients, `matched` existing patients newly
    linked to the PDS member, `existing` members already linked and
    `member_updated` members whose relationship or Tamil name changed.
    """
    counts = Counter()
    source_members = {
        entry.source_key: entry
        for entry in PDSHouseholdMember.objects.filter(household=household)
    }
    visible = AuthorizationController.call(
        "get_filtered_patients",
        patients_in_organization(Patient.objects.all(), organization.pk),
        user,
    )
    mapped_ids = {entry.patient_id for entry in source_members.values()}
    visible_ids = set(visible.filter(pk__in=mapped_ids).values_list("pk", flat=True))
    # Another PDS lookup method can return a different source key for the same
    # person. Use the same exact-match rule as for manually linked patients,
    # but reserve patients already identified by the current source keys.
    matched_ids = {
        source_members[key].patient_id for key in member_keys if key in source_members
    }
    existing = {}
    for patient in visible.filter(pk__in=household.patients.values("pk")).exclude(
        pk__in=matched_ids
    ):
        details = patient_details(
            patient.name, patient.date_of_birth, patient.phone_number
        )
        existing.setdefault(details, []).append(patient)

    incoming_details = [
        patient_details(member["name"], member["date_of_birth"], member["phone_number"])
        for member in members
    ]
    incoming_counts = Counter(incoming_details)
    current_keys = set(member_keys)
    legacy = {}
    for entry in source_members.values():
        if entry.source_key not in current_keys:
            legacy.setdefault(entry.patient_id, entry)
    imported_ids = []
    for key, member, details in zip(
        member_keys, members, incoming_details, strict=True
    ):
        source = source_members.get(key)
        if source is not None:
            if source.patient_id not in visible_ids:
                raise PDSImportConflict(
                    "An existing PDS member is unavailable in this organization."
                )
            changed = []
            if member["relationship"] and source.relationship != member["relationship"]:
                source.relationship = member["relationship"]
                changed.append("relationship")
            name_tamil = member.get("name_tamil") or ""
            if name_tamil and source.name_tamil != name_tamil:
                source.name_tamil = name_tamil
                changed.append("name_tamil")
            if changed:
                source.save(update_fields=changed)
                counts["member_updated"] += 1
            counts["existing"] += 1
            imported_ids.append(source.patient_id)
            continue

        matches = existing.get(details, [])
        if len(matches) == 1 and incoming_counts[details] == 1:
            patient = matches[0]
            counts["matched"] += 1
            if (entry := legacy.pop(patient.pk, None)) is not None:
                # Saved earlier under another key, such as an Aadhaar-based one.
                entry.source_key = key
                entry.relationship = member["relationship"] or entry.relationship
                entry.name_tamil = member.get("name_tamil") or entry.name_tamil
                entry.save(update_fields=["source_key", "relationship", "name_tamil"])
                imported_ids.append(patient.pk)
                continue
        else:
            counts["created"] += 1
            patient = Patient.objects.create(
                name=member["name"],
                gender=member["gender"],
                date_of_birth=member["date_of_birth"],
                phone_number=member["phone_number"],
                address=household.address,
                pincode=pincode,
                geo_organization=organization,
                blood_group="unknown",
                created_by=user,
                updated_by=user,
            )
            evaluate_patient_instance_default_values(patient)
            patient.build_instance_identifiers()
            patient.save(update_fields=["instance_identifiers"])

        PDSHouseholdMember.objects.create(
            household=household,
            patient=patient,
            source_key=key,
            relationship=member["relationship"],
            name_tamil=member.get("name_tamil") or "",
        )
        imported_ids.append(patient.pk)
    household.patients.add(*imported_ids)
    return counts


@dataclass
class PDSFamily:
    """A PDS family ready to save, from a lookup preview or a bulk import.

    `members` hold `name`, `name_tamil`, `gender`, `date_of_birth`,
    `phone_number` and `relationship`, already completed by complete_members.
    `details` holds the PDS household details to store; omitted keys are kept.
    """

    card_number: str
    address: str
    members: list
    details: dict = dataclass_field(default_factory=dict)
    pincode: int | None = None


def fill_member_phones(members):
    """Members without a valid number use the family's first valid number."""
    phones = [normalize_phone(member.get("phone_number")) for member in members]
    shared = next((phone for phone in phones if phone), "")
    return [
        {**member, "phone_number": phone or shared}
        for member, phone in zip(members, phones, strict=True)
    ]


def family_identity(card_number, members, secret):
    """The family's source key and one key per member, in member order."""
    family_key = family_source_key(card_number, secret)
    member_keys = [
        member_source_key(
            family_key, None, member["name"], member["date_of_birth"], secret
        )
        for member in members
    ]
    if len(set(member_keys)) != len(member_keys):
        raise ValidationError(
            {"members": ["Two members share a name and date of birth."]}
        )
    return family_key, member_keys


@contextmanager
def patient_create_lock(wait=None):
    """Care's patient creation lock, waiting briefly instead of failing at once."""
    lock = PatientCreateLock()
    deadline = time.monotonic() + (LOCK_WAIT_SECONDS if wait is None else wait)
    while True:
        try:
            lock.acquire()
            break
        except ObjectLocked:
            if time.monotonic() >= deadline:
                raise
            time.sleep(LOCK_RETRY_DELAY)
    try:
        yield
    finally:
        lock.release()


def find_family_household(organization, family_key, household_id, *, move, can_move):
    """The household to save the family into, or None to create one."""
    registered = (
        Household._base_manager.select_for_update()  # noqa: SLF001
        .filter(pds_family_key=family_key)
        .first()
    )
    if registered is not None:
        if registered.deleted:
            raise PDSImportConflict("This PDS family is linked to a deleted household.")
        if household_id is not None and registered.external_id != household_id:
            raise PDSImportConflict
        if registered.organization_id != organization.pk:
            if not move:
                raise PDSImportConflict(
                    "This PDS family belongs to a household in another organization."
                )
            if can_move is not None and not can_move(registered.organization):
                raise PermissionDenied(
                    f"You cannot move households out of {registered.organization.name}."
                )
        return registered
    if household_id is None:
        return None
    target = get_object_or_404(
        Household.objects.select_for_update(),
        organization=organization,
        external_id=household_id,
    )
    if target.pds_family_key is not None:
        raise PDSImportConflict(
            "This household is already linked to a different PDS family."
        )
    return target


def move_household(household, organization, user):
    previous = household.organization
    household.organization = organization
    household.updated_by = user
    household.save(update_fields=["organization", "updated_by", "modified_date"])
    # Tags belong to the household's organization.
    HouseholdSerializer.replace_tags(household, household.tag_names)
    # Members registered at the previous location follow the household.
    for patient in Patient.objects.filter(
        pk__in=household.patients.values("pk"), geo_organization=previous
    ):
        patient.geo_organization = organization
        patient.save()


def link_primary_facility(household, patient_ids):
    if household.facility_id is None:
        return 0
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


@sensitive_variables("family")
def save_pds_family(
    family,
    organization,
    user,
    *,
    household_id=None,
    facility=UNSET,
    tags=(),
    replace_address=False,
    coordinates=None,
    move=False,
    can_move=None,
):
    """Create or update the household for a PDS family and everything linked to it.

    Every PDS import saves through here: the Aadhaar and ration-card lookups and
    the bulk import. It saves the household and its PDS details, the members and
    their relationships, the family head, the facility and each member's primary
    facility, and the smart card identifier. Call it with patient_create_lock()
    held, inside a transaction.

    `facility` UNSET keeps the household's facility, filling an empty one from
    the ration shop when exactly one facility serves that shop. None clears it.
    Returns (household, status, counts) with status "created", "updated" or
    "unchanged".
    """
    secret = identity_secret()
    smart_card = require_smart_card_config()
    family_key, member_keys = family_identity(
        family.card_number, family.members, secret
    )
    organization = get_object_or_404(
        Organization.objects.select_for_update(no_key=True), pk=organization.pk
    )
    household = find_family_household(
        organization, family_key, household_id, move=move, can_move=can_move
    )
    updates = dict(coordinates or {})
    if household is None:
        serializer = HouseholdSerializer(
            data={"address": family.address, "tags": list(tags), **updates}
        )
        serializer.is_valid(raise_exception=True)
        household = serializer.save(
            organization=organization,
            facility=None if facility is UNSET else facility,
            pds_family_key=family_key,
            created_by=user,
            updated_by=user,
            **family.details,
        )
        status = "created"
    else:
        changed = False
        if household.organization_id != organization.pk:
            move_household(household, organization, user)
            changed = True
        if replace_address and household.address != family.address:
            updates["address"] = family.address
        current = household.tag_names
        known = {normalize_household_tag(name) for name in current}
        added = [name for name in tags if normalize_household_tag(name) not in known]
        if added:
            updates["tags"] = [*current, *added]
        if updates or household.pds_family_key is None:
            serializer = HouseholdSerializer(household, data=updates, partial=True)
            serializer.is_valid(raise_exception=True)
            household = serializer.save(pds_family_key=family_key, updated_by=user)
            changed = True
        if apply_pds_details(household, family.details):
            changed = True
        if facility is not UNSET and household.facility_id != (
            facility and facility.pk
        ):
            household.facility = facility
            household.updated_by = user
            household.save(update_fields=["facility", "updated_by", "modified_date"])
            changed = True
        status = "updated" if changed else "unchanged"

    if facility is UNSET and household.facility_id is None:
        derived = facility_for_shop(household.ration_shop_code)
        if derived is not None:
            household.facility = derived
            household.updated_by = user
            household.save(update_fields=["facility", "updated_by", "modified_date"])
            if status == "unchanged":
                status = "updated"

    counts = save_members(
        household, organization, user, member_keys, family.members, family.pincode
    )
    family_head_changed = refresh_family_head(household)
    patient_ids = list(
        PDSHouseholdMember.objects.filter(
            household=household, source_key__in=member_keys
        ).values_list("patient_id", flat=True)
    )
    counts["primary_facilities"] = link_primary_facility(household, patient_ids)
    counts["identifiers"] = set_smart_card(
        patient_ids, family.card_number, smart_card, user
    )
    if status == "unchanged" and (
        family_head_changed
        or any(
            counts[key]
            for key in (
                "created",
                "matched",
                "member_updated",
                "primary_facilities",
                "identifiers",
            )
        )
    ):
        status = "updated"
    return household, status, counts


def save_pds_preview(organization, user, preview, data):
    """Save a confirmed Aadhaar or ration-card lookup through save_pds_family."""
    if "card_number" not in preview:
        # Cached before previews kept the card number.
        raise PDSPreviewExpired
    members = complete_members(
        preview["members"], data.get("member_details", ()), data.get("phone_number")
    )
    pincode = preview["area"][-1]
    family = PDSFamily(
        card_number=preview["card_number"],
        address=data.get("address", preview["address"]),
        members=members,
        details=preview.get("details", {}),
        pincode=int(pincode) if pincode is not None else None,
    )
    coordinates = {key: data[key] for key in ("latitude", "longitude") if key in data}
    with patient_create_lock(), transaction.atomic():
        household, _, _ = save_pds_family(
            family,
            organization,
            user,
            household_id=preview["household_id"],
            replace_address="address" in data,
            coordinates=coordinates,
        )
    return household
