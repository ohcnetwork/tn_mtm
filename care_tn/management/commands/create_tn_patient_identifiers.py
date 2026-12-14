from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from care_tn.identifiers import SMART_CARD_SYSTEM, ensure_smart_card_config


class Command(BaseCommand):
    help = "Create the PDS smart card instance patient identifier used by imports."

    def handle(self, *args, **options):
        try:
            with transaction.atomic():
                config, action = ensure_smart_card_config()
        except ValueError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(
            f"Smart card identifier ({SMART_CARD_SYSTEM}) {config.external_id}: {action}"
        )
        if action == "updated":
            self.stdout.write(
                "Restart the Care API processes: they cache identifier configurations."
            )
