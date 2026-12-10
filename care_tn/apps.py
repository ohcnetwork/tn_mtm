from django.apps import AppConfig


class CareTNConfig(AppConfig):
    name = "care_tn"
    verbose_name = "Care Tamil Nadu"

    def ready(self):
        from care.security.permissions.base import PermissionController

        from care_tn.permissions import HouseholdPermissions

        PermissionController.register_permission_handler(HouseholdPermissions)
        if PermissionController.cache:
            PermissionController.build_cache()
