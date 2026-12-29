from batid.services.user import close_sessions
from django import forms
from django.contrib.admin.forms import (
    AdminPasswordChangeForm as BaseOwnPasswordChangeForm,
)
from django.contrib.auth.forms import (
    AdminPasswordChangeForm as BaseUserPasswordChangeForm,
)
from django.contrib.auth.models import User
from django.db import transaction


class CloseSessionsMixin:
    """Close the site sessions of the user with the change of password. API keys are kept."""

    @transaction.atomic
    def save(self, commit=True):
        user = super().save(commit=commit)  # type: ignore[misc]
        close_sessions(user)
        return user


class UserPasswordChangeForm(CloseSessionsMixin, BaseUserPasswordChangeForm):
    """Django Admin: set or disable the password of any user."""


class OwnPasswordChangeForm(CloseSessionsMixin, BaseOwnPasswordChangeForm):
    """Django Admin: change one's own password."""


class RollbackForm(forms.Form):
    user = forms.ModelChoiceField(
        queryset=User.objects.all().order_by("username"),
        required=True,
        label="Utilisateur",
    )
    start_time = forms.DateTimeField(
        required=False,
        label="Date de début",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local", "step": "1"}),
    )
    end_time = forms.DateTimeField(
        required=False,
        label="Date de fin",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local", "step": "1"}),
    )
