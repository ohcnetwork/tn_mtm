import os
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.urls import reverse
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from care.emr.models.organization import Organization, OrganizationUser
from care.emr.models.patient import Patient
from care.security.models import PermissionModel, RoleModel, RolePermission
from care.security.permissions.base import PermissionController
from care.security.permissions.patient import PatientPermissions
from care.security.roles.role import RoleContext
from care.users.models import User
from care_tn.models import Household
from care_tn.pds_households import (
    PDSHousehold,
    PDSHouseholdNotFound,
    PDSLookupError,
    PDSMember,
)
from care_tn.pds_views import PDSLookupThrottle
from care_tn.provider_errors import ProviderFailure

AADHAAR = "222222222222"
CARD_NUMBER = "SYNTHETIC-CARD-01"
MANAGE_HOUSEHOLDS = "can_manage_tn_households"
LOOKUP_HOUSEHOLD = "can_lookup_tn_households_by_aadhaar"
CREATE_PATIENTS = PatientPermissions.can_create_patient.name
LIST_PATIENTS = PatientPermissions.can_list_patients.name


class PDSHouseholdImportAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.parent = Organization.objects.create(name="Demo district", org_type="govt")
        cls.organization = Organization.objects.create(
            name="Demo village", org_type="govt", parent=cls.parent
        )
        cls.sibling = Organization.objects.create(
            name="Other village", org_type="govt", parent=cls.parent
        )
        cls.unrelated = Organization.objects.create(
            name="Unrelated district", org_type="govt"
        )
        cls.nongovernment = Organization.objects.create(
            name="Demo team", org_type="team"
        )
        cls.staff = User.objects.create_user(username="pds-household-staff")
        cls.admin = User.objects.create_user(
            username="pds-household-admin", is_superuser=True
        )
        cls.family = PDSHousehold(
            card_number=CARD_NUMBER,
            address="12 Example Street",
            district="Registered District",
            taluk="Registered Taluk",
            village="Registered Village",
            pincode="600001",
            members=(
                PDSMember(
                    name="Example Adult",
                    gender="female",
                    date_of_birth=date(1990, 6, 20),
                    phone_number="+919876543210",
                    relationship="Head",
                    source_reference="0101",
                ),
                PDSMember(
                    name="Example Child",
                    gender="male",
                    date_of_birth=date(2012, 12, 25),
                    phone_number=None,
                    relationship="Son",
                    source_reference="0202",
                ),
            ),
        )

    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                {"PDS_IDENTITY_KEY": "synthetic-identity-key-for-tests-123456789"},
            )
        )
        self.fetch = self.enterContext(
            patch("care_tn.pds_import.fetch_pds_household", return_value=self.family)
        )
        throttle = PDSLookupThrottle()
        for user in (self.admin, self.staff):
            key = throttle.get_cache_key(SimpleNamespace(user=user), None)
            throttle.cache.delete(key)
            self.addCleanup(throttle.cache.delete, key)
        self.client.force_authenticate(self.admin)

    def grant(self, *slugs):
        metadata = PermissionController.get_permissions()
        role = RoleModel.objects.create(
            name=f"PDS role {uuid4()}", contexts=[RoleContext.GOVT_ORG.value]
        )
        for slug in slugs:
            permission, _ = PermissionModel.objects.get_or_create(
                slug=slug,
                defaults={
                    "name": metadata[slug].name,
                    "description": metadata[slug].description,
                    "context": metadata[slug].context.value,
                },
            )
            RolePermission.objects.create(role=role, permission=permission)
        OrganizationUser.objects.create(
            organization=self.parent, user=self.staff, role=role
        )

    def url(self, action, organization=None):
        return reverse(
            f"tn-household-{action}-aadhaar",
            kwargs={"organization_id": (organization or self.organization).external_id},
        )

    def lookup(self, *, organization=None, **overrides):
        return self.client.post(
            self.url("lookup", organization),
            {"aadhaar": AADHAAR, **overrides},
            format="json",
        )

    def preview_token(self, **overrides):
        response = self.lookup(**overrides)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["token"]

    def apply(self, token, *, organization=None, **overrides):
        return self.client.post(
            self.url("import", organization),
            {"token": token, **overrides},
            format="json",
        )

    def test_lookup_requires_explicit_and_scoped_permissions(self):
        self.client.force_authenticate(self.staff)
        self.grant(MANAGE_HOUSEHOLDS, CREATE_PATIENTS, LIST_PATIENTS)

        response = self.lookup()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.fetch.assert_not_called()

        self.grant(LOOKUP_HOUSEHOLD)
        self.assertEqual(
            self.lookup(organization=self.unrelated).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.fetch.assert_not_called()

        self.preview_token()
        self.fetch.assert_called_once_with(AADHAAR)

    def test_lookup_rejects_invalid_aadhaar_and_non_government_organization(self):
        for aadhaar in ("", "123456789012", "\uff12" * 12, "23456789012"):
            with self.subTest(aadhaar=aadhaar):
                self.assertEqual(
                    self.lookup(aadhaar=aadhaar).status_code,
                    status.HTTP_400_BAD_REQUEST,
                )
        self.assertEqual(
            self.lookup(organization=self.nongovernment).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.fetch.assert_not_called()

    def test_lookup_sanitizes_provider_errors(self):
        self.fetch.side_effect = PDSHouseholdNotFound()
        not_found = self.lookup()
        self.assertEqual(not_found.status_code, status.HTTP_404_NOT_FOUND)
        self.assertNotIn(AADHAAR, str(not_found.data))

        self.fetch.side_effect = PDSLookupError(f"Private upstream detail {AADHAAR}")
        failure = self.lookup()
        self.assertEqual(failure.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertNotIn(AADHAAR, str(failure.data))

    def test_lookup_reports_upstream_http_status_without_private_details(self):
        self.fetch.side_effect = PDSLookupError(
            f"Private upstream detail {AADHAAR}",
            failure=ProviderFailure.HTTP_STATUS,
            upstream_status=403,
        )

        response = self.lookup()

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(response.data["code"], "pds_http_status")
        self.assertIn("403", response.data["detail"])
        self.assertNotIn(AADHAAR, str(response.data))

    def test_lookup_reports_missing_configuration_before_fetch(self):
        with patch.dict(os.environ, {"PDS_IDENTITY_KEY": ""}):
            response = self.lookup()

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data["code"], "pds_configuration")
        self.fetch.assert_not_called()

    def test_lookup_reports_preview_cache_failure(self):
        with patch("care_tn.pds_import.cache.add", return_value=False):
            response = self.lookup()

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data["code"], "pds_preview_cache")
        self.assertNotIn(AADHAAR, str(response.data))

    def test_lookup_is_rate_limited_across_organizations(self):
        allowed_lookups = PDSLookupThrottle().num_requests
        for _ in range(allowed_lookups):
            self.assertEqual(self.lookup().status_code, status.HTTP_200_OK)

        response = self.lookup(organization=self.sibling)

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(self.fetch.call_count, allowed_lookups)

    def test_preview_returns_the_full_household_without_private_identifiers_or_writes(
        self,
    ):
        response = self.lookup()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.data["address"], self.family.address)
        self.assertEqual(
            response.data["members"],
            [
                {
                    "name": "Example Adult",
                    "gender": "female",
                    "date_of_birth": "1990-06-20",
                    "phone_number": "+919876543210",
                    "relationship": "Head",
                },
                {
                    "name": "Example Child",
                    "gender": "male",
                    "date_of_birth": "2012-12-25",
                    "phone_number": "+919876543210",
                    "relationship": "Son",
                },
            ],
        )
        self.assertNotIn(AADHAAR, str(response.data))
        self.assertNotIn(CARD_NUMBER, str(response.data))
        self.assertFalse(Household.objects.exists())
        self.assertFalse(Patient.objects.exists())

    def test_confirmation_token_is_bound_to_staff_and_organization(self):
        token = self.preview_token()
        self.assertEqual(
            self.apply(token, organization=self.sibling).status_code,
            status.HTTP_410_GONE,
        )
        self.assertEqual(
            self.apply(token, organization=self.nongovernment).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        self.grant(MANAGE_HOUSEHOLDS, LOOKUP_HOUSEHOLD, CREATE_PATIENTS, LIST_PATIENTS)
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.apply(token).status_code, status.HTTP_410_GONE)
        self.assertEqual(
            self.apply(self.preview_token(), organization=self.unrelated).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertFalse(Household.objects.exists())
        self.assertFalse(Patient.objects.exists())

    def test_confirmation_registers_all_members_and_reuses_records_on_new_lookup(self):
        self.grant(MANAGE_HOUSEHOLDS, LOOKUP_HOUSEHOLD, CREATE_PATIENTS, LIST_PATIENTS)
        self.client.force_authenticate(self.staff)
        token = self.preview_token()
        body = {
            "address": "12 Surveyed Street",
            "latitude": "13.081",
            "longitude": "80.271",
        }
        original = self.apply(token, **body)
        self.assertEqual(original.status_code, status.HTTP_200_OK, original.data)

        self.assertEqual(self.apply(token, **body).data, original.data)
        self.assertEqual(self.apply(self.preview_token()).data, original.data)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(Household.objects.count(), 1)
        self.assertEqual(Patient.objects.count(), 2)

        household = Household.objects.get(external_id=original.data["id"])
        self.assertEqual(household.address, body["address"])
        self.assertEqual(str(household.latitude).rstrip("0"), body["latitude"])
        self.assertEqual(str(household.longitude).rstrip("0"), body["longitude"])
        self.assertEqual(household.created_by_id, self.staff.pk)
        self.assertEqual(household.organization_id, self.organization.pk)
        self.assertEqual(household.patients.count(), 2)
        for member in self.family.members:
            patient = household.patients.get(name=member.name)
            self.assertEqual(patient.date_of_birth, member.date_of_birth)
            self.assertEqual(patient.gender, member.gender)
            self.assertEqual(patient.geo_organization_id, self.organization.pk)
            self.assertEqual(patient.pincode, int(self.family.pincode))
            self.assertEqual(patient.phone_number, "+919876543210")
            self.assertEqual(patient.created_by_id, self.staff.pk)
            self.assertNotIn(AADHAAR, str(patient.meta))
            self.assertNotIn(CARD_NUMBER, str(patient.meta))
        self.assertNotIn(AADHAAR, str(household.meta))
        self.assertNotIn(CARD_NUMBER, str(household.meta))

        detail_url = reverse(
            "tn-household-patients",
            kwargs={
                "organization_id": self.organization.external_id,
                "household_id": household.external_id,
            },
        )
        members = self.client.get(detail_url).data["results"]
        self.assertEqual(
            {member["name"]: member["relationship"] for member in members},
            {member.name: member.relationship for member in self.family.members},
        )

    def test_confirmation_without_pincode_reuses_the_imported_household(self):
        self.fetch.return_value = replace(self.family, pincode=None)

        original = self.apply(self.preview_token())
        self.assertEqual(original.status_code, status.HTTP_200_OK, original.data)
        household = Household.objects.get(external_id=original.data["id"])
        self.assertEqual(
            list(household.patients.values_list("pincode", flat=True)), [None, None]
        )

        repeat = self.apply(self.preview_token())
        self.assertEqual(repeat.status_code, status.HTTP_200_OK, repeat.data)
        self.assertEqual(repeat.data["id"], original.data["id"])
        self.assertEqual(Household.objects.count(), 1)
        self.assertEqual(Patient.objects.count(), 2)

    def test_staff_can_fill_missing_registration_fields_before_confirmation(self):
        self.fetch.return_value = replace(
            self.family,
            members=(
                replace(self.family.members[0], phone_number=None),
                replace(self.family.members[1], gender=None, date_of_birth=None),
            ),
        )
        token = self.preview_token()
        missing_fields = self.apply(token)
        self.assertEqual(missing_fields.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Household.objects.exists())
        self.assertFalse(Patient.objects.exists())

        response = self.apply(
            token,
            phone_number="9876543210",
            member_details=[
                {"index": 1, "gender": "male", "date_of_birth": "2012-12-25"}
            ],
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        registered = Patient.objects.get(name=self.family.members[1].name)
        self.assertEqual(registered.gender, "male")
        self.assertEqual(registered.date_of_birth, date(2012, 12, 25))
        self.assertEqual(registered.phone_number, "+919876543210")

    def test_existing_household_preserves_its_address_and_rejects_another_target(self):
        target = Household.objects.create(
            organization=self.organization, address="Verified address"
        )
        other = Household.objects.create(
            organization=self.organization, address="Another address"
        )
        known_person = self.family.members[0]
        existing_patient = Patient.objects.create(
            geo_organization=self.organization,
            name=known_person.name,
            gender=known_person.gender,
            date_of_birth=known_person.date_of_birth,
            phone_number=known_person.phone_number,
        )
        target.patients.add(existing_patient)

        response = self.apply(self.preview_token(household_id=str(target.external_id)))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["id"], str(target.external_id))
        self.assertEqual(response.data["address"], "Verified address")
        self.assertEqual(target.patients.count(), 2)
        self.assertEqual(Patient.objects.count(), 2)
        self.assertTrue(target.patients.filter(pk=existing_patient.pk).exists())

        attempted_lookup = self.lookup(household_id=str(other.external_id))
        conflict = (
            self.apply(attempted_lookup.data["token"])
            if attempted_lookup.status_code == status.HTTP_200_OK
            else attempted_lookup
        )
        self.assertEqual(conflict.status_code, status.HTTP_409_CONFLICT, conflict.data)
        self.assertFalse(other.patients.exists())

    def test_lookup_cannot_target_an_existing_household_in_another_organization(self):
        target = Household.objects.create(
            organization=self.sibling, address="Other organization address"
        )
        response = self.lookup(household_id=str(target.external_id))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.fetch.assert_not_called()

    def test_confirmation_rolls_back_all_writes_if_the_second_patient_save_fails(self):
        token = self.preview_token()
        save_patient = Patient.save

        def fail_second_patient(patient, *args, **kwargs):
            if patient.name == self.family.members[1].name:
                raise ValidationError("Synthetic patient write failure")
            return save_patient(patient, *args, **kwargs)

        with patch.object(Patient, "save", fail_second_patient):
            response = self.apply(token)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Household.objects.exists())
        self.assertFalse(Patient.objects.exists())
        self.assertEqual(self.apply(token).status_code, status.HTTP_200_OK)
