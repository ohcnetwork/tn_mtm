from uuid import UUID

from care.emr.models.organization import Organization
from django.core.management.base import BaseCommand, CommandError

from care_tn.nhm_households import (
    NHMImportError,
    fetch_nhm_addresses,
    new_nhm_households,
    save_nhm_households,
)


class Command(BaseCommand):
    help = "Import NHM household addresses into a Care organization."

    def add_arguments(self, parser):
        parser.add_argument(
            "--organization", required=True, type=UUID, help="Care organization UUID."
        )
        parser.add_argument(
            "--ration-shop-code", required=True, help="NHM ration-shop code."
        )
        parser.add_argument("--district-id", type=int, help="Optional NHM district ID.")
        parser.add_argument("--taluk-id", type=int, help="Optional NHM taluk ID.")
        parser.add_argument("--village-id", type=int, help="Optional NHM village ID.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Fetch and validate addresses without writing households.",
        )

    def handle(self, *args, **options):
        ration_shop_code = options["ration_shop_code"].strip()
        if not ration_shop_code:
            message = "Provide a ration-shop code."
            raise CommandError(message)
        filters = {
            field: options[field] for field in ("district_id", "taluk_id", "village_id")
        }
        if any(value is not None and value <= 0 for value in filters.values()):
            message = "NHM district, taluk and village IDs must be positive integers."
            raise CommandError(message)
        try:
            organization_id = Organization.objects.values_list("pk", flat=True).get(
                external_id=options["organization"]
            )
        except Organization.DoesNotExist:
            message = "Care organization not found."
            raise CommandError(message) from None

        try:
            addresses = fetch_nhm_addresses(ration_shop_code, **filters)
            if options["dry_run"]:
                added = len(
                    new_nhm_households(organization_id, addresses, ration_shop_code)
                )
                action = "Would create"
            else:
                added = save_nhm_households(
                    organization_id, addresses, ration_shop_code
                )
                action = "Created"
        except NHMImportError as error:
            raise CommandError(str(error)) from None

        self.stdout.write(
            f"Fetched {len(addresses):,} addresses. {action} {added:,} households. "
            f"Skipped {len(addresses) - added:,} repeated or previously imported addresses."
        )
