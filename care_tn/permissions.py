from enum import Enum

from care.security.permissions.constants import Permission, PermissionContext
from care.security.roles.role import ADMINISTRATOR, RoleController


class HouseholdPermissions(Enum):
    can_view_tn_households = Permission(
        "Can View Tamil Nadu Households",
        "List and view households in the organization",
        PermissionContext.ORGANIZATION,
        RoleController.get_roles(),
    )
    can_manage_tn_households = Permission(
        "Can Manage Tamil Nadu Households",
        "Create, update and delete households and manage patient membership",
        PermissionContext.ORGANIZATION,
        [ADMINISTRATOR],
    )
    can_import_tn_households = Permission(
        "Can Bulk Import Tamil Nadu Households",
        "Create, update and move households and their members in bulk",
        PermissionContext.ORGANIZATION,
        [ADMINISTRATOR],
    )
    can_lookup_tn_households_by_aadhaar = Permission(
        "Can Look Up Tamil Nadu Households by Aadhaar",
        "Look up and import PDS households in assigned government organizations",
        PermissionContext.ORGANIZATION,
        [ADMINISTRATOR],
    )
