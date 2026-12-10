from care.emr.models.organization import Organization, OrganizationUser
from care.security.models import PermissionModel, RoleModel, RolePermission
from care.security.permissions.base import PermissionController
from care.security.roles.role import RoleContext
from care.users.models import User
from rest_framework import status
from rest_framework.test import APITestCase


class HouseholdTagAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username="household-tag-admin", is_superuser=True
        )
        cls.staff = User.objects.create_user(username="household-tag-staff")
        cls.organization = Organization.objects.create(
            name="Ward East", org_type="govt"
        )
        cls.other_organization = Organization.objects.create(
            name="Ward West", org_type="govt"
        )

    def setUp(self):
        self.client.force_authenticate(self.admin)

    def collection_url(self, organization=None):
        organization = organization or self.organization
        return f"/api/care_tn/organizations/{organization.external_id}/households/"

    def create_household(self, *, organization=None, **fields):
        response = self.client.post(
            self.collection_url(organization),
            {"address": "1 Example Street", **fields},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data

    def grant_household_permission(self, role, slug):
        metadata = PermissionController.get_permissions()[slug]
        permission, _ = PermissionModel.objects.get_or_create(
            slug=slug,
            defaults={
                "name": metadata.name,
                "description": metadata.description,
                "context": metadata.context.value,
            },
        )
        RolePermission.objects.create(role=role, permission=permission)

    def test_create_defaults_to_empty_tags_and_reuses_labels_within_organization(self):
        self.assertEqual(self.create_household()["tags"], [])
        household = self.create_household(tags=[" Café  ", "CAFE\u0301", "Follow-up"])
        self.assertCountEqual(household["tags"], ["Café", "Follow-up"])
        self.assertEqual(self.create_household(tags=["café"])["tags"], ["Café"])
        self.assertEqual(
            self.create_household(organization=self.other_organization, tags=["CAFÉ"])[
                "tags"
            ],
            ["CAFÉ"],
        )

    def test_filter_matches_complete_normalized_labels_only_in_requested_organization(
        self,
    ):
        matching = self.create_household(tags=["Café"])
        self.create_household(tags=["Café visit"])
        self.create_household(organization=self.other_organization, tags=["CAFÉ"])

        response = self.client.get(self.collection_url(), {"tag": "  CAFE\u0301  "})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], matching["id"])
        self.assertEqual(response.data["results"][0]["tags"], ["Café"])

    def test_patch_keeps_unspecified_tags_and_explicit_lists_replace_or_clear(self):
        household = self.create_household(tags=["Visited", "Priority"])
        url = f"{self.collection_url()}{household['id']}/"
        response = self.client.patch(
            url, {"address": "2 Example Street"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertCountEqual(response.data["tags"], ["Visited", "Priority"])

        response = self.client.patch(url, {"tags": [" Follow-up "]}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["tags"], ["Follow-up"])

        response = self.client.patch(url, {"tags": []}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.client.get(url).data["tags"], [])

    def test_invalid_tag_input_does_not_modify_household(self):
        household = self.create_household(tags=["Visited"])
        url = f"{self.collection_url()}{household['id']}/"

        for tags in (None, "Priority", ["   "], ["x" * 101], [{"name": "Priority"}]):
            with self.subTest(tags=tags):
                response = self.client.patch(
                    url, {"address": "New address", "tags": tags}, format="json"
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("tags", response.data)

        detail = self.client.get(url).data
        self.assertEqual(detail["address"], household["address"])
        self.assertEqual(detail["tags"], ["Visited"])

    def test_readers_can_see_tags_and_managers_can_edit_only_their_organization(self):
        household = self.create_household(tags=["Visited"])
        other_household = self.create_household(organization=self.other_organization)
        role = RoleModel.objects.create(
            name="Household tag staff", contexts=[RoleContext.GOVT_ORG.value]
        )
        OrganizationUser.objects.create(
            organization=self.organization, user=self.staff, role=role
        )
        self.grant_household_permission(role, "can_view_tn_households")
        self.client.force_authenticate(self.staff)
        url = f"{self.collection_url()}{household['id']}/"

        self.assertEqual(self.client.get(url).data["tags"], ["Visited"])
        options = self.client.options(self.collection_url())
        self.assertEqual(options.status_code, status.HTTP_200_OK, options.data)
        self.assertNotIn("POST", options.data.get("actions", {}))
        data = {"tags": ["Follow-up"]}
        self.assertEqual(
            self.client.patch(url, data, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.grant_household_permission(role, "can_manage_tn_households")
        options = self.client.options(self.collection_url())
        self.assertEqual(options.status_code, status.HTTP_200_OK, options.data)
        self.assertIn("tags", options.data["actions"]["POST"])
        response = self.client.patch(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["tags"], ["Follow-up"])

        other_url = (
            f"{self.collection_url(self.other_organization)}{other_household['id']}/"
        )
        self.assertEqual(
            self.client.patch(other_url, data, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )
