from uuid import uuid4

from care.emr.models.organization import Organization, OrganizationUser
from care.emr.models.patient import Patient, PatientOrganization
from care.emr.resources.role.spec import RoleCreateSpec
from care.security.models import PermissionModel, RoleModel, RolePermission
from care.security.permissions.base import PermissionController
from care.security.permissions.patient import PatientPermissions
from care.security.roles.role import RoleContext
from care.users.models import User
from django.urls import Resolver404, resolve
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from care_tn.models import Household

VIEW_HOUSEHOLDS = "can_view_tn_households"
MANAGE_HOUSEHOLDS = "can_manage_tn_households"
LIST_PATIENTS = PatientPermissions.can_list_patients.name


class HouseholdAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="tn-household-user")
        cls.admin = User.objects.create_user(
            username="tn-household-admin", is_superuser=True
        )
        cls.parent = Organization.objects.create(name="District", org_type="govt")
        cls.organization = Organization.objects.create(
            name="First Ward", org_type="govt", parent=cls.parent
        )
        cls.sibling = Organization.objects.create(
            name="Other Ward", org_type="govt", parent=cls.parent
        )
        cls.household = Household.objects.create(
            organization=cls.organization, address="1 Example Street"
        )
        cls.other_household = Household.objects.create(
            organization=cls.sibling, address="2 Example Street"
        )
        cls.patient = Patient.objects.create(
            name="First Patient", year_of_birth=1992, geo_organization=cls.organization
        )
        cls.other_patient = Patient.objects.create(
            name="Other Patient", year_of_birth=1993, geo_organization=cls.sibling
        )

    def setUp(self):
        self.client.force_authenticate(self.user)

    def grant(self, organization, *slugs):
        metadata = PermissionController.get_permissions()
        role = RoleModel.objects.create(
            name=f"Test role {uuid4()}", contexts=[RoleContext.GOVT_ORG.value]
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
            organization=organization,
            user=self.user,
            role=role,
        )

    def collection_url(self, organization=None):
        organization = organization or self.organization
        return f"/api/care_tn/organizations/{organization.external_id}/households/"

    def household_url(self, household=None, *, organization=None):
        household = household or self.household
        return f"{self.collection_url(organization)}{household.external_id}/"

    def patients_url(self):
        return f"{self.household_url()}patients/"

    def membership_url(self, patient=None):
        return f"{self.patients_url()}{(patient or self.patient).external_id}/"

    def assert_list(self, url, *expected):
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["count"], len(expected))
        self.assertEqual(
            [item["id"] for item in response.data["results"]],
            [str(obj.external_id) for obj in expected],
        )

    def test_household_permissions_can_be_assigned_to_a_care_role(self):
        role = RoleCreateSpec.model_validate(
            {
                "name": "Tamil Nadu households",
                "contexts": [RoleContext.GOVT_ORG],
                "permissions": [VIEW_HOUSEHOLDS, MANAGE_HOUSEHOLDS],
            }
        )
        self.assertCountEqual(
            [permission.value for permission in role.permissions],
            [VIEW_HOUSEHOLDS, MANAGE_HOUSEHOLDS],
        )

    def test_household_listing_requires_staff_authentication(self):
        self.grant(self.organization, VIEW_HOUSEHOLDS)
        self.client.force_authenticate(user=None)
        response = self.client.get(self.collection_url())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        token = AccessToken.for_user(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assert_list(self.collection_url(), self.household)

    def test_read_permission_inherits_but_household_lookup_is_exactly_scoped(self):
        self.grant(self.parent, VIEW_HOUSEHOLDS)
        self.assert_list(self.collection_url(), self.household)
        self.assert_list(self.collection_url(self.sibling), self.other_household)
        self.assert_list(self.collection_url(self.parent))
        self.assertEqual(
            self.client.get(self.household_url()).status_code, status.HTTP_200_OK
        )
        self.assertEqual(
            self.client.get(self.household_url(organization=self.sibling)).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_patient_permissions_do_not_grant_household_access(self):
        self.grant(self.parent, LIST_PATIENTS)
        self.assertEqual(
            self.client.get(self.collection_url()).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_read_only_role_cannot_write_or_access_sibling_organization(self):
        self.grant(self.organization, VIEW_HOUSEHOLDS, LIST_PATIENTS)
        self.assert_list(self.collection_url(), self.household)
        self.assertEqual(
            self.client.get(self.collection_url(self.sibling)).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        mutations = (
            (self.client.post, self.collection_url(), {"address": "New address"}),
            (self.client.patch, self.household_url(), {"address": "New address"}),
            (self.client.delete, self.household_url(), {}),
            (self.client.put, self.membership_url(), {}),
            (self.client.delete, self.membership_url(), {}),
        )
        for method, url, data in mutations:
            with self.subTest(method=method.__name__, url=url):
                self.assertEqual(
                    method(url, data, format="json").status_code,
                    status.HTTP_403_FORBIDDEN,
                )

    def test_create_and_update_require_address_and_take_organization_from_route(self):
        self.grant(self.organization, MANAGE_HOUSEHOLDS)
        for data in ({}, {"address": ""}, {"address": "  "}, {"address": None}):
            with self.subTest(data=data):
                response = self.client.post(self.collection_url(), data, format="json")
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("address", response.data)

        response = self.client.post(
            self.collection_url(),
            {"address": "New address", "organization": str(self.sibling.external_id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            response.data["organization"], str(self.organization.external_id)
        )
        created = Household.objects.get(external_id=response.data["id"])
        self.assertEqual(created.organization_id, self.organization.id)
        page = self.client.get(self.collection_url(), {"limit": 1})
        self.assertEqual(page.status_code, status.HTTP_200_OK, page.data)
        self.assertEqual(page.data["count"], 2)
        self.assertEqual(len(page.data["results"]), 1)

        response = self.client.patch(
            self.household_url(created),
            {
                "address": "Updated address",
                "organization": str(self.sibling.external_id),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        created.refresh_from_db()
        self.assertEqual(created.address, "Updated address")
        self.assertEqual(created.organization_id, self.organization.id)

    def test_patient_membership_is_organization_scoped_and_retry_safe(self):
        self.grant(self.parent, MANAGE_HOUSEHOLDS, LIST_PATIENTS)
        second_patient = Patient.objects.create(
            name="Second Patient",
            year_of_birth=1994,
            geo_organization=self.organization,
        )
        self.assert_list(self.patients_url())
        for _ in range(2):
            response = self.client.put(self.membership_url(), {}, format="json")
            self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        response = self.client.put(
            self.membership_url(second_patient), {}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assert_list(self.patients_url(), self.patient, second_patient)
        self.assertEqual(self.household.patients.count(), 2)
        self.assertEqual(
            self.client.put(self.membership_url(self.other_patient), {}).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        with self.assertRaises(Resolver404):
            resolve(f"{self.patients_url()}invalid/")
        for _ in range(2):
            response = self.client.delete(self.membership_url())
            self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assert_list(self.patients_url(), second_patient)

    def test_household_management_does_not_grant_patient_visibility(self):
        self.grant(self.organization, MANAGE_HOUSEHOLDS)
        self.household.patients.add(self.patient)
        self.assert_list(self.collection_url(), self.household)
        self.assert_list(self.patients_url())
        self.assertEqual(
            self.client.put(self.membership_url(), {}).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.delete(self.membership_url()).status_code,
            status.HTTP_204_NO_CONTENT,
        )
        self.assertTrue(self.household.patients.filter(pk=self.patient.pk).exists())

    def test_membership_uses_live_patient_organization_affiliation(self):
        self.client.force_authenticate(self.admin)
        affiliation = PatientOrganization.objects.create(
            patient=self.other_patient, organization=self.organization
        )
        response = self.client.put(self.membership_url(self.other_patient), {})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assert_list(self.patients_url(), self.other_patient)
        affiliation.delete()
        self.assert_list(self.patients_url())

    def test_delete_hides_household_and_its_memberships(self):
        self.grant(self.organization, MANAGE_HOUSEHOLDS, LIST_PATIENTS)
        self.household.patients.add(self.patient)
        response = self.client.delete(self.household_url())
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.household.refresh_from_db()
        self.assertTrue(self.household.deleted)
        self.assert_list(self.collection_url())
        for url in (self.household_url(), self.patients_url()):
            with self.subTest(url=url):
                self.assertEqual(
                    self.client.get(url).status_code, status.HTTP_404_NOT_FOUND
                )
