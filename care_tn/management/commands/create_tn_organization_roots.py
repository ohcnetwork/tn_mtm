from care.emr.models.organization import Organization
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Q

from care_tn.geography import ROOTS_LOCK_ID

HIERARCHIES = (("revenue", "Revenue"), ("lsgd", "LSGD"), ("health", "Health"))


class Command(BaseCommand):
    help = "Create the Revenue, LSGD and Health government organization roots."

    def handle(self, *args, **options):
        results = []
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", [ROOTS_LOCK_ID])

            # Include deleted roots so reruns cannot replace an archived hierarchy.
            roots = Organization._base_manager.filter(  # noqa: SLF001
                org_type="govt", parent__isnull=True
            )
            for key, name in HIERARCHIES:
                created = False
                try:
                    root = roots.get(
                        Q(metadata__care_tn_hierarchy=key) | Q(name__iexact=name)
                    )
                except Organization.DoesNotExist:
                    root = Organization.objects.create(
                        name=name,
                        org_type="govt",
                        system_generated=True,
                        metadata={
                            "country": "India",
                            "govt_org_type": "state",
                            "care_tn_hierarchy": key,
                        },
                    )
                    created = True
                except Organization.MultipleObjectsReturned:
                    message = (
                        f"Multiple top-level government organizations match {name}."
                    )
                    raise CommandError(message) from None

                if root.deleted:
                    message = f"The top-level government organization for {name} is soft-deleted."
                    raise CommandError(message)
                if root.metadata.get("care_tn_hierarchy") not in (None, key):
                    message = f"The matching organization for {name} belongs to a different hierarchy."
                    raise CommandError(message)

                results.append((root, created))

        for root, created in results:
            action = "Created" if created else "Already exists"
            self.stdout.write(f"{action} {root.name} ({root.external_id})")
