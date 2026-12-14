import json
import os
from unittest.mock import patch

import requests
from django.core.handlers.base import BaseHandler
from django.db import connection
from django.urls import resolve, reverse
from rest_framework import status
from rest_framework.test import APITestCase

from care.emr.models.organization import Organization, OrganizationUser
from care.security.models import PermissionModel, RoleModel, RolePermission
from care.users.models import User
from care_tn.models import Household
from care_tn.nhm_households import NHMImportError, fetch_nhm_addresses
from care_tn.permissions import HouseholdPermissions
from care_tn.provider_errors import ProviderFailure


class NHMHouseholdImportAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.parent = Organization.objects.create(name="Demo district", org_type="govt")
        cls.organization = Organization.objects.create(
            name="Demo village", org_type="govt", parent=cls.parent
        )
        cls.sibling = Organization.objects.create(
            name="Other village", org_type="govt", parent=cls.parent
        )
        cls.manager = User.objects.create_user(username="nhm-household-manager")
        cls.viewer = User.objects.create_user(username="nhm-household-viewer")
        cls.superuser = User.objects.create_user(
            username="nhm-household-superuser", is_superuser=True
        )
        cls.grant(
            cls.manager, cls.parent, HouseholdPermissions.can_manage_tn_households
        )
        cls.grant(
            cls.viewer, cls.organization, HouseholdPermissions.can_view_tn_households
        )

    @staticmethod
    def grant(user, organization, permission):
        role = RoleModel.objects.create(name=f"NHM {user.username}")
        # Migrations already store some of the plug's permissions.
        stored_permission, _ = PermissionModel.objects.get_or_create(
            slug=permission.name,
            defaults={
                "name": permission.value.name,
                "description": permission.value.description,
                "context": permission.value.context.value,
            },
        )
        RolePermission.objects.create(role=role, permission=stored_permission)
        OrganizationUser.objects.create(organization=organization, role=role, user=user)

    def setUp(self):
        self.url = self.import_url(self.organization)
        self.mapping = json.dumps(
            {
                str(self.organization.external_id): ["TEST-01"],
                str(self.sibling.external_id): ["TEST-02"],
            }
        )
        self.enterContext(
            patch.dict(os.environ, {"NHM_ORGANIZATION_SHOPS": self.mapping})
        )
        self.fetch = self.enterContext(
            patch(
                "care_tn.views.fetch_nhm_addresses",
                return_value=["1 Example Road", "  1 example   road", "2 Example Road"],
            )
        )
        self.client.force_authenticate(self.manager)

    @staticmethod
    def import_url(organization):
        return reverse(
            "tn-household-import-nhm",
            kwargs={"organization_id": organization.external_id},
        )

    def test_import_requires_organization_management_permission(self):
        self.client.force_authenticate(self.viewer)
        self.assertEqual(
            self.client.options(self.url).status_code, status.HTTP_403_FORBIDDEN
        )
        response = self.client.post(
            self.url, {"ration_shop_code": "TEST-01"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.fetch.assert_not_called()

    def test_preview_validates_inputs_and_defaults_to_no_writes(self):
        self.assertEqual(self.client.options(self.url).status_code, status.HTTP_200_OK)
        response = self.client.post(
            self.url, {"ration_shop_code": "TEST-01", "district_id": 0}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.fetch.assert_not_called()

        response = self.client.post(
            self.url,
            {"ration_shop_code": " test-01 ", "district_id": 9, "village_id": None},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            response.data, {"fetched": 3, "created": 2, "skipped": 1, "dry_run": True}
        )
        self.fetch.assert_called_once_with(
            "TEST-01", district_id=9, taluk_id=None, village_id=None
        )
        self.assertFalse(Household.objects.exists())

    def test_management_does_not_grant_access_to_unmapped_shops(self):
        for url, shop in (
            (self.url, "TEST-02"),
            (self.import_url(self.sibling), "TEST-01"),
        ):
            with self.subTest(url=url):
                response = self.client.post(
                    url, {"ration_shop_code": shop}, format="json"
                )
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        for mapping in (
            "",
            "{",
            "[]",
            json.dumps({str(self.organization.external_id): "TEST-01"}),
        ):
            with patch.dict(os.environ, {"NHM_ORGANIZATION_SHOPS": mapping}):
                response = self.client.post(
                    self.url, {"ration_shop_code": "TEST-01"}, format="json"
                )
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.fetch.assert_not_called()

    def test_superuser_can_use_an_unmapped_shop(self):
        self.client.force_authenticate(self.superuser)
        response = self.client.post(
            self.url, {"ration_shop_code": "OTHER"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.fetch.assert_called_once_with(
            "OTHER", district_id=None, taluk_id=None, village_id=None
        )

    def test_import_by_shop_code_lists_households_in_the_selected_village(self):
        body = {"ration_shop_code": "TEST-01"}
        preview = self.client.post(self.url, {**body, "dry_run": True}, format="json")
        self.assertEqual(preview.status_code, status.HTTP_200_OK)
        self.assertEqual(
            preview.data, {"fetched": 3, "created": 2, "skipped": 1, "dry_run": True}
        )
        self.fetch.assert_called_once_with(
            "TEST-01", district_id=None, taluk_id=None, village_id=None
        )
        self.assertFalse(Household.objects.exists())

        body["dry_run"] = False
        response = self.client.post(self.url, body, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            response.data, {"fetched": 3, "created": 2, "skipped": 1, "dry_run": False}
        )

        response = self.client.post(self.url, body, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            response.data, {"fetched": 3, "created": 0, "skipped": 3, "dry_run": False}
        )
        self.assertEqual(Household.objects.count(), 2)
        self.assertEqual(
            Household.objects.filter(
                organization=self.organization,
                created_by=self.manager,
                updated_by=self.manager,
            ).count(),
            2,
        )
        for village, count in ((self.organization, 2), (self.sibling, 0)):
            with self.subTest(village=village.name):
                households = self.client.get(
                    reverse(
                        "tn-household-list",
                        kwargs={"organization_id": village.external_id},
                    )
                )
                self.assertEqual(households.status_code, status.HTTP_200_OK)
                self.assertEqual(households.data["count"], count)

    def test_provider_errors_are_sanitized_and_create_no_households(self):
        private_error = "Internal response containing private input"
        self.fetch.side_effect = NHMImportError(private_error)
        response = self.client.post(
            self.url, {"ration_shop_code": "TEST-01", "dry_run": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertNotIn(private_error, str(response.data))
        self.assertFalse(Household.objects.exists())

    def test_provider_failure_codes_expose_only_safe_details(self):
        private_error = "Internal response containing private input"
        scenarios = (
            (ProviderFailure.CONFIGURATION, None, status.HTTP_503_SERVICE_UNAVAILABLE),
            (ProviderFailure.HTTP_STATUS, 403, status.HTTP_502_BAD_GATEWAY),
        )
        for failure, upstream_status, expected_status in scenarios:
            with self.subTest(failure=failure):
                self.fetch.side_effect = NHMImportError(
                    private_error, failure=failure, upstream_status=upstream_status
                )
                with self.assertLogs(
                    "care_tn.provider_errors", level="WARNING"
                ) as logs:
                    response = self.client.post(
                        self.url, {"ration_shop_code": "TEST-01"}, format="json"
                    )
                self.assertEqual(response.status_code, expected_status)
                self.assertEqual(response.data["code"], f"nhm_{failure.value}")
                self.assertNotIn(private_error, str(response.data))
                self.assertIn(f"reason={failure.value}", logs.output[0])
                self.assertNotIn(private_error, logs.output[0])
                if upstream_status is not None:
                    self.assertIn(str(upstream_status), response.data["detail"])

        self.assertFalse(Household.objects.exists())

    def test_provider_timeout_is_classified_by_the_client(self):
        self.fetch.side_effect = fetch_nhm_addresses
        private_error = "Timeout containing private request data"
        with (
            patch.dict(os.environ, {"NHM_USERNAME": "test", "NHM_PASSWORD": "test"}),
            patch(
                "care_tn.nhm_households.requests.post",
                side_effect=requests.Timeout(private_error),
            ) as post,
        ):
            response = self.client.post(
                self.url, {"ration_shop_code": "TEST-01"}, format="json"
            )

        post.assert_called_once()
        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(response.data["code"], "nhm_timeout")
        self.assertNotIn(private_error, str(response.data))

    def test_import_bypasses_request_wide_database_transaction(self):
        view = resolve(self.url).func
        with patch.dict(connection.settings_dict, {"ATOMIC_REQUESTS": True}):
            self.assertIs(BaseHandler().make_view_atomic(view), view)
