from django.db import migrations


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("care_tn", "0006_grant_tn_household_view")]

    operations = [
        # The plug owns the index. The organization model belongs to Core Care.
        migrations.RunSQL(
            sql="""
                CREATE INDEX CONCURRENTLY IF NOT EXISTS tn_org_ancestry_active_gin
                ON emr_organization USING GIN (parent_cache)
                WHERE NOT deleted
            """,
            reverse_sql="DROP INDEX CONCURRENTLY IF EXISTS tn_org_ancestry_active_gin",
        ),
    ]
