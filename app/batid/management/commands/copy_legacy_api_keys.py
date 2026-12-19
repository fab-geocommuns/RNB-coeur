from batid.services.api_keys import copy_legacy_tokens
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        "Copy as API keys the DRF tokens the previous code created during the "
        "deploy. Run once right after the deploy."
    )

    def handle(self, *args, **options):
        copied = copy_legacy_tokens()
        self.stdout.write(f"{copied} legacy token(s) copied as API keys")
