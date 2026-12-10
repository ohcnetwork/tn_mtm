from enum import Enum

from care.security.permissions.constants import Permission, PermissionContext


class HouseholdPermissions(Enum):
    can_view_tn_households = Permission(
        "Can View Tamil Nadu Households",
        "List and view households in the organization",
        PermissionContext.ORGANIZATION,
        [],
    )
    can_manage_tn_households = Permission(
        "Can Manage Tamil Nadu Households",
        "Create, update and delete households and manage patient membership",
        PermissionContext.ORGANIZATION,
        [],
    )
