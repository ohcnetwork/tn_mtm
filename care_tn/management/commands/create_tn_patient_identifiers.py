from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from care_tn.identifiers import SMART_CARD_SYSTEM, ensure_smart_card_config


class Command(BaseCommand):
    help = "Create the PDS smart card instance patient identifier used by imports."

    def handle(self, *args, **options):
        try:
            with transaction.atomic():
                config, created = ensure_smart_card_config()
        except ValueError as error:
            raise CommandError(str(error)) from error
        action = "Created" if created else "Already exists:"
        self.stdout.write(
            f"{action} smart card identifier ({SMART_CARD_SYSTEM}) {config.external_id}"
        )
