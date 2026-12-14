import json
import os
import re
from collections import Counter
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
from rest_framework.exceptions import APIException, ValidationError

from care.emr.locks.billing import PatientCreateLock
from care.emr.models.organization import Organization
from care.emr.models.patient import Patient
from care.emr.resources.base import PhoneNumber
from care.emr.resources.patient_identifier.default_expression_evaluator import (
    evaluate_patient_instance_default_values,
)
from care.security.authorization import AuthorizationController
from care_tn.models import (
    Household,
    PDSHouseholdMember,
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
from care_tn.serializers import HouseholdSerializer

PREVIEW_TTL = 600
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
    # Ration-card lookups and bulk imports have no Aadhaar reference (None).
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
    family_key = family_source_key(family.card_number, secret)
    member_keys = [
        member_source_key(
            family_key,
            member.source_reference,
            member.name,
            member.date_of_birth,
            secret,
        )
        for member in family.members
    ]
    if len(set(member_keys)) != len(member_keys):
        message = "PDS returned members whose identities could not be distinguished."
        raise PDSLookupError(message, failure=ProviderFailure.RESPONSE)

    phones = [normalize_phone(member.phone_number) for member in family.members]
    shared_phone = next((phone for phone in phones if phone), "")
    members = [
        {
            "name": member.name,
            "gender": member.gender,
            "date_of_birth": member.date_of_birth,
            "phone_number": phone or shared_phone,
            "relationship": member.relationship or "",
            "name_tamil": member.name_tamil or "",
        }
        for member, phone in zip(family.members, phones, strict=True)
    ]
    token = uuid4()
    stored = {
        "organization_id": organization.pk,
        "user_id": user.pk,
        "household_id": household_id,
        "family_key": family_key,
        "member_keys": member_keys,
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


def find_import_target(organization, preview):
    all_households = Household._base_manager.select_for_update()  # noqa: SLF001
    registered = all_households.filter(pds_family_key=preview["family_key"]).first()
    target_id = preview["household_id"]
    if registered is not None and (
        registered.deleted
        or registered.organization_id != organization.pk
        or (target_id is not None and registered.external_id != target_id)
    ):
        raise PDSImportConflict
    if target_id is None or registered is not None:
        return registered

    target = get_object_or_404(
        Household.objects.select_for_update(),
        organization=organization,
        external_id=target_id,
    )
    if target.pds_family_key is not None:
        raise PDSImportConflict(
            "This household is already linked to a different PDS family."
        )
    return target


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


def save_pds_preview(organization, user, preview, data):
    members = complete_members(
        preview["members"], data.get("member_details", ()), data.get("phone_number")
    )
    updates = {
        key: data[key] for key in ("address", "latitude", "longitude") if key in data
    }
    pincode = preview["area"][-1]

    with PatientCreateLock(), transaction.atomic():
        organization = get_object_or_404(
            Organization.objects.select_for_update(no_key=True), pk=organization.pk
        )
        household = find_import_target(organization, preview)
        if household is None:
            updates.setdefault("address", preview["address"])
            serializer = HouseholdSerializer(data=updates)
            serializer.is_valid(raise_exception=True)
            household = serializer.save(
                organization=organization,
                pds_family_key=preview["family_key"],
                created_by=user,
                updated_by=user,
            )
        elif updates or household.pds_family_key is None:
            serializer = HouseholdSerializer(household, data=updates, partial=True)
            serializer.is_valid(raise_exception=True)
            household = serializer.save(
                pds_family_key=preview["family_key"], updated_by=user
            )

        # Previews cached before PDS details were stored have none.
        apply_pds_details(household, preview.get("details", {}))
        save_members(
            household,
            organization,
            user,
            preview["member_keys"],
            members,
            int(pincode) if pincode is not None else None,
        )
        refresh_family_head(household)
        return household
