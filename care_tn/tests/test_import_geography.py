import csv
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from care.emr.models.organization import Organization
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

HEADER = ("key", "parent_key", "name", "kind", "ward_number", "source_metadata")
STATE = ("tn", "", "Tamil Nadu", "state", "", "")
DISTRICT = ("district:test", "tn", "Test District", "district", "", "")
RURAL_BLOCK = (
    "block:test",
    "district:test",
    "Test Block Panchayat",
    "block_panchayat",
    "",
    "",
)
VILLAGE = (
    "village:test",
    "block:test",
    "Test Grama Panchayat",
    "grama_panchayat",
    "",
    "",
)
HABITATION = (
    "habitation:test",
    "village:test",
    "Test Habitation",
    "habitation",
    "",
    "",
)
STREET = (
    "street:test",
    "habitation:test",
    "Test Street",
    "street",
    "",
    '{"street_gid":"001234","hsc_gid":"0078"}',
)
ANOTHER_STREET = (
    "street:other",
    "habitation:test",
    "Test Street",
    "street",
    "",
    '{"street_gid":"009999"}',
)
MUNICIPALITY = (
    "municipality:test",
    "district:test",
    "Test Municipality",
    "municipality",
    "",
    "",
)
WARD = ("ward:test:7", "municipality:test", "7: Test Ward", "ward", "7", "")
ANOTHER_MUNICIPALITY = (
    "municipality:other",
    "district:test",
    "Other Municipality",
    "municipality",
    "",
    "",
)
ANOTHER_WARD = ("ward:other:7", "municipality:other", "7: Test Ward", "ward", "7", "")
ROWS = (
    STATE,
    DISTRICT,
    RURAL_BLOCK,
    VILLAGE,
    HABITATION,
    STREET,
    ANOTHER_STREET,
    MUNICIPALITY,
    WARD,
    ANOTHER_MUNICIPALITY,
    ANOTHER_WARD,
)


class ImportTamilNaduGeographyTests(TestCase):
    def run_import(self, rows=ROWS, *, dry_run=False):
        with TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "geography.csv"
            with path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(HEADER)
                writer.writerows(rows)
            return call_command(
                "import_tn_geography",
                csv=str(path),
                dry_run=dry_run,
                stdout=StringIO(),
            )

    def test_import_creates_care_hierarchy_for_rural_and_urban_locations(self):
        self.run_import()

        organizations = {
            org.metadata["care_tn_geography"]["key"]: org
            for org in Organization.objects.all()
        }
        self.assertEqual(len(organizations), len(ROWS))
        for key, parent_key, name, kind, ward_number, _ in ROWS:
            with self.subTest(key=key):
                org = organizations[key]
                self.assertEqual(org.name, name)
                self.assertEqual(org.org_type, "govt")
                self.assertTrue(org.system_generated)
                self.assertEqual(org.metadata["country"], "India")
                self.assertEqual(org.metadata["govt_org_type"], kind)
                if ward_number:
                    self.assertEqual(org.metadata["govt_org_id"], int(ward_number))
                if parent_key:
                    parent = organizations[parent_key]
                    self.assertEqual(org.parent_id, parent.id)
                    self.assertEqual(org.root_org_id, organizations["tn"].id)
                    self.assertEqual(
                        org.parent_cache, [*parent.parent_cache, parent.id]
                    )
                    self.assertEqual(org.level_cache, parent.level_cache + 1)
                    self.assertTrue(parent.has_children)

        self.assertEqual(organizations["tn"].parent_cache, [])
        self.assertEqual(organizations["tn"].level_cache, 0)
        self.assertIsNone(organizations["tn"].root_org_id)
        self.assertEqual(
            organizations["district:test"].metadata["govt_org_children_type"],
            "local_body",
        )
        self.assertEqual(
            organizations["municipality:test"].metadata["govt_org_children_type"],
            "ward",
        )
        street = organizations["street:test"]
        self.assertFalse(street.has_children)
        self.assertEqual(
            street.metadata["care_tn_geography"]["source"],
            {"street_gid": "001234", "hsc_gid": "0078"},
        )

    def test_rerun_reuses_existing_state_and_keeps_ids_and_metadata(self):
        existing = Organization.objects.create(
            name="Tamil Nadu",
            org_type="govt",
            metadata={"country": "India", "govt_org_type": "state", "custom": "keep"},
        )
        self.run_import()
        first_version = {org.pk: org.external_id for org in Organization.objects.all()}
        existing.name = "Tamil Nadu (local display name)"
        existing.save(update_fields=["name"])
        self.run_import()

        existing.refresh_from_db()
        self.assertTrue(existing.has_children)
        self.assertEqual(existing.name, "Tamil Nadu (local display name)")
        self.assertEqual(existing.metadata["custom"], "keep")
        self.assertEqual(
            {org.pk: org.external_id for org in Organization.objects.all()},
            first_version,
        )
        self.assertEqual(len(first_version), len(ROWS))
        self.assertEqual(
            Organization.objects.get(name="Test District").parent_id,
            existing.id,
        )

    def test_dry_run_validates_without_creating_organizations(self):
        self.run_import(dry_run=True)
        self.assertFalse(Organization.objects.exists())

    def test_malformed_parent_and_duplicate_key_leave_database_empty(self):
        orphan = ("ward:orphan", "missing-parent", "Orphan", "ward", "1", "")
        for invalid_row in (orphan, DISTRICT):
            with self.subTest(invalid_row=invalid_row):
                with self.assertRaises(CommandError):
                    self.run_import((*ROWS, invalid_row))
                self.assertFalse(Organization.objects.exists())

    def test_conflict_with_deleted_parent_rolls_back_other_creates(self):
        self.run_import()
        village = Organization.objects.get(name="Test Grama Panchayat")
        village.delete()
        extra_district = ("district:new", "tn", "New District", "district", "", "")
        with self.assertRaises(CommandError):
            self.run_import((STATE, extra_district, *ROWS[1:]))

        self.assertFalse(Organization.objects.filter(name="New District").exists())
        self.assertFalse(Organization.objects.filter(pk=village.pk).exists())
        village.refresh_from_db()
        self.assertTrue(village.deleted)

    def test_existing_source_key_cannot_be_imported_under_a_new_parent(self):
        self.run_import()
        street = Organization.objects.get(metadata__care_tn_geography__key=STREET[0])
        original_parent_id = street.parent_id
        original_external_id = street.external_id
        moved_street = (STREET[0], VILLAGE[0], *STREET[2:])
        changed_rows = [moved_street if row == STREET else row for row in ROWS]

        with self.assertRaisesMessage(CommandError, "Cannot reparent"):
            self.run_import(changed_rows)

        persisted = Organization.objects.get(metadata__care_tn_geography__key=STREET[0])
        self.assertEqual(persisted.pk, street.pk)
        self.assertEqual(persisted.external_id, original_external_id)
        self.assertEqual(persisted.parent_id, original_parent_id)
