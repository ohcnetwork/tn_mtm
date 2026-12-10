from io import StringIO

from care.emr.models.organization import Organization
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase


class CreateTamilNaduOrganizationRootsTests(TestCase):
    def run_command(self):
        call_command("create_tn_organization_roots", stdout=StringIO())

    def test_creates_three_govt_roots_and_reuses_them_on_rerun(self):
        self.run_command()

        first_roots = {
            organization.name: organization
            for organization in Organization.objects.all()
        }
        self.assertEqual(set(first_roots), {"Revenue", "LSGD", "Health"})
        for name, organization in first_roots.items():
            with self.subTest(name=name):
                self.assertEqual(organization.org_type, "govt")
                self.assertTrue(organization.system_generated)
                self.assertIsNone(organization.parent_id)
                self.assertIsNone(organization.root_org_id)
                self.assertEqual(organization.level_cache, 0)
                self.assertEqual(organization.parent_cache, [])
                self.assertEqual(organization.metadata["country"], "India")
                self.assertEqual(organization.metadata["govt_org_type"], "state")
                self.assertEqual(
                    organization.metadata["care_tn_hierarchy"], name.lower()
                )

        self.run_command()

        self.assertEqual(
            dict(Organization.objects.values_list("name", "external_id")),
            {
                name: organization.external_id
                for name, organization in first_roots.items()
            },
        )
        self.assertEqual(Organization.objects.count(), 3)

    def test_reuses_existing_root_without_changing_other_organizations(self):
        existing = Organization.objects.create(
            name="hEaLtH", org_type="govt", metadata={"custom": "keep"}
        )
        revenue_child = Organization.objects.create(
            name="Revenue", org_type="govt", parent=existing
        )
        lsgd_team = Organization.objects.create(name="LSGD", org_type="team")

        self.run_command()

        roots = Organization.objects.filter(org_type="govt", parent__isnull=True)
        self.assertCountEqual(
            roots.values_list("name", flat=True), ["Revenue", "LSGD", existing.name]
        )
        self.assertEqual(
            roots.get(name__iexact="health").external_id, existing.external_id
        )
        existing.refresh_from_db()
        revenue_child.refresh_from_db()
        lsgd_team.refresh_from_db()
        self.assertEqual(existing.metadata, {"custom": "keep"})
        self.assertEqual(revenue_child.parent_id, existing.id)
        self.assertEqual(lsgd_team.org_type, "team")

    def test_deleted_root_conflict_is_reported_without_partial_creates(self):
        deleted = Organization.objects.create(name="Health", org_type="govt")
        deleted.delete()

        with self.assertRaises(CommandError):
            self.run_command()

        deleted.refresh_from_db()
        self.assertTrue(deleted.deleted)
        self.assertFalse(Organization.objects.exists())
