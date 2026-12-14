from uuid import uuid4

from rest_framework import status
from rest_framework.test import APITestCase

from care.emr.models.organization import (
    FacilityOrganizationUser,
    Organization,
    OrganizationUser,
)
from care.facility.models.facility import REVERSE_REVERSE_FACILITY_TYPES, Facility
from care.security.models import PermissionModel, RoleModel, RolePermission
from care.security.permissions.base import PermissionController
from care.security.roles.role import RoleContext
from care.users.models import User
from care_tn.models import Household
from care_tn.serializers import HouseholdSerializer

VIEW_HOUSEHOLDS = "can_view_tn_households"
MANAGE_HOUSEHOLDS = "can_manage_tn_households"


def make_facility(name, creator):
    return Facility.objects.create(
        name=name,
        facility_type=REVERSE_REVERSE_FACILITY_TYPES["Other"],
        address="Annagramam",
        created_by=creator,
    )


class FacilityHouseholdAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="tn-facility-household-user")
        cls.admin = User.objects.create_user(
            username="tn-facility-household-admin",
            first_name="Kavya",
            last_name="R",
            is_superuser=True,
        )
        cls.parent = Organization.objects.create(name="District", org_type="govt")
        cls.organization = Organization.objects.create(
            name="First Ward", org_type="govt", parent=cls.parent
        )
        cls.sibling = Organization.objects.create(
            name="Other Ward", org_type="govt", parent=cls.parent
        )
        cls.facility = make_facility("Aviyanur HSC", cls.admin)
        cls.other_facility = make_facility("Oraiyur HSC", cls.admin)
        cls.household = Household.objects.create(
            organization=cls.organization,
            facility=cls.facility,
            address="1 Market Street",
        )
        cls.sibling_household = Household.objects.create(
            organization=cls.sibling, facility=cls.facility, address="2 Temple Street"
        )
        cls.elsewhere = Household.objects.create(
            organization=cls.organization,
            facility=cls.other_facility,
            address="3 Market Street",
        )
        cls.unassigned = Household.objects.create(
            organization=cls.organization, address="4 Market Street"
        )

    def setUp(self):
        self.client.force_authenticate(self.user)

    def grant(self, organization, *slugs):
        role = self.role(RoleContext.GOVT_ORG, *slugs)
        OrganizationUser.objects.create(
            organization=organization, user=self.user, role=role
        )

    def role(self, context, *slugs):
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

    def join(self, facility):
        # A role that can view households, in any of the facility's
        # organizations, gives access.
        role = self.role(RoleContext.FACILITY, VIEW_HOUSEHOLDS)
        FacilityOrganizationUser.objects.create(
            organization=facility.default_internal_organization,
            user=self.user,
            role=role,
        )

    def url(self, facility=None):
        facility = facility or self.facility
        return f"/api/care_tn/facilities/{facility.external_id}/households/"

    def stats(self):
        response = self.client.get(f"{self.url()}stats/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def assert_list(self, *expected, query=None):
        response = self.client.get(self.url(), query)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["count"], len(expected))
        self.assertEqual(
            [item["id"] for item in response.data["results"]],
            [str(household.external_id) for household in expected],
        )
        return response.data["results"]

    def test_listing_requires_authentication(self):
        self.client.force_authenticate(user=None)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_unknown_or_deleted_facility_is_not_found(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get(f"/api/care_tn/facilities/{uuid4()}/households/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        Facility.objects.filter(pk=self.other_facility.pk).update(deleted=True)
        response = self.client.get(self.url(self.other_facility))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_listing_requires_access_to_the_facility(self):
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        # Household access in a government organization is not facility access.
        self.grant(self.parent, VIEW_HOUSEHOLDS, MANAGE_HOUSEHOLDS)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.join(self.other_facility)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_facility_members_see_every_active_household_of_the_facility(self):
        self.join(self.facility)
        [sibling, record] = self.assert_list(self.sibling_household, self.household)
        self.assertEqual(record["facility"], str(self.facility.external_id))
        self.assertEqual(record["organization"], str(self.organization.external_id))
        self.assertEqual(sibling["organization"], str(self.sibling.external_id))

    def test_superusers_see_every_active_household_of_the_facility(self):
        self.client.force_authenticate(self.admin)
        self.assert_list(self.sibling_household, self.household)

        Household.objects.filter(pk=self.sibling_household.pk).update(deleted=True)
        Organization.objects.filter(pk=self.organization.pk).update(deleted=True)
        self.assert_list()

    def test_list_filters_match_the_organization_household_list(self):
        self.client.force_authenticate(self.admin)
        HouseholdSerializer.replace_tags(
            self.household, ["Follow-up", "Address verified"]
        )
        HouseholdSerializer.replace_tags(self.sibling_household, ["follow-up"])

        self.assert_list(
            self.sibling_household, self.household, query={"tag": " FOLLOW-UP "}
        )
        self.assert_list(self.sibling_household, query={"address": "temple"})
        self.assert_list(self.household, query={"visit_status": "verified"})
        self.assert_list(self.sibling_household, query={"visit_status": "not_visited"})

        response = self.client.get(self.url(), {"visit_status": "visited"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_organization_household_records_include_the_facility(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get(
            f"/api/care_tn/organizations/{self.organization.external_id}/households/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            {item["id"]: item["facility"] for item in response.data["results"]},
            {
                str(self.household.external_id): str(self.facility.external_id),
                str(self.elsewhere.external_id): str(self.other_facility.external_id),
                str(self.unassigned.external_id): None,
            },
        )

    def test_list_can_be_sorted_by_address_or_last_update(self):
        self.client.force_authenticate(self.admin)
        self.assert_list(
            self.household, self.sibling_household, query={"ordering": "address"}
        )
        self.assert_list(
            self.sibling_household, self.household, query={"ordering": "-address"}
        )
        self.assert_list(
            self.household, self.sibling_household, query={"ordering": "modified_date"}
        )

        self.household.save()
        self.assert_list(
            self.household, self.sibling_household, query={"ordering": "-modified_date"}
        )

        response = self.client.get(self.url(), {"ordering": "name"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_records_show_when_and_by_whom_they_were_last_updated(self):
        self.client.force_authenticate(self.admin)
        [_, record] = self.assert_list(self.sibling_household, self.household)
        self.assertIsNone(record["updated_by"])
        previous = record["modified_date"]

        response = self.client.patch(
            f"/api/care_tn/organizations/{self.organization.external_id}"
            f"/households/{self.household.external_id}/",
            {"tags": ["Follow-up"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [_, record] = self.assert_list(self.sibling_household, self.household)
        self.assertEqual(
            record["updated_by"],
            {
                "id": str(self.admin.external_id),
                "username": "tn-facility-household-admin",
                "first_name": "Kavya",
                "last_name": "R",
            },
        )
        self.assertGreater(record["modified_date"], previous)

    def test_stats_count_each_status_overall_and_per_area(self):
        HouseholdSerializer.replace_tags(self.household, ["Address verified"])
        HouseholdSerializer.replace_tags(
            self.sibling_household, ["Visited, not verified"]
        )
        Household.objects.create(
            organization=self.sibling, facility=self.facility, address="5 Temple Street"
        )
        first_ward = {
            "organization": str(self.organization.external_id),
            "name": "First Ward",
            "total": 1,
            "verified": 1,
            "not_verified": 0,
            "not_visited": 0,
        }
        other_ward = {
            "organization": str(self.sibling.external_id),
            "name": "Other Ward",
            "total": 2,
            "verified": 0,
            "not_verified": 1,
            "not_visited": 1,
        }
        expected = {"total": 3, "verified": 1, "not_verified": 1, "not_visited": 1}
        expected["areas"] = [first_ward, other_ward]

        self.join(self.facility)
        self.assertEqual(self.stats(), expected)

        self.client.force_authenticate(self.admin)
        self.assertEqual(self.stats(), expected)

    def test_stats_need_a_known_facility_access_and_authentication(self):
        response = self.client.get(f"{self.url()}stats/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(self.admin)
        response = self.client.get(
            f"/api/care_tn/facilities/{uuid4()}/households/stats/"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(user=None)
        response = self.client.get(f"{self.url()}stats/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
