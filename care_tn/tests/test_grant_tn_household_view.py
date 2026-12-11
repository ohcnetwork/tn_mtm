from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.core.management import call_command
from django.db import connection
from django.test import TestCase

from care.security.models import PermissionModel, RoleModel, RolePermission
from care_tn.permissions import HouseholdPermissions

VIEW_HOUSEHOLDS = HouseholdPermissions.can_view_tn_households.name
MANAGE_HOUSEHOLDS = HouseholdPermissions.can_manage_tn_households.name


class GrantTNHouseholdViewTests(TestCase):
    def grant(self):
        migration = import_module("care_tn.migrations.0006_grant_tn_household_view")
        migration.grant_household_view(apps, SimpleNamespace(connection=connection))

    def test_existing_active_roles_receive_view_permission_once(self):
        system_role = RoleModel.objects.create(name="System test role", is_system=True)
        custom_role = RoleModel.objects.create(name="Custom test role")
        archived = RoleModel.objects.create(name="Archived test role", is_archived=True)
        deleted = RoleModel.objects.create(name="Deleted test role", deleted=True)
        affected_roles = [system_role.pk, custom_role.pk, archived.pk, deleted.pk]
        manage, _ = PermissionModel.objects.get_or_create(slug=MANAGE_HOUSEHOLDS)
        RolePermission.objects.create(role=system_role, permission=manage)
        self.assertNotIn(VIEW_HOUSEHOLDS, system_role.get_permission_sk_for_role())
        self.assertEqual(
            [
                permission["slug"]
                for permission in system_role.get_permissions_for_role()
            ],
            [MANAGE_HOUSEHOLDS],
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.grant()
        self.grant()
        self.assertCountEqual(
            RolePermission.objects.filter(role_id__in=affected_roles).values_list(
                "role_id", "permission__slug"
            ),
            [
                (system_role.pk, MANAGE_HOUSEHOLDS),
                (system_role.pk, VIEW_HOUSEHOLDS),
                (custom_role.pk, VIEW_HOUSEHOLDS),
            ],
        )
        self.assertIn(VIEW_HOUSEHOLDS, system_role.get_permission_sk_for_role())
        self.assertIn(
            VIEW_HOUSEHOLDS,
            [
                permission["slug"]
                for permission in system_role.get_permissions_for_role()
            ],
        )

    def test_registers_permission_when_sync_has_not_run(self):
        PermissionModel.objects.filter(slug=VIEW_HOUSEHOLDS).delete()

        self.grant()

        registered = PermissionModel.objects.get(slug=VIEW_HOUSEHOLDS)
        self.assertEqual(
            registered.name, HouseholdPermissions.can_view_tn_households.value.name
        )
        self.assertEqual(registered.context, "ORGANIZATION")

    def test_care_sync_preserves_system_and_custom_role_grants(self):
        call_command("sync_permissions_roles")
        custom_role = RoleModel.objects.create(name="Custom test role")
        self.grant()

        call_command("sync_permissions_roles")

        expected_roles = set(
            RoleModel.objects.filter(is_system=True).values_list("pk", flat=True)
        ) | {custom_role.pk}
        self.assertEqual(
            set(
                RolePermission.objects.filter(
                    permission__slug=VIEW_HOUSEHOLDS,
                    role_id__in=expected_roles,
                    temp_deleted=False,
                ).values_list("role_id", flat=True)
            ),
            expected_roles,
        )
