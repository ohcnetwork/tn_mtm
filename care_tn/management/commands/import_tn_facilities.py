import csv
from collections import Counter
from importlib.resources import files
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from care_tn.facilities import import_facilities, read_facilities


class Command(BaseCommand):
    help = "Create facilities from the Annagramam register or a supplied CSV."

    def add_arguments(self, parser):
        parser.add_argument(
            "--csv", type=Path, help="Override the bundled facilities CSV."
        )
        parser.add_argument(
            "--created-by", help="Care username for the new facilities' administrator."
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate the file. Add --created-by to also check the database.",
        )
        parser.add_argument(
            "--mapping-csv",
            type=Path,
            help="New CSV for the slug to Care UUID mapping.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        username = options["created_by"]
        output = Path(options["mapping_csv"]) if options["mapping_csv"] else None
        if not username and not dry_run:
            raise CommandError("Provide --created-by with an authorized Care username.")
        if output and (dry_run or output.exists() or not output.parent.is_dir()):
            raise CommandError(
                "Use --mapping-csv on a real run with a new file in an existing directory."
            )
        path = (
            Path(options["csv"])
            if options["csv"]
            else files("care_tn").joinpath("data", "annagramam_facilities.csv")
        )
        entries = read_facilities(path)
        self.stdout.write(f"Validated {len(entries)} facilities.")
        if not username:
            return

        results = import_facilities(entries, username, dry_run=dry_run)
        counts = Counter(status for _, _, status in results)
        if output:
            try:
                with output.open("x", encoding="utf-8", newline="") as file:
                    writer = csv.writer(file)
                    writer.writerow(("facility_slug", "facility_uuid", "status"))
                    writer.writerows(results)
            except OSError as error:
                raise CommandError(
                    f"Facilities saved. Rerun with a writable mapping path: {error}"
                ) from error
        action = "Would create" if dry_run else "Created"
        self.stdout.write(
            f"{action} {counts['planned'] + counts['created']}, reused {counts['existing']} facilities."
        )
