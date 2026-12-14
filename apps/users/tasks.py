"""Celery tasks for the users app (picked up by app.autodiscover_tasks())."""
from __future__ import annotations

from celery import shared_task


@shared_task
def purge_expired_guests_task() -> int:
    from apps.users.guest_lifecycle import purge_expired_guests

    return sum(1 for e in purge_expired_guests() if e["action"] in ("delete", "abort games and delete"))
