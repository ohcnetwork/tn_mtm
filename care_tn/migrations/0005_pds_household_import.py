import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("care_tn", "0004_household_coordinates"),
        ("emr", "0090_detectedissue_note"),
    ]

    operations = [
        migrations.AddField(
            model_name="household",
            name="pds_family_key",
            field=models.CharField(
                editable=False, max_length=64, null=True, unique=True
            ),
        ),
        migrations.CreateModel(
            name="PDSHouseholdMember",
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
                ("source_key", models.CharField(editable=False, max_length=64)),
                ("relationship", models.CharField(blank=True, max_length=100)),
                (
                    "household",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="care_tn.household",
                    ),
                ),
                (
                    "patient",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="emr.patient",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("household", "source_key"),
                        name="tn_household_pds_member_unique",
                    )
                ]
            },
        ),
    ]
