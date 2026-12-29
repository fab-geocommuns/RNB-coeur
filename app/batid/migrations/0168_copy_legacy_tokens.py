from django.db import migrations


class Migration(migrations.Migration):
    """Empty, 0169 copies the DRF tokens. Kept: the servers have already recorded it."""

    dependencies = [
        ("batid", "0167_apikey"),
    ]

    operations = []
