from django.core.cache import cache
from django.db import migrations, transaction
from django.db.models import Exists, OuterRef


def grant_household_view(apps, schema_editor):
    database = schema_editor.connection.alias
    permissions = apps.get_model("security", "PermissionModel").objects.using(database)
    roles = apps.get_model("security", "RoleModel").objects.using(database)
    role_permission = apps.get_model("security", "RolePermission")
    grants = role_permission.objects.using(database)

    permission, _ = permissions.update_or_create(
        slug="can_view_tn_households",
        defaults={
            "name": "Can View Tamil Nadu Households",
            "description": "List and view households in the organization",
            "context": "ORGANIZATION",
            "deleted": False,
            "temp_deleted": False,
        },
    )
    existing = grants.filter(
        permission=permission, role_id=OuterRef("pk"), deleted=False, temp_deleted=False
    )
    missing = list(
        roles.filter(
            ~Exists(existing), deleted=False, temp_deleted=False, is_archived=False
        ).values_list("pk", flat=True)
    )
    if not missing:
        return

    grants.bulk_create(
        role_permission(role_id=role_id, permission=permission) for role_id in missing
    )
    cache_keys = [
        key.format(role_id)
        for role_id in missing
        for key in ("role_permissions:{}", "role_permissions_cache:{}")
    ]
    transaction.on_commit(lambda: cache.delete_many(cache_keys), using=database)


class Migration(migrations.Migration):
    dependencies = [
        ("care_tn", "0005_pds_household_import"),
        ("security", "0006_rolemodel_contexts"),
    ]

    # Existing grants are indistinguishable from grants entered after this migration.
    operations = [migrations.RunPython(grant_household_view, migrations.RunPython.noop)]
