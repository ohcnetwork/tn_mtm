import os
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from unittest.mock import ANY, patch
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
from care_tn.identifiers import ensure_smart_card_config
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
CARD_NUMBER = "000123450987"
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
        ensure_smart_card_config()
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
        self.fetch_ration_card = self.enterContext(
            patch(
                "care_tn.pds_import.fetch_pds_household_by_ration_card",
                return_value=self.family,
            )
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

    def url(self, action, organization=None, *, source="aadhaar"):
        return reverse(
            f"tn-household-{action}-{source}",
            kwargs={"organization_id": (organization or self.organization).external_id},
        )

    def lookup(self, *, organization=None, **overrides):
        return self.client.post(
            self.url("lookup", organization),
            {"aadhaar": AADHAAR, **overrides},
            format="json",
        )

    def lookup_ration_card(self, *, organization=None, **overrides):
        return self.client.post(
            self.url("lookup", organization, source="ration-card"),
            {"ration_card_number": CARD_NUMBER, **overrides},
            format="json",
        )

    def preview_token(self, **overrides):
        response = self.lookup(**overrides)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["token"]

    def apply(self, token, *, organization=None, source="aadhaar", **overrides):
        return self.client.post(
            self.url("import", organization, source=source),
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

    def test_lookup_is_rate_limited_across_organizations_and_lookup_methods(self):
        allowed_lookups = PDSLookupThrottle().num_requests
        for _ in range(allowed_lookups - 1):
            self.assertEqual(self.lookup().status_code, status.HTTP_200_OK)
        self.assertEqual(self.lookup_ration_card().status_code, status.HTTP_200_OK)

        for lookup in (self.lookup, self.lookup_ration_card):
            response = lookup(organization=self.sibling)
            self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

        self.assertEqual(self.fetch.call_count, allowed_lookups - 1)
        self.fetch_ration_card.assert_called_once_with(CARD_NUMBER)

    def test_ration_card_lookup_validates_identifier_and_returns_private_preview(self):
        for card in (None, "", "12345", "1234567890AB", "\uff10" * 12, 123456789012):
            with self.subTest(card=card):
                response = self.lookup_ration_card(ration_card_number=card)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("ration_card_number", response.data)
        self.fetch_ration_card.assert_not_called()

        response = self.lookup_ration_card()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.fetch_ration_card.assert_called_once_with(CARD_NUMBER)
        self.fetch.assert_not_called()
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.data["address"], self.family.address)
        self.assertEqual(
            [member["name"] for member in response.data["members"]],
            [member.name for member in self.family.members],
        )
        self.assertNotIn(CARD_NUMBER, str(response.data))
        self.assertNotIn("source_reference", str(response.data))
        self.assertFalse(Household.objects.exists())
        self.assertFalse(Patient.objects.exists())

    def test_ration_card_lookup_requires_scoped_permission_and_local_target(self):
        target = Household.objects.create(
            organization=self.sibling, address="Other organization address"
        )
        self.client.force_authenticate(self.staff)
        self.grant(MANAGE_HOUSEHOLDS, CREATE_PATIENTS, LIST_PATIENTS)
        self.assertEqual(
            self.lookup_ration_card().status_code, status.HTTP_403_FORBIDDEN
        )

        self.grant(LOOKUP_HOUSEHOLD)
        self.assertEqual(
            self.lookup_ration_card(organization=self.unrelated).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.lookup_ration_card(household_id=str(target.external_id)).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.fetch_ration_card.assert_not_called()

        self.assertEqual(
            self.lookup_ration_card(
                organization=self.sibling, household_id=str(target.external_id)
            ).status_code,
            status.HTTP_200_OK,
        )
        self.fetch_ration_card.assert_called_once_with(CARD_NUMBER)

    def test_ration_card_confirmation_reuses_household_and_members_from_aadhaar(self):
        self.fetch.return_value = replace(
            self.family,
            members=tuple(
                replace(member, source_reference=None, relationship=None)
                for member in self.family.members
            ),
        )
        original = self.apply(self.preview_token())
        self.assertEqual(original.status_code, status.HTTP_200_OK, original.data)
        household = Household.objects.get(external_id=original.data["id"])
        patient_ids = set(household.patients.values_list("pk", flat=True))
        self.assertEqual(len(patient_ids), len(self.family.members))

        for _ in range(2):
            ration_preview = self.lookup_ration_card()
            self.assertEqual(
                ration_preview.status_code, status.HTTP_200_OK, ration_preview.data
            )
            confirmation = self.apply(ration_preview.data["token"], source="pds")
            self.assertEqual(confirmation.status_code, status.HTTP_200_OK)
            self.assertEqual(confirmation.data["id"], original.data["id"])
            self.assertEqual(self.apply(self.preview_token()).data, original.data)

        self.assertEqual(Household.objects.count(), 1)
        self.assertEqual(Patient.objects.count(), len(self.family.members))
        self.assertEqual(
            set(household.patients.values_list("pk", flat=True)), patient_ids
        )
        people_url = reverse(
            "tn-household-patients",
            kwargs={
                "organization_id": self.organization.external_id,
                "household_id": household.external_id,
            },
        )
        people = self.client.get(people_url).data["results"]
        self.assertEqual(
            {person["name"]: person["relationship"] for person in people},
            {member.name: member.relationship for member in self.family.members},
        )

    def test_ration_card_confirmation_is_bound_to_staff_organization_and_target(self):
        target = Household.objects.create(
            organization=self.organization, address="Verified address"
        )
        preview = self.lookup_ration_card(household_id=str(target.external_id))
        self.assertEqual(preview.status_code, status.HTTP_200_OK, preview.data)
        token = preview.data["token"]
        self.assertEqual(
            self.apply(token, organization=self.sibling, source="pds").status_code,
            status.HTTP_410_GONE,
        )

        self.grant(MANAGE_HOUSEHOLDS, LOOKUP_HOUSEHOLD, CREATE_PATIENTS, LIST_PATIENTS)
        self.client.force_authenticate(self.staff)
        self.assertEqual(
            self.apply(token, source="pds").status_code, status.HTTP_410_GONE
        )
        self.assertFalse(target.patients.exists())

        self.client.force_authenticate(self.admin)
        confirmation = self.apply(token, source="pds")
        self.assertEqual(
            confirmation.status_code, status.HTTP_200_OK, confirmation.data
        )
        self.assertEqual(confirmation.data["id"], str(target.external_id))
        self.assertEqual(confirmation.data["address"], target.address)
        self.assertEqual(target.patients.count(), len(self.family.members))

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
                    "name_tamil": "",
                },
                {
                    "name": "Example Child",
                    "gender": "male",
                    "date_of_birth": "2012-12-25",
                    "phone_number": "+919876543210",
                    "relationship": "Son",
                    "name_tamil": "",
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

        # Each confirmation saves the household again, so only the time changes.
        unchanged = {**original.data, "modified_date": ANY}
        self.assertEqual(self.apply(token, **body).data, unchanged)
        self.assertEqual(self.apply(self.preview_token()).data, unchanged)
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
