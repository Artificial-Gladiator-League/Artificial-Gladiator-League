"""The "Deleted user": the stand-in that keeps a deleted account's matches readable.

When an account is erased, every game and tournament match it played stays, so opponents keep their history
and replays. Those rows point at this one inactive account instead (``on_delete=models.SET(get_deleted_user)``
on the player fields), which shows as "Deleted user". It cannot log in and is never ranked.
"""
from django.contrib.auth import get_user_model

DELETED_USERNAME = "Deleted user"


def get_deleted_user():
    """The shared stand-in account, created the first time an account is erased."""
    user_model = get_user_model()
    user, created = user_model.objects.get_or_create(
        username=DELETED_USERNAME, defaults={"is_active": False, "is_staff": False, "is_superuser": False})
    if created:
        user.set_unusable_password()
        user.save(update_fields=["password"])
    return user
