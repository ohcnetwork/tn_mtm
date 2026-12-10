from decimal import Decimal

from care.emr.models.organization import Organization
from care.users.models import User
from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.test import APITestCase

from care_tn.models import Household


class HouseholdLocationAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username="household-location-admin", is_superuser=True
        )
        cls.organization = Organization.objects.create(
            name="Location Ward", org_type="govt"
        )
        cls.household = Household.objects.create(
            organization=cls.organization, address="1 Example Street"
        )

    def setUp(self):
        self.client.force_authenticate(self.admin)
        self.collection_url = (
            f"/api/care_tn/organizations/{self.organization.external_id}/households/"
        )
        self.detail_url = f"{self.collection_url}{self.household.external_id}/"

    def assert_coordinates(self, data, *, latitude, longitude):
        for field, value in (("latitude", latitude), ("longitude", longitude)):
            if value is None:
                self.assertIsNone(data[field])
            else:
                self.assertIsInstance(data[field], str)
                self.assertEqual(Decimal(data[field]), Decimal(value))

    def test_existing_household_without_location_has_null_coordinates(self):
        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_coordinates(response.data, latitude=None, longitude=None)

    def test_create_accepts_and_persists_high_precision_coordinates(self):
        latitude = "0.0123456789012345"
        longitude = "-0.0234567890123456"
        response = self.client.post(
            self.collection_url,
            {
                "address": "2 Example Street",
                "latitude": latitude,
                "longitude": longitude,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assert_coordinates(response.data, latitude=latitude, longitude=longitude)

        created = self.client.get(f"{self.collection_url}{response.data['id']}/")
        self.assertEqual(created.status_code, status.HTTP_200_OK, created.data)
        self.assert_coordinates(created.data, latitude=latitude, longitude=longitude)

    def test_patch_can_set_update_preserve_and_clear_coordinates(self):
        response = self.client.patch(
            self.detail_url, {"latitude": 90, "longitude": -180}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_coordinates(response.data, latitude="90", longitude="-180")

        response = self.client.patch(
            self.detail_url, {"latitude": "-90"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_coordinates(response.data, latitude="-90", longitude="-180")

        response = self.client.patch(
            self.detail_url, {"address": "Updated address"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_coordinates(response.data, latitude="-90", longitude="-180")

        response = self.client.patch(
            self.detail_url, {"latitude": None, "longitude": None}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_coordinates(response.data, latitude=None, longitude=None)

    def test_create_rejects_incomplete_or_invalid_coordinate_pairs(self):
        for coordinates in (
            {"latitude": "12.5"},
            {"latitude": None, "longitude": "79.5"},
            {"latitude": "90.1", "longitude": "79.5"},
            {"latitude": "-90.1", "longitude": "79.5"},
            {"latitude": "12.5", "longitude": "180.1"},
            {"latitude": "12.5", "longitude": "-180.1"},
            {"latitude": "NaN", "longitude": "79.5"},
            {"latitude": "12.5", "longitude": "Infinity"},
            {"latitude": "0.01234567890123456", "longitude": "79.5"},
        ):
            with self.subTest(coordinates=coordinates):
                response = self.client.post(
                    self.collection_url,
                    {"address": "2 Example Street", **coordinates},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Household.objects.count(), 1)

    def test_patch_rejects_clearing_only_one_coordinate_without_changing_household(
        self,
    ):
        self.household.latitude = Decimal("12.5")
        self.household.longitude = Decimal("79.5")
        self.household.save(update_fields=["latitude", "longitude"])
        response = self.client.patch(
            self.detail_url,
            {"latitude": None, "address": "Should not persist"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.household.refresh_from_db()
        self.assertEqual(self.household.address, "1 Example Street")
        self.assertEqual(self.household.latitude, Decimal("12.5"))
        self.assertEqual(self.household.longitude, Decimal("79.5"))

    def test_database_rejects_incomplete_coordinates_or_out_of_range_pairs(self):
        for latitude, longitude in (
            ("12.5", None),
            (None, "79.5"),
            ("90.1", "79.5"),
            ("12.5", "180.1"),
        ):
            with (
                self.subTest(latitude=latitude, longitude=longitude),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
            ):
                Household.objects.filter(pk=self.household.pk).update(
                    latitude=latitude, longitude=longitude
                )
