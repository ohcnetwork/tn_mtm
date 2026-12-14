import django.db.models.deletion
import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("care_tn", "0007_household_stats_organization_ancestry_index"),
        ("emr", "0090_detectedissue_note"),
        ("facility", "0487_facility_extensions"),
    ]

    operations = [
        migrations.CreateModel(
            name="PatientPrimaryFacility",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "external_id",
                    models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
                ),
                ("created_date", models.DateTimeField(auto_now_add=True)),
                ("modified_date", models.DateTimeField(auto_now=True)),
                (
                    "facility",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="facility.facility",
                    ),
                ),
                (
                    "patient",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="emr.patient",
                    ),
                ),
            ],
            options={
                "ordering": ("-modified_date", "-id"),
            },
        ),
    ]
