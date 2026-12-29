from django.contrib.auth.models import User
from django.contrib.gis.db import models
from django.utils import timezone


class ApiKey(models.Model):
    """An API key created by its owner, sent as `Authorization: Token <key>`.

    Only the SHA-256 digest of the key is stored: the key itself is shown once, at
    creation.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="api_keys")
    name = models.CharField(max_length=100)
    digest = models.CharField(max_length=64, unique=True)
    # A copied legacy token keeps its own creation date
    created_at = models.DateTimeField(default=timezone.now)
    # Updated at most once an hour, see RNBTokenAuthentication
    last_used_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"{self.name} ({self.user})"
