from uuid import uuid4

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from care.emr.models.organization import Organization, OrganizationUser
from care.security.models import PermissionModel, RoleModel, RolePermission
from care.security.permissions.patient import PatientPermissions
from care.users.models import User
from care_tn.models import Household, HouseholdTag, normalize_household_tag
from care_tn.permissions import HouseholdPermissions

VERIFIED = "Address verified"
NOT_VERIFIED = "Visited, not verified"


class HouseholdStatsTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user(username="household-stats-staff")
        cls.superuser = User.objects.create_user(
            username="household-stats-superuser", is_superuser=True
        )
        cls.state = cls.organization("State")
        cls.district = cls.organization("District", parent=cls.state)
        cls.block = cls.organization("Block", parent=cls.district)
        cls.village = cls.organization("Village", parent=cls.block)
        cls.street = cls.organization("Street", parent=cls.village)
        cls.empty = cls.organization("Empty street", parent=cls.village)
        cls.deleted = cls.organization("Deleted street", parent=cls.village)
        cls.other_village = cls.organization("Next village", parent=cls.block)
        cls.other_district = cls.organization("Next district", parent=cls.state)
        cls.other_state = cls.organization("Other state")

        cls.household(cls.state)
        cls.household(cls.district, NOT_VERIFIED)
        cls.household(cls.block, VERIFIED)
        cls.household(cls.village, VERIFIED, NOT_VERIFIED)
        cls.household(cls.street, "ADDRESS VERIFIED")
        cls.unvisited = cls.household(cls.street, "Follow up")
        cls.household(cls.street, VERIFIED).delete()
        cls.household(cls.deleted, VERIFIED)
        cls.deleted.delete()
        cls.household(cls.other_village)
        cls.household(cls.other_district, NOT_VERIFIED)
        cls.household(cls.other_state, VERIFIED)

    @staticmethod
    def organization(name, *, parent=None):
        return Organization.objects.create(name=name, org_type="govt", parent=parent)

    @staticmethod
    def household(organization, *labels):
        household = Household.objects.create(
            organization=organization, address="1 Example Street"
        )
        tags = [
            HouseholdTag.objects.get_or_create(
                organization=organization,
                normalized_name=normalize_household_tag(label),
                defaults={"name": label},
            )[0]
            for label in labels
        ]
        household.tags.set(tags)
        return household

    def grant(self, organization, permission):
        stored_permission, _ = PermissionModel.objects.get_or_create(
            slug=permission.name,
            defaults={
                "name": permission.value.name,
                "description": permission.value.description,
                "context": permission.value.context.value,
            },
        )
        role = RoleModel.objects.create(name="Household stats role")
        RolePermission.objects.create(role=role, permission=stored_permission)
        OrganizationUser.objects.create(
            user=self.staff, role=role, organization=organization
        )
        self.client.force_authenticate(self.staff)

    def get_stats(self, *organizations):
        response = self.client.post(
            reverse("tn-household-stats"),
            {"organization_ids": [str(org.external_id) for org in organizations]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["results"]

    @staticmethod
    def row(organization, total=0, verified=0, not_verified=0, not_visited=0):
        return {
            "organization": str(organization.external_id),
            "total": total,
            "verified": verified,
            "not_verified": not_verified,
            "not_visited": not_visited,
        }

    def test_rolls_up_all_levels_and_counts_each_household_once_per_area(self):
        self.grant(self.state, HouseholdPermissions.can_view_tn_households)
        self.assertCountEqual(
            self.get_stats(
                self.state,
                self.district,
                self.village,
                self.street,
                self.empty,
                self.deleted,
                self.other_district,
                self.other_state,
            ),
            [
                self.row(
                    self.state, total=8, verified=3, not_verified=2, not_visited=3
                ),
                self.row(
                    self.district, total=6, verified=3, not_verified=1, not_visited=2
                ),
                self.row(self.village, total=3, verified=2, not_visited=1),
                self.row(self.street, total=2, verified=1, not_visited=1),
                self.row(self.empty),
                self.row(self.other_district, total=1, not_verified=1),
            ],
        )

    def test_child_role_cannot_obtain_parent_or_sibling_counts(self):
        self.grant(self.village, HouseholdPermissions.can_view_tn_households)
        self.assertCountEqual(
            self.get_stats(self.block, self.village, self.street, self.other_village),
            [
                self.row(self.village, total=3, verified=2, not_visited=1),
                self.row(self.street, total=2, verified=1, not_visited=1),
            ],
        )

    def test_patient_permissions_do_not_expose_household_counts(self):
        self.grant(self.state, PatientPermissions.can_list_patients)
        self.assertEqual(self.get_stats(self.state, self.village), [])

    def test_nonexistent_ids_are_omitted_and_request_is_bounded(self):
        self.client.force_authenticate(self.superuser)
        url = reverse("tn-household-stats")
        response = self.client.post(
            url,
            {"organization_ids": [str(uuid4()), str(self.empty.external_id)]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["results"], [self.row(self.empty)])

        for invalid_ids in ([], ["invalid"], [str(self.empty.external_id)] * 201):
            with self.subTest(length=len(invalid_ids)):
                response = self.client.post(
                    url, {"organization_ids": invalid_ids}, format="json"
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_batch_query_count_does_not_grow_for_each_organization(self):
        self.grant(self.state, HouseholdPermissions.can_view_tn_households)
        siblings = [
            self.organization(f"Street {number}", parent=self.village)
            for number in range(20)
        ]
        for sibling in siblings:
            self.household(sibling, NOT_VERIFIED)

        self.get_stats(self.empty)
        with CaptureQueriesContext(connection) as single:
            self.get_stats(self.village)
        with CaptureQueriesContext(connection) as batch:
            results = self.get_stats(self.village, *siblings)

        self.assertEqual(len(results), 21)
        self.assertLessEqual(len(batch), len(single) + 2)

    def test_edits_are_reflected_in_ancestor_stats(self):
        self.grant(self.village, HouseholdPermissions.can_manage_tn_households)
        self.assertEqual(
            self.get_stats(self.village),
            [self.row(self.village, total=3, verified=2, not_visited=1)],
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                reverse(
                    "tn-household-detail",
                    kwargs={
                        "organization_id": self.street.external_id,
                        "household_id": self.unvisited.external_id,
                    },
                ),
                {"tags": ["Follow up", NOT_VERIFIED]},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.get_stats(self.village),
            [self.row(self.village, total=3, verified=2, not_verified=1)],
        )
