import json
import os
from datetime import date
from unittest import TestCase
from unittest.mock import patch

import jwt
import requests
import sentry_sdk
from sentry_sdk.tracing import Span

from care_tn.pds_households import (
    PDSHouseholdNotFound,
    PDSLookupError,
    PDSLookupUnavailable,
    fetch_pds_household,
    fetch_pds_household_by_ration_card,
)
from care_tn.provider_errors import ProviderFailure

AADHAAR = "234500000000"
USERNAME = "synthetic-username"
PASSWORD = "synthetic-password"
SIGNING_KEY = "synthetic-test-signing-key-for-pds"
OTHER_SIGNING_KEY = "another-synthetic-test-signing-key-for-pds"
ADDRESS = "1 Synthetic Road"
CARD_NUMBER = "000000000001"
CARD_LOOKUP = "000000000002"


class PDSHouseholdTests(TestCase):
    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "PDS_USERNAME": USERNAME,
                    "PDS_PASSWORD": PASSWORD,
                    "PDS_JWT_SECRET": "",
                    "PDS_RATION_CARD_DEPARTMENT": "",
                    "PDS_RATION_CARD_USERNAME": "",
                    "PDS_RATION_CARD_PASSWORD": "",
                    "PDS_RATION_CARD_JWT_SECRET": "",
                },
            )
        )
        os.environ.pop("PDS_DEPARTMENT", None)
        self.get = self.enterContext(patch("care_tn.pds_households.requests.get"))

    @staticmethod
    def row(**overrides):
        return {
            "RationCardNo": CARD_NUMBER,
            "name_in_english": "Synthetic Member",
            "sex": "F",
            "addressInEnglish": ADDRESS,
            "district_name": "Synthetic District",
            "taluk_name": "Synthetic Taluk",
            "village_name": "Synthetic Village",
            "pincode": "600001",
            "mobileNumber": "9000000001",
            "dob": "2010-02-03",
            "FamilyRelationship": "Daughter",
            "AadharNumber": "XXXX-XXXX-0001",
        } | overrides

    @staticmethod
    def result(*rows):
        return {"Result": {"Status": True, "statusCode": 200, "Data": list(rows)}}

    @staticmethod
    def ration_card_row(**overrides):
        return {
            "pdsNewNumber": CARD_NUMBER,
            "nameEng": "Synthetic Member",
            "nameTam": "சோதனை",
            "sex": "F",
            "addressL1": ADDRESS,
            "addressL2": "Synthetic Nagar",
            "addressL3": "",
            "districtName": "Synthetic District",
            "talukName": "Synthetic Taluk",
            "villageName": "Synthetic Village",
            "pincode": "600001",
            "mobileNumber": "9000000001",
            "dob": "2010-02-03",
            "relation": "Daughter",
            "aadharNumber": "XXXX-XXXX-0001",
        } | overrides

    def set_response(
        self, payload, *, status_code=200, key=SIGNING_KEY, algorithm="HS256"
    ):
        token = jwt.encode(payload, key, algorithm=algorithm)
        response = requests.Response()
        response.status_code = status_code
        response._content = json.dumps({"data": token}).encode()  # noqa: SLF001
        self.get.return_value = response
        return token

    def test_uses_the_documented_request_and_normalizes_the_entire_family(self):
        self.set_response(
            self.result(
                self.row(),
                self.row(
                    name_in_english="Synthetic Head",
                    sex="M",
                    FamilyRelationship="Family Head",
                    AadharNumber="XXXX-XXXX-0002",
                    dob="1980-01-02",
                ),
            ),
        )

        household = fetch_pds_household(AADHAAR)

        self.get.assert_called_once_with(
            f"https://makkalsevai.tn.gov.in/sfdb/dataservices/rcs/getPdsDataForRCS/{AADHAAR}",
            auth=(USERNAME, PASSWORD),
            headers={"Accept": "application/json", "Cache-Control": "no-store"},
            timeout=(5, 30),
            allow_redirects=False,
        )
        self.assertEqual(household.address, ADDRESS)
        self.assertEqual(household.card_number, CARD_NUMBER)
        self.assertEqual(household.district, "Synthetic District")
        self.assertEqual(household.taluk, "Synthetic Taluk")
        self.assertEqual(household.village, "Synthetic Village")
        self.assertEqual(household.pincode, "600001")
        member, head = household.members
        self.assertEqual(member.name, "Synthetic Member")
        self.assertEqual(member.gender, "female")
        self.assertEqual(member.date_of_birth, date(2010, 2, 3))
        self.assertEqual(member.phone_number, "+919000000001")
        self.assertEqual(member.relationship, "Daughter")
        self.assertEqual(member.source_reference, "0001")
        self.assertEqual(head.gender, "male")
        self.assertEqual(head.source_reference, "0002")
        self.assertNotIn(ADDRESS, repr(household))
        self.assertNotIn(member.name, repr(member))

    def test_retains_members_with_incomplete_demographics(self):
        self.set_response(
            self.result(
                self.row(
                    name_in_english="",
                    name_in_tamil="சோதனை",
                    addressInEnglish=None,
                    addressInTamil="சோதனை தெரு",
                    sex=None,
                    dob="2000-02-30",
                    mobileNumber="0000000000",
                    FamilyRelationship="-" * 101,
                    AadharNumber=AADHAAR,
                ),
            ),
        )

        household = fetch_pds_household(AADHAAR)
        (member,) = household.members

        self.assertEqual(household.address, "சோதனை தெரு")
        self.assertEqual(member.name, "சோதனை")
        self.assertIsNone(member.gender)
        self.assertIsNone(member.date_of_birth)
        self.assertIsNone(member.phone_number)
        self.assertIsNone(member.relationship)
        self.assertIsNone(member.source_reference)

    def test_accepts_integer_ration_card_and_null_pincodes_for_the_entire_family(self):
        ration_card_number = 123456789
        self.set_response(
            self.result(
                *(
                    self.row(
                        RationCardNo=ration_card_number,
                        pincode=None,
                        name_in_english=f"Synthetic Member {number}",
                        AadharNumber=f"XXXX-XXXX-{number:04d}",
                    )
                    for number in range(1, 4)
                )
            )
        )

        household = fetch_pds_household(AADHAAR)

        self.assertEqual(household.card_number, str(ration_card_number))
        self.assertEqual(household.address, ADDRESS)
        self.assertIsNone(household.pincode)
        self.assertEqual(len(household.members), 3)

    def test_compares_numeric_and_string_ration_cards_and_pincodes(self):
        self.set_response(
            self.result(
                self.row(RationCardNo=123456789, pincode=""),
                self.row(RationCardNo="123456789", pincode=600001),
                self.row(RationCardNo=123456789, pincode="600001"),
            )
        )

        household = fetch_pds_household(AADHAAR)

        self.assertEqual(household.card_number, "123456789")
        self.assertEqual(household.pincode, "600001")

    def test_configured_signing_key_and_department(self):
        with patch.dict(
            os.environ, {"PDS_DEPARTMENT": "nhm", "PDS_JWT_SECRET": SIGNING_KEY}
        ):
            self.set_response(self.result(self.row()), key=OTHER_SIGNING_KEY)
            with self.assertRaises(PDSLookupError) as raised:
                fetch_pds_household(AADHAAR)
            self.assertEqual(raised.exception.failure, ProviderFailure.SIGNATURE)
            self.set_response(self.result(self.row()))

            self.assertEqual(fetch_pds_household(AADHAAR).address, ADDRESS)

        self.assertIn("/nhm/getPdsDataForRCS/", self.get.call_args.args[0])

    def test_blank_department_uses_the_default(self):
        self.set_response(self.result(self.row()))
        with patch.dict(os.environ, {"PDS_DEPARTMENT": ""}):
            self.assertEqual(fetch_pds_household(AADHAAR).address, ADDRESS)

        self.assertIn("/rcs/getPdsDataForRCS/", self.get.call_args.args[0])

    def test_requires_hs256_even_without_a_signing_key(self):
        self.set_response(self.result(self.row()), algorithm="HS384")
        with self.assertRaises(PDSLookupError):
            fetch_pds_household(AADHAAR)

    def test_reports_no_match_for_empty_data_or_http_not_found(self):
        for status_code in (200, 404):
            with self.subTest(status_code=status_code):
                self.set_response(self.result(), status_code=status_code)
                with self.assertRaises(PDSHouseholdNotFound):
                    fetch_pds_household(AADHAAR)

    def test_rejects_incomplete_or_mixed_household_results(self):
        payloads = (
            {"Result": {"Status": False, "statusCode": 200, "Data": []}},
            {"Result": {"Status": True, "statusCode": 200, "Data": None}},
            self.result(self.row(), None),
            self.result(self.row(name_in_english="")),
            self.result(self.row(addressInEnglish="")),
            self.result(self.row(addressInEnglish="-" * 4001)),
            self.result(*[self.row()] * 101),
            self.result(self.row(RationCardNo="")),
            self.result(self.row(RationCardNo=True)),
            self.result(self.row(RationCardNo=0)),
            self.result(self.row(village_name="")),
            self.result(self.row(pincode="bad")),
            self.result(self.row(pincode=12345)),
            self.result(self.row(pincode=600001), self.row(pincode="600002")),
            self.result(self.row(), self.row(RationCardNo="000000000002")),
            self.result(self.row(), self.row(district_name="Other District")),
        )
        for index, payload in enumerate(payloads):
            with self.subTest(case=index):
                token = self.set_response(payload)
                with self.assertRaises(PDSLookupError) as raised:
                    fetch_pds_household(AADHAAR)
                self.assertNotIn(token, str(raised.exception))
                self.assertNotIn(ADDRESS, str(raised.exception))

    def test_transport_errors_do_not_include_the_request_details(self):
        self.set_response(self.result(self.row()), status_code=307)
        with self.assertRaises(PDSLookupError):
            fetch_pds_household(AADHAAR)

        self.get.side_effect = requests.Timeout(
            f"timeout with {AADHAAR} and {PASSWORD}"
        )
        with self.assertRaises(PDSLookupError) as raised:
            fetch_pds_household(AADHAAR)
        self.assertEqual(raised.exception.failure, ProviderFailure.TIMEOUT)
        self.assertNotIn(AADHAAR, str(raised.exception))
        self.assertNotIn(PASSWORD, str(raised.exception))

    def test_provider_request_isolated_from_sentry_request_span_and_breadcrumb_scope(
        self,
    ):
        self.set_response(self.result(self.row()))

        def check_request_scope(*args, **kwargs):
            self.assertIsNot(
                sentry_sdk.get_isolation_scope(), surrounding_isolation_scope
            )
            self.assertIsNone(sentry_sdk.get_isolation_scope().span)
            self.assertIsNone(sentry_sdk.get_current_scope().span)
            return self.get.return_value

        with sentry_sdk.isolation_scope() as surrounding_isolation_scope:
            span = Span(op="test")
            surrounding_isolation_scope.span = span
            sentry_sdk.get_current_scope().span = span
            self.get.side_effect = check_request_scope
            fetch_pds_household(AADHAAR)
            self.assertIs(sentry_sdk.get_current_scope().span, span)
            self.assertIs(sentry_sdk.get_isolation_scope(), surrounding_isolation_scope)

    def test_invalid_input_and_missing_or_unsafe_configuration_skip_request(self):
        with self.assertRaises(PDSLookupError):
            fetch_pds_household("123/not-a-number")
        with (
            patch.dict(os.environ, {"PDS_PASSWORD": ""}),
            self.assertRaises(PDSLookupUnavailable),
        ):
            fetch_pds_household(AADHAAR)
        with (
            patch.dict(os.environ, {"PDS_DEPARTMENT": "../rcs"}),
            self.assertRaises(PDSLookupUnavailable),
        ):
            fetch_pds_household(AADHAAR)
        self.get.assert_not_called()

    def test_ration_card_lookup_uses_the_nhm_route_and_normalizes_all_rows(self):
        self.set_response(
            self.result(
                self.ration_card_row(),
                self.ration_card_row(
                    nameEng=None,
                    sex="M",
                    relation="Family Head",
                    aadharNumber=AADHAAR,
                    pincode=None,
                ),
            ),
        )

        household = fetch_pds_household_by_ration_card(CARD_LOOKUP)

        self.get.assert_called_once_with(
            f"https://makkalsevai.tn.gov.in:8443/sfdb/dataservices/nhm/pdsdata/{CARD_LOOKUP}",
            auth=(USERNAME, PASSWORD),
            headers={"Accept": "application/json", "Cache-Control": "no-store"},
            timeout=(5, 30),
            allow_redirects=False,
        )
        self.assertEqual(household.card_number, CARD_NUMBER)
        self.assertEqual(household.address, f"{ADDRESS}, Synthetic Nagar")
        self.assertEqual(household.district, "Synthetic District")
        self.assertEqual(household.taluk, "Synthetic Taluk")
        self.assertEqual(household.village, "Synthetic Village")
        self.assertEqual(household.pincode, "600001")
        member, head = household.members
        self.assertEqual(member.name, "Synthetic Member")
        self.assertEqual(member.gender, "female")
        self.assertEqual(member.date_of_birth, date(2010, 2, 3))
        self.assertEqual(member.phone_number, "+919000000001")
        self.assertEqual(member.relationship, "Daughter")
        self.assertEqual(member.source_reference, "0001")
        self.assertEqual(head.name, "சோதனை")
        self.assertEqual(head.relationship, "Family Head")
        self.assertIsNone(head.source_reference)

    def test_ration_card_lookup_uses_its_credential_and_signing_overrides(self):
        with patch.dict(
            os.environ,
            {
                "PDS_RATION_CARD_DEPARTMENT": "custom",
                "PDS_RATION_CARD_USERNAME": "ration-user",
                "PDS_RATION_CARD_PASSWORD": "ration-password",
                "PDS_RATION_CARD_JWT_SECRET": OTHER_SIGNING_KEY,
                "PDS_JWT_SECRET": SIGNING_KEY,
            },
        ):
            self.set_response(self.result(self.ration_card_row()))
            with self.assertRaises(PDSLookupError) as raised:
                fetch_pds_household_by_ration_card(CARD_LOOKUP)
            self.assertEqual(raised.exception.failure, ProviderFailure.SIGNATURE)

            self.set_response(
                self.result(self.ration_card_row()), key=OTHER_SIGNING_KEY
            )
            fetch_pds_household_by_ration_card(CARD_LOOKUP)

        self.assertIn("/custom/pdsdata/", self.get.call_args.args[0])
        self.assertEqual(
            self.get.call_args.kwargs["auth"], ("ration-user", "ration-password")
        )

    def test_ration_card_lookup_rejects_invalid_numbers_and_configuration(self):
        for value in (
            int(CARD_LOOKUP),
            "123/../abc",
            "12345678901",
            "\uff10" * 12,
        ):
            with self.subTest(value=value), self.assertRaises(PDSLookupError):
                fetch_pds_household_by_ration_card(value)
        for environment in (
            {"PDS_RATION_CARD_USERNAME": "ration-user"},
            {"PDS_RATION_CARD_PASSWORD": "ration-password"},
            {"PDS_RATION_CARD_DEPARTMENT": "../nhm"},
        ):
            with (
                patch.dict(os.environ, environment),
                self.assertRaises(PDSLookupUnavailable),
            ):
                fetch_pds_household_by_ration_card(CARD_LOOKUP)
        self.get.assert_not_called()

    def test_ration_card_lookup_rejects_rows_from_different_families(self):
        self.set_response(
            self.result(
                self.ration_card_row(),
                self.ration_card_row(pdsNewNumber="000000000003"),
            ),
        )

        with self.assertRaises(PDSLookupError) as raised:
            fetch_pds_household_by_ration_card(CARD_LOOKUP)

        self.assertEqual(raised.exception.failure, ProviderFailure.RESPONSE)
