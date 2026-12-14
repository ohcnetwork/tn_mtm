import os
from copy import deepcopy
from datetime import date
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from care.emr.models.organization import Organization, OrganizationUser
from care.emr.models.patient import Patient, PatientIdentifier
from care.facility.models.facility import REVERSE_REVERSE_FACILITY_TYPES, Facility
from care.security.models import PermissionModel, RoleModel, RolePermission
from care.security.permissions.base import PermissionController
from care.security.permissions.patient import PatientPermissions
from care.security.roles.role import RoleContext
from care.users.models import User
from care.utils.lock import ObjectLocked
from care_tn.identifiers import ensure_smart_card_config
from care_tn.models import (
    Household,
    HouseholdTag,
    PatientPrimaryFacility,
    FacilityRationShop,
    PDSHouseholdMember,
    RationShop,
)
from care_tn.pds_households import PDSHousehold, PDSMember
from care_tn.pds_import import create_pds_preview, preview_key, save_pds_preview

IMPORT_PERMISSIONS = (
    "can_import_tn_households",
    PatientPermissions.can_create_patient.name,
    PatientPermissions.can_list_patients.name,
)
CARD = "000111222333"
TAMIL_HEAD = "எடுத்துக்காட்டு"
TAMIL_MEMBER = "மாதிரி"


def household_payload(ref="first", card=CARD, **overrides):
    return {
        "ref": ref,
        "card_number": card,
        "organization": "lgd:body:1001",
        "facility": "tn-test-hsc-a",
        "address": "12 Example Street, Sample Village",
        "village_name": "Sample Village",
        "taluk_name": "Sample Taluk",
        "district_name": "Sample District",
        "ration_shop_code": "16XX001PN",
        "tags": ["PDS import"],
        "members": [
            {
                "name": "Example Head",
                "gender": "female",
                "date_of_birth": "1980-01-15",
                "phone_number": "9876543210",
                "relationship": "Family Head",
                "name_tamil": TAMIL_HEAD,
            },
            {
                "name": "Example Member",
                "gender": "male",
                "date_of_birth": "2005-07-01",
                "phone_number": "",
                "relationship": "Son",
                "name_tamil": TAMIL_MEMBER,
            },
        ],
        **overrides,
    }


class HouseholdImportAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username="tn-import-admin", is_superuser=True
        )
        cls.staff = User.objects.create_user(username="tn-import-staff")
        cls.outsider = User.objects.create_user(username="tn-import-outsider")
        cls.district = Organization.objects.create(
            name="Sample District",
            org_type="govt",
            metadata={"care_tn_geography": {"key": "lgd:district:1"}},
        )
        cls.village = Organization.objects.create(
            name="Sample Grama Panchayat",
            org_type="govt",
            parent=cls.district,
            metadata={"care_tn_geography": {"key": "lgd:body:1001"}},
        )
        cls.neighbour = Organization.objects.create(
            name="Neighbour Grama Panchayat",
            org_type="govt",
            parent=cls.district,
            metadata={"care_tn_geography": {"key": "lgd:body:1002"}},
        )
        cls.unrelated = Organization.objects.create(
            name="Unrelated District",
            org_type="govt",
            metadata={"care_tn_geography": {"key": "lgd:district:2"}},
        )
        cls.facility = cls.make_facility("HSC A", "tn-test-hsc-a")
        cls.other_facility = cls.make_facility("HSC B", "tn-test-hsc-b")
        for facility, code in (
            (cls.facility, "16XX001PN"),
            (cls.other_facility, "16XX002PN"),
        ):
            FacilityRationShop.objects.create(
                facility=facility, ration_shop=RationShop.objects.create(code=code)
            )
        cls.grant(cls.staff, cls.district, *IMPORT_PERMISSIONS)
        cls.grant(cls.outsider, cls.district, "can_manage_tn_households")
        cls.smart_card, _ = ensure_smart_card_config()

    @classmethod
    def make_facility(cls, name, slug):
        return Facility.objects.create(
            name=name,
            facility_type=REVERSE_REVERSE_FACILITY_TYPES["Other"],
            address="Sample Village",
            created_by=cls.admin,
            extensions={"core": {"slug": slug, "facility_kind": "HSC"}},
        )

    @staticmethod
    def grant(user, organization, *slugs):
        metadata = PermissionController.get_permissions()
        role = RoleModel.objects.create(
            name=f"Import role {uuid4()}", contexts=[RoleContext.GOVT_ORG.value]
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
        OrganizationUser.objects.create(organization=organization, user=user, role=role)

    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                {"PDS_IDENTITY_KEY": "synthetic-identity-key-for-tests-123456789"},
            )
        )
        self.client.force_authenticate(self.admin)

    def post(self, households, **options):
        return self.client.post(
            reverse("tn-household-import"),
            {"households": households, **options},
            format="json",
        )

    def apply(self, households, **options):
        response = self.post(households, dry_run=False, **options)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["results"]

    def test_dry_run_is_the_default_and_writes_nothing(self):
        response = self.post([household_payload()])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["dry_run"])
        self.assertEqual(response.data["summary"], {"created": 1})
        self.assertEqual(response.data["results"][0]["patients_created"], 2)
        self.assertFalse(Household.objects.exists())
        self.assertFalse(Patient.objects.exists())
        self.assertFalse(PatientPrimaryFacility.objects.exists())

    def test_import_creates_household_members_and_links(self):
        [result] = self.apply([household_payload()])
        self.assertEqual(result["status"], "created", result)
        self.assertEqual(result["ref"], "first")
        self.assertEqual(result["patients_created"], 2)
        self.assertEqual(result["primary_facilities_set"], 2)
        self.assertEqual(result["identifiers_set"], 2)
        self.assertEqual(
            set(
                PatientIdentifier.objects.filter(config=self.smart_card).values_list(
                    "value", flat=True
                )
            ),
            {CARD},
        )

        household = Household.objects.get(external_id=result["household"])
        self.assertEqual(household.organization, self.village)
        self.assertEqual(household.facility, self.facility)
        self.assertEqual(household.village_name, "Sample Village")
        self.assertEqual(household.taluk_name, "Sample Taluk")
        self.assertEqual(household.district_name, "Sample District")
        self.assertEqual(household.ration_shop_code, "16XX001PN")
        self.assertEqual(household.tag_names, ["PDS import"])
        self.assertIsNotNone(household.pds_family_key)
        self.assertNotIn(CARD, str(Household.objects.values().get(pk=household.pk)))

        members = {
            member.patient.name: member
            for member in PDSHouseholdMember.objects.filter(
                household=household
            ).select_related("patient")
        }
        head = members["Example Head"].patient
        child = members["Example Member"].patient
        self.assertEqual(household.family_head, head)
        self.assertEqual(members["Example Head"].relationship, "Family Head")
        self.assertEqual(members["Example Head"].name_tamil, TAMIL_HEAD)
        self.assertEqual(members["Example Member"].name_tamil, TAMIL_MEMBER)
        self.assertEqual(child.phone_number, "+919876543210")
        self.assertEqual(child.date_of_birth, date(2005, 7, 1))
        self.assertEqual(
            {head.geo_organization, child.geo_organization}, {self.village}
        )
        self.assertEqual(
            set(PatientPrimaryFacility.objects.values_list("patient", "facility")),
            {(head.pk, self.facility.pk), (child.pk, self.facility.pk)},
        )

        response = self.client.get(
            reverse(
                "tn-household-detail",
                kwargs={
                    "organization_id": self.village.external_id,
                    "household_id": household.external_id,
                },
            )
        )
        self.assertEqual(response.data["family_head"], "Example Head")
        self.assertEqual(response.data["smart_card_number"], CARD)
        households = reverse(
            "tn-household-list", kwargs={"organization_id": self.village.external_id}
        )
        for card, expected in ((CARD, 1), ("000111222999", 0)):
            found = self.client.get(households, {"smart_card_number": card})
            self.assertEqual(found.data["count"], expected, found.data)
        self.assertEqual(response.data["ration_shop_code"], "16XX001PN")
        response = self.client.get(
            reverse(
                "tn-household-patients",
                kwargs={
                    "organization_id": self.village.external_id,
                    "household_id": household.external_id,
                },
            )
        )
        listed = {row["name"]: row for row in response.data["results"]}
        self.assertEqual(listed["Example Head"]["name_tamil"], TAMIL_HEAD)
        self.assertNotIn("is_head", listed["Example Head"])
        self.assertEqual(listed["Example Member"]["relationship"], "Son")

    def test_rerun_is_unchanged_and_updates_are_merged(self):
        self.apply([household_payload()])
        [result] = self.apply([household_payload()])
        self.assertEqual(result["status"], "unchanged", result)
        self.assertEqual(Patient.objects.count(), 2)

        household = Household.objects.get()
        household.tags.add(
            HouseholdTag.objects.create(
                organization=self.village,
                name="Address verified",
                normalized_name="address verified",
            )
        )
        payload = household_payload(
            address="Corrected by PDS",
            ration_shop_code="16XX002PN",
            facility="tn-test-hsc-b",
            tags=["PDS import", "Second import"],
        )
        payload["members"][1]["relationship"] = "Grand Son"
        payload["members"].append(
            {
                "name": "Example Newborn",
                "gender": "female",
                "date_of_birth": "2024-03-03",
                "relationship": "Grand Daughter",
            }
        )
        [result] = self.apply([payload])
        self.assertEqual(result["status"], "updated", result)
        self.assertEqual(result["patients_created"], 1)
        self.assertEqual(result["members_updated"], 1)
        household.refresh_from_db()
        # Field visit tags are kept and the staff-maintained address is not replaced.
        self.assertEqual(
            sorted(household.tag_names),
            ["Address verified", "PDS import", "Second import"],
        )
        self.assertEqual(household.address, "12 Example Street, Sample Village")
        self.assertEqual(household.ration_shop_code, "16XX002PN")
        self.assertEqual(household.facility, self.other_facility)
        self.assertEqual(
            set(PatientPrimaryFacility.objects.values_list("facility", flat=True)),
            {self.other_facility.pk},
        )
        self.assertEqual(PatientPrimaryFacility.objects.count(), 3)

        [result] = self.apply([payload], update_address=True)
        household.refresh_from_db()
        self.assertEqual(household.address, "Corrected by PDS")

    def test_family_head_follows_the_relationship(self):
        payload = household_payload()
        payload["members"][0]["relationship"] = "Wife"
        self.apply([payload])
        household = Household.objects.get()
        self.assertIsNone(household.family_head)
        payload["members"][1]["relationship"] = "Family Head"
        [result] = self.apply([payload])
        self.assertEqual(result["status"], "updated", result)
        household.refresh_from_db()
        self.assertEqual(household.family_head.name, "Example Member")

    def test_invalid_items_do_not_block_valid_ones(self):
        no_phone = household_payload("no-phone", card="000111222334")
        no_phone["members"][0]["phone_number"] = "12345"
        twins = household_payload("twins", card="000111222335")
        twins["members"][1] = {**twins["members"][0], "relationship": "Daughter"}
        results = self.apply(
            [
                household_payload(),
                household_payload("bad-card", card="12AB"),
                household_payload(
                    "bad-org", card="000111222336", organization="lgd:body:404"
                ),
                household_payload(
                    "bad-facility", card="000111222337", facility="tn-none"
                ),
                no_phone,
                twins,
                {"ref": "empty"},
            ]
        )
        statuses = {item["ref"]: item["status"] for item in results}
        self.assertEqual(
            statuses,
            {
                "first": "created",
                "bad-card": "invalid",
                "bad-org": "invalid",
                "bad-facility": "invalid",
                "no-phone": "invalid",
                "twins": "invalid",
                "empty": "invalid",
            },
        )
        self.assertEqual(Household.objects.count(), 1)
        self.assertEqual(Patient.objects.count(), 2)

    def test_household_in_another_organization_is_a_conflict_unless_moved(self):
        self.apply([household_payload()])
        moved = household_payload(organization=str(self.neighbour.external_id))
        [result] = self.apply([moved])
        self.assertEqual(result["status"], "conflict", result)

        [result] = self.apply([moved], move=True)
        self.assertEqual(result["status"], "updated", result)
        household = Household.objects.get()
        self.assertEqual(household.organization, self.neighbour)
        self.assertEqual(
            set(household.patients.values_list("geo_organization", flat=True)),
            {self.neighbour.pk},
        )
        self.assertEqual(
            set(household.tags.values_list("organization", flat=True)),
            {self.neighbour.pk},
        )
        self.assertEqual(Patient.objects.count(), 2)

    def test_access_is_checked_per_organization(self):
        self.client.force_authenticate(self.outsider)
        response = self.post([household_payload()], dry_run=False)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(self.staff)
        results = self.apply(
            [
                household_payload(),
                household_payload(
                    "elsewhere", card="000111222339", organization="lgd:district:2"
                ),
            ]
        )
        self.assertEqual([item["status"] for item in results], ["created", "forbidden"])

    def test_ration_card_lookup_reuses_the_imported_household(self):
        self.apply([household_payload()])
        family = PDSHousehold(
            card_number=CARD,
            address="12 Example Street, Sample Village",
            district="Sample District",
            taluk="Sample Taluk",
            village="Sample Village",
            pincode=None,
            members=(
                PDSMember(
                    name="Example Head",
                    gender="female",
                    date_of_birth=date(1980, 1, 15),
                    phone_number="+919876543210",
                    relationship="Family Head",
                    source_reference=None,
                ),
                PDSMember(
                    name="Example Member",
                    gender="male",
                    date_of_birth=date(2005, 7, 1),
                    phone_number=None,
                    relationship="Son",
                    source_reference=None,
                ),
            ),
        )
        with patch(
            "care_tn.pds_import.fetch_pds_household_by_ration_card",
            return_value=family,
        ):
            preview = create_pds_preview(
                self.village, self.admin, ration_card_number=CARD
            )
        stored = cache.get(preview_key(preview["token"]))
        save_pds_preview(self.village, self.admin, deepcopy(stored), {})
        self.assertEqual(Household.objects.count(), 1)
        self.assertEqual(Patient.objects.count(), 2)
        self.assertEqual(PDSHouseholdMember.objects.count(), 2)

    def test_lookup_import_saves_like_the_bulk_import(self):
        # A family imported only through a lookup gets the same links.
        family = PDSHousehold(
            card_number="000111222999",
            address="9 Lookup Street",
            district="Sample District",
            taluk="Sample Taluk",
            village="Sample Village",
            pincode=None,
            ration_shop_code="16XX001PN",
            members=(
                PDSMember(
                    name="Lookup Head",
                    gender="female",
                    date_of_birth=date(1975, 2, 2),
                    phone_number="+919876543211",
                    relationship="Family Head",
                    # An Aadhaar lookup's masked reference no longer changes keys.
                    source_reference="4321",
                    name_tamil=TAMIL_HEAD,
                ),
            ),
        )
        with patch("care_tn.pds_import.fetch_pds_household", return_value=family):
            preview = create_pds_preview(
                self.village, self.admin, aadhaar="222222222222"
            )
        stored = cache.get(preview_key(preview["token"]))
        household = save_pds_preview(self.village, self.admin, deepcopy(stored), {})
        head = household.patients.get()
        self.assertEqual(household.family_head, head)
        self.assertEqual(household.facility, self.facility)
        self.assertEqual(household.ration_shop_code, "16XX001PN")
        self.assertEqual(
            PatientPrimaryFacility.objects.get(patient=head).facility, self.facility
        )
        self.assertEqual(
            PatientIdentifier.objects.get(patient=head, config=self.smart_card).value,
            "000111222999",
        )
        # The bulk import recognises the same family and member.
        payload = household_payload(
            card="000111222999",
            address="9 Lookup Street",
            tags=[],
            members=[
                {
                    "name": "Lookup Head",
                    "gender": "female",
                    "date_of_birth": "1975-02-02",
                    "phone_number": "9876543211",
                    "relationship": "Family Head",
                    "name_tamil": TAMIL_HEAD,
                }
            ],
        )
        [result] = self.apply([payload])
        self.assertEqual(result["status"], "unchanged", result)
        self.assertEqual(
            PDSHouseholdMember.objects.filter(household=household).count(), 1
        )

    def test_missing_identity_key_is_unavailable(self):
        with patch.dict(os.environ, {"PDS_IDENTITY_KEY": ""}):
            response = self.post([household_payload()], dry_run=False)
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertFalse(Household.objects.exists())

    def test_busy_patient_lock_asks_for_a_retry(self):
        with (
            patch("care_tn.pds_import.LOCK_WAIT_SECONDS", 0),
            patch(
                "care_tn.pds_import.PatientCreateLock.acquire",
                side_effect=ObjectLocked,
            ),
        ):
            [result] = self.apply([household_payload()])
        self.assertEqual(result["status"], "busy")
        self.assertFalse(Household.objects.exists())

    def test_facility_link_requires_a_mapped_shop(self):
        results = self.apply(
            [
                household_payload("other-hsc-shop", ration_shop_code="16xx002pn"),
                household_payload("no-shop", card="000111222340", ration_shop_code=""),
                household_payload(
                    "no-facility",
                    card="000111222341",
                    facility=None,
                    ration_shop_code="16XX009PN",
                ),
            ]
        )
        self.assertEqual(
            {item["ref"]: item["status"] for item in results},
            {
                "other-hsc-shop": "invalid",
                "no-shop": "invalid",
                "no-facility": "created",
            },
        )
        response = self.client.get(
            reverse("tn-ration-shop-list"), {"facility": "tn-test-hsc-b"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [
                (row["ration_shop_code"], row["households"])
                for row in response.data["results"]
            ],
            [("16XX002PN", 0)],
        )

    def test_batch_limits(self):
        response = self.post([household_payload()] * 201)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.post([])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_references(self):
        response = self.client.post(
            reverse("tn-import-references"),
            {
                "organizations": ["lgd:body:1001", "lgd:body:404"],
                "facilities": [
                    "tn-test-hsc-a",
                    str(self.other_facility.external_id),
                    "x",
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            response.data["organizations"]["lgd:body:1001"]["id"],
            self.village.external_id,
        )
        self.assertIsNone(response.data["organizations"]["lgd:body:404"])
        self.assertEqual(
            response.data["facilities"]["tn-test-hsc-a"]["id"],
            self.facility.external_id,
        )
        self.assertEqual(
            response.data["facilities"][str(self.other_facility.external_id)]["name"],
            "HSC B",
        )
        self.assertIsNone(response.data["facilities"]["x"])
        self.assertTrue(response.data["pds_identity_key_configured"])
        self.assertTrue(response.data["smart_card_identifier_configured"])

        self.client.force_authenticate(self.outsider)
        response = self.client.post(reverse("tn-import-references"), {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
