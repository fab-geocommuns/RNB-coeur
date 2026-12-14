from django.db import migrations

# unique_user_email (0101) is case-sensitive. UPPER matches the SQL Django emits for
# email__iexact on PostgreSQL, so the index also serves those lookups.


class Migration(migrations.Migration):

    dependencies = [
        ("batid", "0165_summerchallenge_sc_city_event_idx"),
    ]

    operations = [
        migrations.RunSQL(
            "CREATE UNIQUE INDEX unique_user_email_case_insensitive "
            "ON auth_user (UPPER(email));",
            reverse_sql="DROP INDEX IF EXISTS unique_user_email_case_insensitive;",
        ),
    ]
