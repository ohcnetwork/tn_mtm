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
from rest_framework.exceptions import (
    APIException,
    NotFound,
    PermissionDenied,
    ValidationError,
)

from care.emr.locks.billing import PatientCreateLock
from care.emr.models.organization import Organization
from care.emr.models.patient import Patient
from care.emr.resources.base import PhoneNumber
from care.emr.resources.patient_identifier.default_expression_evaluator import (
    evaluate_patient_instance_default_values,
)
from care.security.authorization import AuthorizationController
from care_tn.models import Household, PDSHouseholdMember, patients_in_organization
from care_tn.pds_households import MIN_BIRTH_YEAR, PDSLookupError, fetch_pds_household
from care_tn.serializers import HouseholdSerializer

PREVIEW_TTL = 600
MIN_IDENTITY_KEY_LENGTH = 32
MAX_PHONE_LENGTH = 14
AREA_FIELDS = ("district", "taluk", "village", "pincode")
NO_MATCH = "No PDS household was found for this Aadhaar in the selected area."
PHONE_NUMBER = TypeAdapter(PhoneNumber)


class PDSImportUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Aadhaar household lookup is currently unavailable."


class PDSPreviewExpired(APIException):
    status_code = status.HTTP_410_GONE
    default_detail = "This household preview has expired. Look up the Aadhaar again."


class PDSImportConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "This PDS family is already linked to another or deleted household."
    )


def canonical(value):
    return " ".join(normalize("NFKC", value).casefold().split())


def get_pds_areas(organization):
    try:
        configured = json.loads(os.getenv("PDS_ORGANIZATION_AREAS", "{}"))
        entries = configured[str(organization.external_id)]
        if not isinstance(entries, list):
            raise TypeError
        areas = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise TypeError
            values = tuple(entry[field] for field in AREA_FIELDS)
            if not all(isinstance(value, str) and value.strip() for value in values):
                raise TypeError
            if not re.fullmatch(r"[1-9][0-9]{5}", values[-1].strip()):
                raise ValueError
            areas.add(tuple(canonical(value) for value in values))
    except (KeyError, TypeError, ValueError):
        areas = set()
    if organization.org_type != "govt" or not areas:
        raise PermissionDenied("Aadhaar lookup is unavailable for this organization.")
    return areas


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


@sensitive_variables("aadhaar", "family", "members", "stored", "secret")
def create_pds_preview(organization, user, *, aadhaar, household_id=None):
    areas = get_pds_areas(organization)
    secret = os.getenv("PDS_IDENTITY_KEY", "")
    if len(secret) < MIN_IDENTITY_KEY_LENGTH:
        raise PDSImportUnavailable
    if household_id is not None:
        get_object_or_404(
            Household, organization=organization, external_id=household_id
        )

    family = fetch_pds_household(aadhaar)
    area = tuple(canonical(getattr(family, field)) for field in AREA_FIELDS)
    if area not in areas:
        raise NotFound(NO_MATCH)

    family_key = source_key("family", canonical(family.card_number), secret)
    member_keys = [
        source_key(
            "member",
            (
                family_key,
                member.source_reference,
                canonical(member.name),
                str(member.date_of_birth or ""),
            ),
            secret,
        )
        for member in family.members
    ]
    if len(set(member_keys)) != len(member_keys):
        message = "PDS returned members whose identities could not be distinguished."
        raise PDSLookupError(message)

    phones = [normalize_phone(member.phone_number) for member in family.members]
    shared_phone = next((phone for phone in phones if phone), "")
    members = [
        {
            "name": member.name,
            "gender": member.gender,
            "date_of_birth": member.date_of_birth,
            "phone_number": phone or shared_phone,
            "relationship": member.relationship or "",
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
        "area": area,
        "address": family.address,
        "members": members,
    }
    if not cache.add(preview_key(token), stored, timeout=PREVIEW_TTL):
        raise PDSImportUnavailable
    return {"token": token, "address": family.address, "members": members}


def load_pds_preview(token, organization, user):
    areas = get_pds_areas(organization)
    preview = cache.get(preview_key(token))
    if (
        preview is None
        or preview["user_id"] != user.pk
        or preview["organization_id"] != organization.pk
    ):
        raise PDSPreviewExpired
    if preview["area"] not in areas:
        raise PermissionDenied("Aadhaar lookup is unavailable for this organization.")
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
    existing = {}
    for patient in visible.filter(pk__in=household.patients.values("pk")).exclude(
        pk__in=mapped_ids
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
            if source.relationship != member["relationship"]:
                source.relationship = member["relationship"]
                source.save(update_fields=["relationship"])
            imported_ids.append(source.patient_id)
            continue

        matches = existing.get(details, [])
        if len(matches) == 1 and incoming_counts[details] == 1:
            patient = matches[0]
        else:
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
        )
        imported_ids.append(patient.pk)
    household.patients.add(*imported_ids)


def save_pds_preview(organization, user, preview, data):
    members = complete_members(
        preview["members"], data.get("member_details", ()), data.get("phone_number")
    )
    updates = {
        key: data[key] for key in ("address", "latitude", "longitude") if key in data
    }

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

        save_members(
            household,
            organization,
            user,
            preview["member_keys"],
            members,
            int(preview["area"][-1]),
        )
        return household
