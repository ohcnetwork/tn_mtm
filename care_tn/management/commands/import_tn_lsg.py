from importlib.resources import files
from pathlib import Path

from django.core.management.base import BaseCommand

from care_tn.geography import import_organizations, read_geography


class Command(BaseCommand):
    help = "Load the Tamil Nadu local bodies and electoral wards under the LSGD root."

    def add_arguments(self, parser):
        parser.add_argument("--csv", type=Path, help="Override the bundled LSG CSV.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate and summarize the CSV without accessing the database.",
        )

    def handle(self, *args, **options):
        csv_path = (
            Path(options["csv"])
            if options["csv"]
            else files("care_tn").joinpath("data", "tamil_nadu_lsg.csv")
        )
        geography = read_geography(csv_path)
        summary = ", ".join(
            f"{kind}={count:,}" for kind, count in sorted(geography.counts.items())
        )
        self.stdout.write(
            f"Validated {sum(geography.counts.values()):,} nodes ({summary})"
        )
        if options["dry_run"]:
            return

        counts = import_organizations(geography)
        self.stdout.write(
            self.style.SUCCESS(
                f"Created {counts['created']:,}, updated {counts['updated']:,}, "
                f"unchanged {counts['unchanged']:,} organizations."
            )
        )
