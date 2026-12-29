import hashlib

from django.db import migrations

LEGACY_KEY_NAME = "Clé historique"


def copy_legacy_tokens(apps, schema_editor):
    """Copy every DRF token as an API key with the same value.

    Done in the migration, not in a task: the keys must authenticate from the first
    request of the new code. Self-contained (no app code) so it keeps running as is.
    """
    Token = apps.get_model("authtoken", "Token")
    ApiKey = apps.get_model("batid", "ApiKey")
    ApiKey.objects.bulk_create(
        ApiKey(
            user_id=token.user_id,
            name=LEGACY_KEY_NAME,
            digest=hashlib.sha256(token.key.encode()).hexdigest(),
            created_at=token.created,
        )
        for token in Token.objects.all().iterator()
    )


def delete_legacy_copies(apps, schema_editor):
    """Delete the keys holding the value of a DRF token. Not by name: an owner may
    name a key of their own "Clé historique"."""
    Token = apps.get_model("authtoken", "Token")
    ApiKey = apps.get_model("batid", "ApiKey")
    ApiKey.objects.filter(
        digest__in=[
            hashlib.sha256(key.encode()).hexdigest()
            for key in Token.objects.values_list("key", flat=True).iterator()
        ]
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("batid", "0167_apikey"),
        ("authtoken", "0004_alter_tokenproxy_options"),
    ]

    operations = [
        migrations.RunPython(copy_legacy_tokens, delete_legacy_copies, elidable=False),
    ]
