from celery import shared_task


@shared_task(name="apps.skills.tasks.run_skill_match", soft_time_limit=60, time_limit=90, ignore_result=True)
def run_skill_match(match_id: int) -> None:
    """Play one queued skill match. The match itself also stops at SKILLS_MATCH_TIMEOUT_SECONDS."""
    from apps.skills.service import run_match_now
    run_match_now(match_id)
