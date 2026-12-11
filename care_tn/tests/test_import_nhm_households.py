import json
import os
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

import jwt
import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from care.emr.models.organization import Organization
from care_tn.models import Household

NHM_URL = "https://makkalsevai.tn.gov.in/sfdb/dataservices/NHM/nhm-api/getList"
SHOP_CODE = "TEST01"
UNRELATED_SHOP_CODE = "TEST02"
USERNAME = "synthetic-username"
PASSWORD = "synthetic-password"
SIGNING_KEY = "synthetic-signing-key-for-tests-only"
OTHER_SIGNING_KEY = "different-synthetic-signing-key-for-tests-only"
ADDRESS = "1 Synthetic Road"


class ImportNHMHouseholdsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(
            name="Synthetic Village", org_type="govt"
        )
        cls.other_organization = Organization.objects.create(
            name="Other Synthetic Village", org_type="govt"
        )

    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "NHM_USERNAME": USERNAME,
                    "NHM_PASSWORD": PASSWORD,
                    "NHM_JWT_SECRET": "",
                },
            )
        )
        self.post = self.enterContext(patch("care_tn.nhm_households.requests.post"))

    def run_import(self, *args, organization=None, shop_code=SHOP_CODE):
        stdout = StringIO()
        call_command(
            "import_nhm_households",
            "--organization",
            str(organization or self.organization.external_id),
            "--ration-shop-code",
            shop_code,
            *args,
            stdout=stdout,
            stderr=StringIO(),
        )
        return stdout.getvalue()

    def set_response(
        self, payload, *, status=200, signing_key=SIGNING_KEY, algorithm="HS256"
    ):
        token = jwt.encode(payload, signing_key, algorithm=algorithm)
        response = requests.Response()
        response.status_code = status
        response.url = NHM_URL
        response._content = json.dumps({"data": token}).encode()  # noqa: SLF001
        self.post.return_value = response
        return token

    @staticmethod
    def success(*addresses):
        return {
            "status": True,
            "statusCode": 200,
            "totalRecordCount": len(addresses),
            "Result": [{"addressInEnglish": address} for address in addresses],
        }

    def test_imports_into_explicit_organization_with_documented_request(self):
        token = self.set_response({"data": self.success(ADDRESS, "2 Synthetic Avenue")})

        output = self.run_import("--district-id", "9", "--village-id", "8004")

        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args, (NHM_URL,))
        kwargs = self.post.call_args.kwargs
        self.assertEqual(kwargs["auth"], (USERNAME, PASSWORD))
        self.assertEqual(
            kwargs["params"],
            {
                "rationShopCode": SHOP_CODE,
                "districtId": 9,
                "villageId": 8004,
            },
        )
        self.assertFalse(kwargs["allow_redirects"])
        self.assertTrue(kwargs.get("verify", True))
        self.assertIsNotNone(kwargs["timeout"])
        self.assertCountEqual(
            Household.objects.filter(organization=self.organization).values_list(
                "address", flat=True
            ),
            [ADDRESS, "2 Synthetic Avenue"],
        )
        self.assertFalse(
            Household.objects.filter(organization=self.other_organization).exists()
        )
        for sensitive_value in (ADDRESS, token, USERNAME, PASSWORD):
            self.assertNotIn(sensitive_value, output)

    def test_shop_only_import_omits_location_parameters(self):
        self.set_response(self.success(ADDRESS))

        self.run_import()

        self.post.assert_called_once()
        self.assertEqual(
            self.post.call_args.kwargs["params"], {"rationShopCode": SHOP_CODE}
        )

    def test_repeat_import_deduplicates_normalized_addresses_by_organization(self):
        manual = Household.objects.create(
            organization=self.organization, address=ADDRESS
        )
        self.set_response(
            self.success(ADDRESS, "\N{FULLWIDTH DIGIT ONE} SYNTHETIC   ROAD")
        )
        self.run_import()
        original = Household.objects.get(
            organization=self.organization, nhm_address_key__isnull=False
        )

        self.set_response(self.success("1 synthetic road"))
        self.run_import(shop_code=UNRELATED_SHOP_CODE)
        self.run_import(organization=self.other_organization.external_id)

        original.refresh_from_db()
        manual.refresh_from_db()
        self.assertEqual(original.address, ADDRESS)
        self.assertIsNone(manual.nhm_address_key)
        self.assertEqual(
            Household.objects.filter(organization=self.organization).count(), 2
        )
        self.assertEqual(
            Household.objects.filter(organization=self.other_organization).count(), 1
        )

    def test_soft_deleted_import_is_not_recreated(self):
        self.set_response(self.success(ADDRESS))
        self.run_import()
        household = Household.objects.get()
        household.delete()

        self.run_import()

        self.assertFalse(Household.objects.exists())
        household.refresh_from_db()
        self.assertTrue(household.deleted)

    def test_dry_run_and_empty_success_leave_database_unchanged(self):
        self.set_response(self.success(ADDRESS))
        self.run_import("--dry-run")
        self.set_response(self.success())
        self.run_import()

        self.assertEqual(self.post.call_count, 2)
        self.assertFalse(Household.objects.exists())

    def test_import_accepts_a_response_wrapped_in_result(self):
        addresses = [f"{number} Synthetic Road" for number in range(1, 1088)]
        self.set_response({"Result": self.success(*addresses)})

        output = self.run_import("--dry-run")

        self.assertIn("Fetched 1,087 addresses. Would create 1,087 households.", output)
        self.assertFalse(Household.objects.exists())

        self.set_response({"Result": self.success(*addresses[:2])})

        self.run_import()

        self.assertCountEqual(
            Household.objects.filter(organization=self.organization).values_list(
                "address", flat=True
            ),
            addresses[:2],
        )

    def test_configured_signing_key_is_used_without_unsigned_fallback(self):
        with patch.dict(os.environ, {"NHM_JWT_SECRET": SIGNING_KEY}):
            self.set_response(self.success(ADDRESS), signing_key=OTHER_SIGNING_KEY)
            with self.assertRaises(CommandError):
                self.run_import()
            self.assertFalse(Household.objects.exists())

            self.set_response(self.success(ADDRESS) | {"exp": None})
            with self.assertRaises(CommandError):
                self.run_import()
            self.assertFalse(Household.objects.exists())

            self.set_response(self.success(ADDRESS))
            self.run_import()

        self.assertEqual(Household.objects.get().address, ADDRESS)

    def test_other_jwt_algorithms_are_rejected_without_a_signing_key(self):
        self.set_response(self.success(ADDRESS), algorithm="HS384")

        with self.assertRaises(CommandError):
            self.run_import()

        self.assertFalse(Household.objects.exists())

    def test_invalid_or_incomplete_provider_payload_cannot_write_partial_import(self):
        invalid_payloads = (
            {"Result": {"message": "Success", "status": True}},
            {"Result": self.success(ADDRESS) | {"status": False}},
            {"Result": self.success(ADDRESS) | {"totalRecordCount": 2}},
            self.success(ADDRESS) | {"status": False},
            self.success(ADDRESS) | {"statusCode": 500},
            self.success(ADDRESS) | {"totalRecordCount": 2},
            self.success(ADDRESS, ""),
            self.success(ADDRESS, None),
            self.success(ADDRESS, "\ud800"),
            self.success(ADDRESS) | {"Result": [{"anotherField": ADDRESS}]},
        )
        for index, payload in enumerate(invalid_payloads):
            with self.subTest(case=index):
                token = self.set_response(payload)
                with self.assertRaises(CommandError) as error:
                    self.run_import()
                self.assertNotIn(ADDRESS, str(error.exception))
                self.assertNotIn(token, str(error.exception))
                self.assertFalse(Household.objects.exists())

    def test_http_redirect_and_transport_error_do_not_write_or_expose_details(self):
        self.set_response(self.success(ADDRESS), status=307)
        with self.assertRaises(CommandError):
            self.run_import()

        upstream_details = f"synthetic transport error containing {PASSWORD} {ADDRESS}"
        self.post.side_effect = requests.Timeout(upstream_details)
        with self.assertRaises(CommandError) as error:
            self.run_import()
        self.assertNotIn(PASSWORD, str(error.exception))
        self.assertNotIn(ADDRESS, str(error.exception))
        self.assertFalse(Household.objects.exists())

    def test_missing_credentials_or_organization_never_sends_request(self):
        with (
            patch.dict(os.environ, {"NHM_PASSWORD": ""}),
            self.assertRaises(CommandError),
        ):
            self.run_import()
        with self.assertRaises(CommandError):
            self.run_import(organization=uuid4())

        self.post.assert_not_called()
        self.assertFalse(Household.objects.exists())
