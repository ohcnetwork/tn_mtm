from pathlib import Path

from django.core.management.base import BaseCommand

from care_tn.ration_shops import import_links, read_links


class Command(BaseCommand):
    help = "Load which ration shops each facility (HSC) serves."

    def add_arguments(self, parser):
        parser.add_argument(
            "--csv",
            type=Path,
            required=True,
            help="CSV with facility_slug and ration_shop_code columns.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Check the file against the database, then roll back.",
        )
        parser.add_argument(
            "--prune",
            action="store_true",
            help="Delete links of the listed facilities that the file no longer has.",
        )

    def handle(self, *args, **options):
        links = read_links(Path(options["csv"]))
        facilities = len({link.facility_slug for link in links})
        shops = len({link.code for link in links})
        self.stdout.write(
            f"Validated {len(links)} links: {facilities} facilities, {shops} shops."
        )
        counts = import_links(links, prune=options["prune"], dry_run=options["dry_run"])
        summary = ", ".join(f"{key} {value}" for key, value in sorted(counts.items()))
        prefix = "Dry run, rolled back: " if options["dry_run"] else ""
        self.stdout.write(self.style.SUCCESS(f"{prefix}{summary}"))
