"""The one-time "Choose your gladiator name" page for real accounts that have no name yet."""
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods

from .forms import NAMES_CONFIRM_LABEL
from .gladiator import NAME_WARNING, check_name, claim_name
from .guests import registered_required


class ChooseGladiatorNameForm(forms.Form):
    ai_name = forms.CharField(
        max_length=120, label="Gladiator name", help_text=NAME_WARNING,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. Night Owl"}),
    )
    names_confirm = forms.BooleanField(
        label=NAMES_CONFIRM_LABEL,
        error_messages={"required": "Please confirm that you understand your gladiator name cannot be changed."},
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_ai_name(self):
        return check_name(self.cleaned_data.get("ai_name", ""), user=self.user)


@login_required
@registered_required
@require_http_methods(["GET", "POST"])
def choose_gladiator_name(request):
    """Shown once. After it is saved the name is permanent and this page just goes back to the profile."""
    user = request.user
    nxt = request.POST.get("next") or request.GET.get("next") or ""
    if not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        nxt = ""
    if user.has_gladiator_name:
        return redirect(nxt or "users:profile")
    form = ChooseGladiatorNameForm(request.POST or None, user=user)
    if request.method == "POST" and form.is_valid():
        try:
            claim_name(user, form.cleaned_data["ai_name"])
        except ValidationError as exc:
            form.add_error("ai_name", exc)
        else:
            messages.success(request, f"Welcome, {user.ai_name}. Your gladiator name is now permanent.")
            return redirect(nxt or "users:profile")
    return render(request, "users/choose_gladiator_name.html", {"form": form, "next": nxt},
                  status=400 if request.method == "POST" else 200)
