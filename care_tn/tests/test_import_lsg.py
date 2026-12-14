import csv
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from care.emr.models.organization import Organization
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from care_tn.geography import CSV_FIELDS

ROOT = ("lgd:state:33", "", "LSGD", "state", "", '{"lgd_code":"33"}')
DISTRICT = (
    "lgd:district:570",
    ROOT[0],
    "Cuddalore",
    "district",
    "",
    '{"lgd_code":"570"}',
)
BLOCK = (
    "lgd:body:6425",
    DISTRICT[0],
    "Annagramam Block Panchayat",
    "block_panchayat",
    "",
    '{"lgd_code":"6425"}',
)
GP = (
    "lgd:body:222317",
    BLOCK[0],
    "Agaram Grama Panchayat",
    "grama_panchayat",
    "",
    '{"lgd_code":"222317"}',
)
RURAL = (
    "lgd:ward:1027961",
    GP[0],
    "1: Habitation 1",
    "ward",
    "1",
    '{"lgd_ward_codes":["1027961"]}',
)
TOWN = (
    "lgd:body:252771",
    DISTRICT[0],
    "Thorapadi Town Panchayat",
    "town_panchayat",
    "",
    '{"lgd_code":"252771"}',
)
URBAN = (
    "lgd:ward:123",
    TOWN[0],
    "1: Ward 1",
    "ward",
    "1",
    '{"lgd_ward_codes":["123","456"]}',
)
EMPTY = (
    "lgd:body:999",
    BLOCK[0],
    "New Grama Panchayat",
    "grama_panchayat",
    "",
    '{"lgd_code":"999"}',
)
ROWS = (ROOT, DISTRICT, BLOCK, GP, RURAL, TOWN, URBAN, EMPTY)


def load_lsg(rows=ROWS, **kwargs):
    with TemporaryDirectory() as folder:
        path = Path(folder) / "lsg.csv"
        with path.open("w", newline="") as file:
            csv.writer(file).writerows([CSV_FIELDS, *rows])
        call_command("import_tn_lsg", csv=path, stdout=StringIO(), **kwargs)


class ImportLSGTests(TestCase):
    def test_tree_and_rerun(self):
        old = Organization.objects.create(name="Tamil Nadu", org_type="govt")
        call_command("create_tn_organization_roots", stdout=StringIO())
        root = Organization.objects.get(name="LSGD")
        load_lsg()
        ids = dict(Organization.objects.values_list("pk", "external_id"))
        load_lsg()
        self.assertEqual(
            ids, dict(Organization.objects.values_list("pk", "external_id"))
        )
        old.refresh_from_db()
        self.assertFalse(old.has_children)
        nodes = {
            o.metadata["care_tn_geography"]["key"]: o
            for o in Organization.objects.filter(metadata__has_key="care_tn_geography")
        }
        self.assertEqual(nodes[ROOT[0]], root)
        self.assertEqual(len(nodes), len(ROWS))
        for key, parent, name, kind, ward, _ in ROWS:
            org = nodes[key]
            self.assertEqual(org.metadata["govt_org_type"], kind)
            self.assertEqual(org.name, name)
            if parent:
                self.assertEqual(org.root_org, root)
                self.assertEqual(org.parent, nodes[parent])
                self.assertEqual(
                    org.parent_cache, [*org.parent.parent_cache, org.parent_id]
                )
                self.assertEqual(org.level_cache, len(org.parent_cache))
                self.assertTrue(org.parent.has_children)
            if ward:
                self.assertEqual(org.metadata["govt_org_id"], int(ward))
        self.assertFalse(nodes[EMPTY[0]].has_children)
        self.assertEqual(
            nodes[URBAN[0]].metadata["care_tn_geography"]["source"]["lgd_ward_codes"],
            ["123", "456"],
        )

    def test_reuse_renamed_root_and_local_metadata(self):
        root = Organization.objects.create(
            name="Local Government",
            org_type="govt",
            metadata={"care_tn_hierarchy": "lsgd", "local": True},
        )
        load_lsg()
        root.refresh_from_db()
        self.assertTrue(root.metadata["local"])
        self.assertEqual(root.name, "Local Government")
        self.assertEqual(Organization.objects.get(name="Cuddalore").parent, root)

    def test_adopt_existing_tree(self):
        # Care's own LGD load: same names, a different root and no plug metadata.
        state = Organization.objects.create(
            name="Tamil Nadu", org_type="govt", metadata={"govt_org_type": "state"}
        )
        district = Organization.objects.create(
            name="Cuddalore", org_type="govt", parent=state
        )
        block = Organization.objects.create(
            name="Annagramam Block Panchayat", org_type="govt", parent=district
        )
        load_lsg(adopt_root=state.external_id)
        self.assertFalse(Organization.objects.filter(name="LSGD").exists())
        state.refresh_from_db()
        district.refresh_from_db()
        block.refresh_from_db()
        self.assertEqual(state.metadata["care_tn_hierarchy"], "lsgd")
        self.assertEqual(state.name, "Tamil Nadu")
        self.assertEqual(district.metadata["care_tn_geography"]["key"], DISTRICT[0])
        self.assertEqual(block.metadata["care_tn_geography"]["key"], BLOCK[0])
        self.assertEqual(
            Organization.objects.filter(name="Cuddalore", org_type="govt").count(), 1
        )
        # Rerunning with the same option is a no-op for the root.
        load_lsg(adopt_root=state.external_id)

    def test_adopt_root_conflicts(self):
        state = Organization.objects.create(name="Tamil Nadu", org_type="govt")
        call_command("create_tn_organization_roots", stdout=StringIO())
        with self.assertRaisesMessage(CommandError, "already the LSGD root"):
            load_lsg(adopt_root=state.external_id)
        district = Organization.objects.create(
            name="Cuddalore", org_type="govt", parent=state
        )
        with self.assertRaisesMessage(CommandError, "No active top-level"):
            load_lsg(adopt_root=district.external_id)
        state.refresh_from_db()
        self.assertNotIn("care_tn_hierarchy", state.metadata)

    def test_dry_run_and_invalid_inputs(self):
        load_lsg(dry_run=True)
        for row in (
            GP,
            ("lgd:body:88", "unknown", "Test", "municipality", "", '{"lgd_code":"88"}'),
            (
                "lgd:ward:789",
                GP[0],
                "Duplicate",
                "ward",
                "1",
                '{"lgd_ward_codes":["789"]}',
            ),
            (
                "lgd:ward:456",
                GP[0],
                "Duplicate code",
                "ward",
                "2",
                '{"lgd_ward_codes":["456"]}',
            ),
        ):
            with self.subTest(row=row), self.assertRaises(CommandError):
                load_lsg([*ROWS, row])
        self.assertFalse(Organization.objects.exists())

    def test_reparent_and_soft_delete_are_conflicts(self):
        load_lsg()
        moved = (RURAL[0], EMPTY[0], *RURAL[2:])
        with self.assertRaisesMessage(CommandError, "Cannot reparent"):
            load_lsg([r for r in ROWS if r != RURAL] + [moved])
        Organization.objects.get(name=GP[2]).delete()
        extra = (
            "lgd:district:99",
            ROOT[0],
            "New district",
            "district",
            "",
            '{"lgd_code":"99"}',
        )
        with self.assertRaisesMessage(CommandError, "soft-deleted"):
            load_lsg([*ROWS, extra])
        self.assertFalse(Organization.objects.filter(name=extra[2]).exists())
