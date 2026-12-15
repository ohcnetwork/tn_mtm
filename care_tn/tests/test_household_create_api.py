from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APITestCase

from care.emr.locks.billing import PatientCreateLock
from care.emr.models.organization import (
    FacilityOrganizationUser,
    Organization,
    OrganizationUser,
)
from care.emr.models.patient import Patient
from care.facility.models.facility import REVERSE_REVERSE_FACILITY_TYPES, Facility
from care.security.models import PermissionModel, RoleModel, RolePermission
from care.security.permissions.base import PermissionController
from care.security.permissions.patient import PatientPermissions
from care.security.roles.role import RoleContext
from care.users.models import User
from care_tn.models import Household, PatientPrimaryFacility
from care_tn.permissions import HouseholdPermissions

VIEW_HOUSEHOLDS = HouseholdPermissions.can_view_tn_households.name
MANAGE_HOUSEHOLDS = HouseholdPermissions.can_manage_tn_households.name
CREATE_PATIENT = PatientPermissions.can_create_patient.name


class HouseholdCreateAPITests(APITestCase):
    """HSC staff register households in the areas their facility serves, and
    people straight into a household."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="tn-hsc-staff")
        admin = User.objects.create_user(username="tn-hsc-admin", is_superuser=True)
        state = Organization.objects.create(name="Tamil Nadu", org_type="govt")
        cls.district = cls.area("Cuddalore", state)
        block = cls.area("Annagramam Block", cls.district)
        cls.aviyanur = cls.area("Aviyanur Panchayat", block)
        cls.ward = cls.area("1: Habitation 1", cls.aviyanur)
        cls.other_ward = cls.area("2: Habitation 2", cls.aviyanur)
        cls.poondi_ward = cls.area("1: Habitation 1", cls.area("Poondi", block))
        cls.outside = cls.area("1: Habitation 1", cls.area("Villupuram", state))
        cls.facility = Facility.objects.create(
            name="Aviyanur HSC",
            facility_type=REVERSE_REVERSE_FACILITY_TYPES["Other"],
            address="Annagramam",
            geo_organization=cls.district,
            created_by=admin,
        )
        cls.household = Household.objects.create(
            organization=cls.ward, facility=cls.facility, address="1 Street"
        )

    @staticmethod
    def area(name, parent):
        return Organization.objects.create(name=name, org_type="govt", parent=parent)

    def setUp(self):
        self.client.force_authenticate(self.user)
        self.addCleanup(PatientCreateLock().release)

    @staticmethod
    def role(context, *slugs):
        metadata = PermissionController.get_permissions()
        role = RoleModel.objects.create(
            name=f"Test role {uuid4()}", contexts=[context.value]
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
        return role

    def join(self, *slugs):
        FacilityOrganizationUser.objects.create(
            organization=self.facility.default_internal_organization,
            user=self.user,
            role=self.role(RoleContext.FACILITY, *slugs),
        )

    def join_area(self, area, *slugs):
        OrganizationUser.objects.create(
            organization=area,
            user=self.user,
            role=self.role(RoleContext.GOVT_ORG, *slugs),
        )

    @property
    def households_url(self):
        return f"/api/care_tn/facilities/{self.facility.external_id}/households/"

    @property
    def members_url(self):
        return (
            f"/api/care_tn/organizations/{self.ward.external_id}"
            f"/households/{self.household.external_id}/patients/"
        )

    def areas(self, **params):
        response = self.client.get(
            f"/api/care_tn/facilities/{self.facility.external_id}/areas/", params
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["results"]

    def create_household(self, area, **fields):
        return self.client.post(
            self.households_url,
            {
                "organization": str(area.external_id),
                "address": "9 New Street",
                **fields,
            },
            format="json",
        )

    def register(self, **fields):
        person = {
            "name": "Meena",
            "gender": "female",
            "phone_number": "+919443011872",
            "age": 34,
            "address": "1 Street",
            **fields,
        }
        # Care frees its patient create lock once the request commits.
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.members_url, person, format="json")

    def test_areas_list_where_the_facility_has_households(self):
        self.join(VIEW_HOUSEHOLDS)
        self.assertEqual(
            self.areas(),
            [
                {
                    "id": str(self.ward.external_id),
                    "name": "1: Habitation 1",
                    "parents": ["Annagramam Block", "Aviyanur Panchayat"],
                    "households": 1,
                }
            ],
        )

    def test_area_search_matches_wards_or_their_panchayat_it_serves(self):
        self.join(VIEW_HOUSEHOLDS)
        by_name = [area["id"] for area in self.areas(search="habitation")]
        # Areas holding the facility's households first; never areas outside it.
        self.assertEqual(by_name[0], str(self.ward.external_id))
        self.assertCountEqual(
            by_name,
            [
                str(area.external_id)
                for area in (self.ward, self.other_ward, self.poondi_ward)
            ],
        )
        self.assertEqual(
            [area["id"] for area in self.areas(search="poondi")],
            [str(self.poondi_ward.external_id)],
        )

    def test_areas_need_a_household_role_in_the_facility(self):
        response = self.client.get(
            f"/api/care_tn/facilities/{self.facility.external_id}/areas/"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_manage_role_creates_a_household_in_the_facility(self):
        self.join(MANAGE_HOUSEHOLDS)
        response = self.create_household(self.other_ward, tags=["New"])
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            response.data["organization"], str(self.other_ward.external_id)
        )
        self.assertEqual(response.data["facility"], str(self.facility.external_id))
        self.assertEqual(response.data["tags"], ["New"])
        household = Household.objects.get(external_id=response.data["id"])
        self.assertEqual(household.created_by, self.user)

    def test_area_role_creates_a_household_in_its_area(self):
        self.join_area(self.aviyanur, MANAGE_HOUSEHOLDS)
        self.join(VIEW_HOUSEHOLDS)
        response = self.create_household(self.other_ward)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_view_role_cannot_create_a_household(self):
        self.join(VIEW_HOUSEHOLDS)
        response = self.create_household(self.other_ward)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Household.objects.filter(address="9 New Street").exists())

    def test_household_must_be_in_an_area_the_facility_serves(self):
        self.join(MANAGE_HOUSEHOLDS)
        for area in (self.outside, self.district.parent):
            response = self.create_household(area)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("organization", response.data)
        response = self.create_household(self.ward, address=" ")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("address", response.data)

    def test_registers_a_person_into_the_household(self):
        self.join(MANAGE_HOUSEHOLDS, CREATE_PATIENT)
        response = self.register()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["name"], "Meena")
        self.assertIsNone(response.data["relationship"])
        patient = Patient.objects.get(external_id=response.data["id"])
        self.assertEqual(patient.geo_organization, self.ward)
        self.assertTrue(self.household.patients.filter(pk=patient.pk).exists())
        self.assertEqual(
            PatientPrimaryFacility.objects.get(patient=patient).facility,
            self.facility,
        )

    def test_invalid_person_answers_as_care_and_creates_nothing(self):
        self.join(MANAGE_HOUSEHOLDS, CREATE_PATIENT)
        response = self.register(gender="unknown")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["errors"][0]["loc"], ["gender"])
        self.assertFalse(Patient.objects.filter(name="Meena").exists())

    def test_registering_needs_both_household_and_patient_permissions(self):
        for slugs in ((VIEW_HOUSEHOLDS, CREATE_PATIENT), (MANAGE_HOUSEHOLDS,)):
            with self.subTest(slugs=slugs):
                FacilityOrganizationUser.objects.filter(user=self.user).delete()
                self.join(*slugs)
                response = self.register()
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
                self.assertFalse(Patient.objects.filter(name="Meena").exists())

    def test_failed_link_undoes_the_person_and_frees_care_lock(self):
        self.join(MANAGE_HOUSEHOLDS, CREATE_PATIENT)
        with (
            patch("care_tn.views.add_member", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.register()
        self.assertFalse(Patient.objects.filter(name="Meena").exists())
        self.assertIsNone(cache.get(PatientCreateLock().key))
