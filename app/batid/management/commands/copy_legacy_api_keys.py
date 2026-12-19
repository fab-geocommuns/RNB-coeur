from datetime import timedelta

from batid.services.api_keys import copy_legacy_tokens
from django.core.management.base import BaseCommand
from django.db.migrations.recorder import MigrationRecorder

COPY_MIGRATION = ("batid", "0168_copy_legacy_tokens")

# The migration is recorded after its copy query: a token committed in between is
# caught by starting a little before the record.
RECORD_MARGIN = timedelta(minutes=5)


class Command(BaseCommand):
    help = (
        "Copy as API keys the DRF tokens the previous code created during the "
        "deploy. Run once right after the deploy."
    )

    def handle(self, *args, **options):
        app, name = COPY_MIGRATION
        applied = MigrationRecorder.Migration.objects.get(app=app, name=name).applied
        copied = copy_legacy_tokens(since=applied - RECORD_MARGIN)
        self.stdout.write(f"{copied} legacy token(s) copied as API keys")
