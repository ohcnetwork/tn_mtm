from uuid import uuid4

from rest_framework import status
from rest_framework.test import APITestCase

from care.emr.models.organization import FacilityOrganizationUser, Organization
from care.emr.models.patient import Patient
from care.facility.models.facility import REVERSE_REVERSE_FACILITY_TYPES, Facility
from care.security.models import PermissionModel, RoleModel, RolePermission
from care.security.permissions.base import PermissionController
from care.security.permissions.patient import PatientPermissions
from care.security.roles.role import RoleContext
from care.users.models import User
from care_tn.models import Household, PatientPrimaryFacility
from care_tn.permissions import HouseholdPermissions

LIST_PATIENTS = PatientPermissions.can_list_patients.name
VIEW_HOUSEHOLDS = HouseholdPermissions.can_view_tn_households.name
MANAGE_HOUSEHOLDS = HouseholdPermissions.can_manage_tn_households.name


class FacilityAccessAPITests(APITestCase):
    """A role in an HSC reaches the HSC's households and the people whose
    primary facility it is, and nothing of another HSC."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="tn-hsc-staff")
        admin = User.objects.create_user(username="tn-hsc-admin", is_superuser=True)
        cls.organization = Organization.objects.create(name="Ward", org_type="govt")
        cls.facility, cls.other_facility = (
            Facility.objects.create(
                name=name,
                facility_type=REVERSE_REVERSE_FACILITY_TYPES["Other"],
                address="Annagramam",
                created_by=admin,
            )
            for name in ("Aviyanur HSC", "Oraiyur HSC")
        )
        cls.patient = cls.create_patient("Aviyanur Person", cls.facility)
        cls.elsewhere = cls.create_patient("Oraiyur Person", cls.other_facility)
        cls.household = Household.objects.create(
            organization=cls.organization, facility=cls.facility, address="1 Street"
        )
        cls.household.patients.add(cls.patient)
        cls.other_household = Household.objects.create(
            organization=cls.organization,
            facility=cls.other_facility,
            address="2 Street",
        )

    @classmethod
    def create_patient(cls, name, facility, **fields):
        patient = Patient.objects.create(
            name=name, year_of_birth=1990, geo_organization=cls.organization, **fields
        )
        if facility:
            PatientPrimaryFacility.objects.create(patient=patient, facility=facility)
        return patient

    def setUp(self):
        self.client.force_authenticate(self.user)

    def join(self, facility, *slugs):
        metadata = PermissionController.get_permissions()
        role = RoleModel.objects.create(
            name=f"Test role {uuid4()}", contexts=[RoleContext.FACILITY.value]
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
        FacilityOrganizationUser.objects.create(
            organization=facility.default_internal_organization,
            user=self.user,
            role=role,
        )

    def household_url(self, household, path=""):
        return (
            f"/api/care_tn/organizations/{self.organization.external_id}"
            f"/households/{household.external_id}/{path}"
        )

    def get_ids(self, url, key=None):
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return [
            str(item[key]["id"] if key else item["id"])
            for item in response.data["results"]
        ]

    def test_list_role_reaches_primary_facility_people_only(self):
        self.join(self.facility, LIST_PATIENTS)
        mine = [str(self.patient.external_id)]
        self.assertEqual(self.get_ids("/api/care_tn/people/", "patient"), mine)
        self.assertEqual(self.get_ids("/api/v1/patient/"), mine)

        response = self.client.get(f"/api/v1/patient/{self.patient.external_id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response = self.client.get(f"/api/v1/patient/{self.elsewhere.external_id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        link = PatientPrimaryFacility.objects.get(patient=self.elsewhere)
        response = self.client.get(f"/api/care_tn/people/{link.external_id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_role_without_list_permission_reaches_no_people(self):
        self.join(self.facility, VIEW_HOUSEHOLDS)
        self.assertEqual(self.get_ids("/api/care_tn/people/", "patient"), [])

    def test_view_role_opens_its_households_read_only(self):
        self.join(self.facility, VIEW_HOUSEHOLDS, LIST_PATIENTS)
        url = self.household_url(self.household)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.get_ids(self.household_url(self.household, "patients/")),
            [str(self.patient.external_id)],
        )
        for response in (
            self.client.patch(url, {"address": "3 Street"}, format="json"),
            self.client.get(self.household_url(self.other_household)),
            self.client.get(
                f"/api/care_tn/organizations/{self.organization.external_id}/households/"
            ),
        ):
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_manage_role_edits_and_adds_people_it_registered(self):
        self.join(self.facility, MANAGE_HOUSEHOLDS, LIST_PATIENTS)
        url = self.household_url(self.household)
        response = self.client.patch(url, {"address": "3 Street"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        registered = self.create_patient("New Person", None, created_by=self.user)
        response = self.client.put(f"{url}patients/{registered.external_id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(
            PatientPrimaryFacility.objects.get(patient=registered).facility,
            self.facility,
        )
        response = self.client.put(f"{url}patients/{self.elsewhere.external_id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
