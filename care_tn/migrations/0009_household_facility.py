import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("care_tn", "0008_patient_primary_facility"),
        ("facility", "0487_facility_extensions"),
    ]

    operations = [
        migrations.AddField(
            model_name="household",
            name="facility",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="facility.facility",
            ),
        ),
    ]
