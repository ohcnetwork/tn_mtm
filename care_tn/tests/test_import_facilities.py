import csv
import json
import os
from importlib.resources import files
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from care.emr.models.organization import FacilityOrganizationUser, Organization
from care.facility.models.facility import Facility
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from care_tn.tests.test_import_lsg import load_lsg


@patch.dict(os.environ, {"CORE_EXTENSIONS_FACILITY_WRITE": "{}"})
class FacilityImportTests(TestCase):
    def setUp(self):
        self.creator = get_user_model().objects.create(
            username="tn_hsc_admin", is_active=True, is_superuser=True
        )
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        with (
            files("care_tn")
            .joinpath("data", "annagramam_facilities.csv")
            .open() as file
        ):
            self.rows = list(csv.DictReader(file))

    def run_import(self, rows=None, **kwargs):
        if rows is not None:
            path = self.base / "edit.csv"
            with path.open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=self.rows[0])
                writer.writeheader()
                writer.writerows(rows)
            kwargs["csv"] = path
        call_command(
            "import_tn_facilities",
            created_by=self.creator.username,
            stdout=StringIO(),
            **kwargs,
        )

    def test_bundled_register_provisions_once(self):
        load_lsg()
        self.run_import(dry_run=True)
        self.assertFalse(Facility.objects.exists())
        first = self.base / "mapping.csv"
        self.run_import(mapping_csv=first)
        with first.open() as file:
            ids = {r["facility_slug"]: r["facility_uuid"] for r in csv.DictReader(file)}
        self.assertEqual(len(ids), 29)
        self.assertEqual(len(set(ids.values())), 29)
        self.run_import()
        self.assertEqual(Facility.objects.count(), 29)
        self.assertEqual(
            FacilityOrganizationUser.objects.filter(user=self.creator).count(), 29
        )
        district = Organization.objects.get(name="Cuddalore")
        for obj in Facility.objects.all():
            core = obj.extensions["core"]
            self.assertEqual(core["facility_kind"], "HSC")
            self.assertEqual(str(obj.external_id), ids[core["slug"]])
            self.assertTrue(core["phc_slug"].startswith("tn-annagramam-phc-"))
            self.assertIsNone(obj.pincode)
            self.assertFalse(obj.is_public)
            self.assertIn(district.id, obj.geo_organization_cache)
            self.assertIsNotNone(obj.default_internal_organization_id)

    def test_invalid_metadata_duplicate_and_unknown_location(self):
        first, second = self.rows[:2]
        call_command("import_tn_facilities", dry_run=True, stdout=StringIO())
        for rows in (
            [first, first],
            [dict(first, extensions=second["extensions"])],
            [dict(first, facility_type="invalid")],
            [first],
        ):
            with self.subTest(rows=rows), self.assertRaises(CommandError):
                self.run_import(rows)
        self.assertFalse(Facility.objects.exists())

    def test_restrictive_extension_schema_and_user(self):
        load_lsg()
        with patch.dict(
            os.environ,
            {
                "CORE_EXTENSIONS_FACILITY_WRITE": json.dumps(
                    {"type": "object", "additionalProperties": False}
                )
            },
        ):
            with self.assertRaises(CommandError):
                self.run_import(self.rows[:1])
        self.creator.is_active = False
        self.creator.save(update_fields=["is_active"])
        with self.assertRaises(CommandError):
            self.run_import(self.rows[:1])
        self.assertFalse(Facility.objects.exists())

    def test_conflicts_roll_back_the_batch(self):
        load_lsg()
        first, second = self.rows[:2]
        self.run_import([second])
        saved = Facility.objects.get()
        with self.assertRaisesMessage(CommandError, "Conflicting existing facility"):
            self.run_import([first, dict(second, name="Different")])
        self.assertEqual(Facility.objects.get(), saved)
        saved.delete()
        with self.assertRaisesMessage(CommandError, "Conflicting existing facility"):
            self.run_import([first, second])
        self.assertFalse(Facility.objects.exists())
