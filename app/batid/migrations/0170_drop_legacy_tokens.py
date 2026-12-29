from django.db import migrations

# Dropping the foreign key also locks auth_user
DROP_LEGACY_TOKENS = """
SET LOCAL lock_timeout = '5s';
DROP TABLE IF EXISTS authtoken_token;
"""


class Migration(migrations.Migration):
    """Table of rest_framework.authtoken, emptied by 0169 and read by no code since."""

    dependencies = [
        ("batid", "0169_empty_legacy_tokens"),
    ]

    operations = [
        migrations.RunSQL(DROP_LEGACY_TOKENS),
    ]
