from django.db import migrations

EMPTY_LEGACY_TOKENS = """
SET LOCAL lock_timeout = '5s';
DO $$
BEGIN
    -- Absent from a database created without rest_framework.authtoken
    IF to_regclass('authtoken_token') IS NOT NULL THEN
        -- Locked before the copy: a token created in between would be lost
        LOCK TABLE authtoken_token IN ACCESS EXCLUSIVE MODE;
        INSERT INTO batid_apikey (user_id, name, digest, created_at)
        SELECT user_id, 'Clé historique', encode(sha256(key::bytea), 'hex'), created
        FROM authtoken_token
        ON CONFLICT (digest) DO NOTHING;
        -- Not DELETE: it leaves the clear keys on disk
        TRUNCATE authtoken_token;
        -- The former tokens page of Django Admin logged the keys in clear
        UPDATE django_admin_log SET object_repr = object_id
        FROM django_content_type ct
        WHERE ct.id = content_type_id AND ct.app_label = 'authtoken';
    END IF;
END
$$;
"""


class Migration(migrations.Migration):

    dependencies = [
        ("batid", "0168_copy_legacy_tokens"),
    ]

    operations = [
        # Irreversible: reversing 0167 would drop batid_apikey, the only copy of the keys
        migrations.RunSQL(EMPTY_LEGACY_TOKENS),
    ]
