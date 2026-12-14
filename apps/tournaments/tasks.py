# ──────────────────────────────────────────────
# apps/tournaments/tasks.py
#
# Celery task stubs for automated tournament
# lifecycle management.  Wire these into your
# celery beat schedule in settings.py:
#
#   CELERY_BEAT_SCHEDULE = {
#       "schedule-tournaments-weekly": {
#           "task": "apps.tournaments.tasks.schedule_weekly_tournaments",
#           "schedule": crontab(day_of_week="monday", hour=0, minute=0),
#       },
#       "check-stale-tournaments": {
#           "task": "apps.tournaments.tasks.check_stale_tournaments",
#           "schedule": crontab(minute="*/5"),
#       },
#   }
# ──────────────────────────────────────────────
from __future__ import annotations

import logging

log = logging.getLogger(__name__)

# Attempt Celery import; if unavailable, tasks are plain functions
# callable from management commands or cron scripts.
try:
    from celery import shared_task
except ImportError:
    def shared_task(func=None, **kwargs):
        """No-op decorator when Celery is not installed."""
        if func is not None:
            return func
        return lambda f: f


@shared_task
def schedule_weekly_tournaments() -> str:
    """Create the weekly slate of tournaments.

    Equivalent to:  python manage.py schedule_tournaments
    """
    from django.core.management import call_command
    call_command("schedule_tournaments")
    return "Weekly tournaments scheduled."


@shared_task
def check_stale_tournaments() -> str:
    """Auto-start FULL tournaments that haven't kicked off yet.

    Also detects tournaments past their start_time that are still OPEN
    and either starts them (if ≥ 2 players) or aborts them.
    """
    from django.utils import timezone

    from apps.tournaments.engine import start_tournament
    from apps.tournaments.models import Tournament

    now = timezone.now()
    started = []

    # Start any tournament marked FULL
    for t in Tournament.objects.filter(status=Tournament.Status.FULL):
        start_tournament(t)
        started.append(t.name)
        log.info("Auto-started FULL tournament: %s", t.name)

    # Handle OPEN tournaments past their start_time
    for t in Tournament.objects.filter(
        status=Tournament.Status.OPEN,
        start_time__lte=now,
    ):
        if t.participant_count >= 2:
            start_tournament(t)
            started.append(t.name)
            log.info("Auto-started overdue tournament: %s (%d players)", t.name, t.participant_count)
        else:
            t.status = Tournament.Status.COMPLETED
            t.save(update_fields=["status"])
            log.info("Aborted tournament with <2 players: %s", t.name)

    return f"Checked tournaments. Started: {started or 'none'}"


@shared_task(bind=True, max_retries=0)
def ensure_tournament_integrity(self, tournament_id: int) -> dict:
    """Generic recovery task: fix lifecycle gaps.

    See :func:`apps.tournaments.lifecycle.ensure_tournament_integrity`
    for the full algorithm. This task is idempotent and safe to run
    repeatedly — useful for cron, admin-triggered recovery, or one-off
    operator debugging.
    """
    from apps.tournaments.lifecycle import ensure_tournament_integrity as _impl
    from apps.tournaments.models import Tournament

    try:
        t = Tournament.objects.get(pk=tournament_id)
    except Tournament.DoesNotExist:
        return {
            "tournament_id": tournament_id,
            "errors": ["tournament_not_found"],
            "actions": [],
        }
    report = _impl(t)
    log.info(
        "ensure_tournament_integrity: tournament=%s actions=%s",
        tournament_id, report.get("actions"),
    )
    return report


@shared_task
def expire_stale_prize_claims() -> str:
    """Set PrizeClaim.status=EXPIRED for unclaimed/uncollected claims past expires_at.

    Runs daily via Celery Beat. Also syncs Tournament.payout_status to CANCELLED
    and emails admins so no expired prize goes unnoticed.
    """
    from django.core.mail import mail_admins
    from django.utils import timezone

    from apps.tournaments.models import PrizeClaim, Tournament
    from apps.tournaments.payouts import sync_expiry_clock

    now = timezone.now()

    # Safety net: stop/restart the clock for any claim whose state changed without a
    # staff or winner action noticing (the clock is also synced at each such action).
    for claim in PrizeClaim.objects.filter(
        status__in=[PrizeClaim.Status.PENDING, PrizeClaim.Status.CLAIMED, PrizeClaim.Status.BLOCKED],
    ).select_related("tournament"):
        try:
            sync_expiry_clock(claim, now)
        except Exception:
            log.exception("Failed to sync the expiry clock for claim %s", claim.pk)

    to_expire = list(
        PrizeClaim.objects
        .filter(
            status__in=[PrizeClaim.Status.PENDING, PrizeClaim.Status.CLAIMED],
            expires_at__lt=now,
            expiry_paused_at__isnull=True,
        )
        .select_related("tournament", "winner")
    )

    if not to_expire:
        return "No claims to expire."

    pks = [c.pk for c in to_expire]
    PrizeClaim.objects.filter(pk__in=pks).update(status=PrizeClaim.Status.EXPIRED)

    for claim in to_expire:
        try:
            claim.tournament.payout_status = Tournament.PayoutStatus.CANCELLED
            claim.tournament.save(update_fields=["payout_status"])
        except Exception:
            log.exception(
                "Failed to update payout_status for tournament %s", claim.tournament_id
            )

    lines = "\n".join(
        f"  \u2022 {c.tournament.name} (pk={c.tournament_id}) \u2014 "
        f"winner: {c.winner.username}, was {c.status}, expired {c.expires_at:%Y-%m-%d}"
        for c in to_expire
    )
    try:
        mail_admins(
            subject=f"[AGL] {len(to_expire)} prize claim(s) expired",
            message=f"The following prize claims have been marked EXPIRED:\n\n{lines}",
            fail_silently=True,
        )
    except Exception:
        log.exception("Failed to send prize-expiry admin notification")

    log.warning("Expired %d prize claim(s):\n%s", len(to_expire), lines)
    return f"Expired {len(to_expire)} claim(s)."


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Registration confirmation email with T&C PDF
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@shared_task(bind=True, max_retries=2, default_retry_delay=30)
def send_registration_confirmation(self, tournament_id: int, user_id: int, ai_thinking_seconds: int) -> dict:
    """Send a registration confirmation email with the T&C as a PDF attachment.

    Called immediately after a user successfully joins a money tournament.
    Retries up to 2 times on transient email failures (30s delay).

    Returns a dict with keys: ok (bool), error (str or None).
    """
    import io
    from django.contrib.auth import get_user_model
    from django.core.mail import EmailMessage
    from django.conf import settings as dj_settings
    from apps.tournaments.models import Tournament

    User = get_user_model()

    try:
        tournament = Tournament.objects.get(pk=tournament_id)
        user = User.objects.get(pk=user_id)
    except Exception as exc:
        log.error(
            "send_registration_confirmation: could not load tournament=%s user=%s: %s",
            tournament_id, user_id, exc,
        )
        return {"ok": False, "error": str(exc)}

    recipient = user.email
    if not recipient:
        log.warning(
            "send_registration_confirmation: user=%s has no email — skipping",
            user.username,
        )
        return {"ok": False, "error": "no email address"}

    # ── Build PDF ──────────────────────────────────────────────────
    try:
        pdf_bytes = _build_tc_pdf(tournament, user, ai_thinking_seconds)
    except Exception:
        log.exception(
            "send_registration_confirmation: PDF generation failed for "
            "tournament=%s user=%s", tournament_id, user_id,
        )
        raise

    # ── Compose email ──────────────────────────────────────────────
    subject = f"Registration confirmed — {tournament.name}"
    body = (
        f"Hi {user.username},\n\n"
        f"You are now registered for {tournament.name}.\n\n"
        f"Tournament details:\n"
        f"  Name    : {tournament.name}\n"
    )
    if getattr(tournament, "start_time", None):
        body += f"  Starts  : {tournament.start_time.strftime('%Y-%m-%d %H:%M UTC')}\n"
    if getattr(tournament, "prize_amount", None):
        body += (
            f"  Prize   : {tournament.prize_amount} "
            f"{getattr(tournament, 'prize_currency', 'NIS')}\n"
        )
    body += (
        f"\n"
        f"The full Terms & Conditions are attached as a PDF for your records.\n\n"
        f"Good luck!\n"
        f"— Artificial Gladiator League"
    )

    try:
        email = EmailMessage(
            subject=subject,
            body=body,
            from_email=dj_settings.DEFAULT_FROM_EMAIL,
            to=[recipient],
        )
        email.attach(
            filename=f"AGL_T&C_Tournament_{tournament.pk}.pdf",
            content=pdf_bytes,
            mimetype="application/pdf",
        )
        email.send(fail_silently=False)
        log.info(
            "send_registration_confirmation: sent to user=%s tournament=%s",
            user.username, tournament_id,
        )
        return {"ok": True, "error": None}
    except Exception:
        log.exception(
            "send_registration_confirmation: email send failed for "
            "user=%s tournament=%s", user.username, tournament_id,
        )
        raise


def _build_tc_pdf(tournament, user, ai_thinking_seconds) -> bytes:
    """Generate a PDF of the T&C for *tournament* and return raw bytes.

    Uses reportlab. With a terms record (the one the participant accepted, else the
    tournament's) the text comes from that record; otherwise the built-in Gauntlet
    text below is used unchanged.
    """
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, HRFlowable
    from reportlab.lib import colors
    import io
    from xml.sax.saxutils import escape

    from apps.tournaments.terms import accepted_terms
    from apps.tournaments.terms_pdf import pdf_safe_markup, pdf_safe_text, terms_pdf_blocks

    terms = accepted_terms(tournament, user)
    # Helvetica has no Devanagari/Hebrew glyphs: such names print as a placeholder, not black squares.
    tournament_label = escape(pdf_safe_text(tournament.name, f"Tournament #{tournament.pk}"))
    participant_label = escape(pdf_safe_text(user.username, f"Account #{user.pk}"))

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        rightMargin=2 * cm,
        leftMargin=2 * cm,
        topMargin=2 * cm,
        bottomMargin=2 * cm,
        title=f"AGL Terms & Conditions — {pdf_safe_text(tournament.name, f'Tournament #{tournament.pk}')}",
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "AglTitle",
        parent=styles["Title"],
        fontSize=16,
        spaceAfter=12,
    )
    heading_style = ParagraphStyle(
        "AglHeading",
        parent=styles["Heading2"],
        fontSize=12,
        spaceBefore=10,
        spaceAfter=4,
    )
    body_style = styles["BodyText"]
    body_style.fontSize = 10
    body_style.leading = 14

    sub_style = ParagraphStyle(
        "AglSub", parent=body_style, leftIndent=16,
    )

    story = []

    if terms is None:
        title_text = "The Gladiator Gauntlet &mdash; Terms &amp; Conditions"
    else:
        title_text = f"{escape(pdf_safe_text(terms.title, 'Tournament'))} &mdash; Terms &amp; Conditions"
    story.append(Paragraph(title_text, title_style))
    story.append(Paragraph(f"Tournament: {tournament_label}", body_style))
    if terms is not None:
        story.append(Paragraph(f"Version: {escape(pdf_safe_text(terms.version, '?'))}", body_style))
    story.append(Spacer(1, 0.3 * cm))
    story.append(HRFlowable(width="100%", thickness=0.5, color=colors.grey))
    story.append(Spacer(1, 0.3 * cm))

    if getattr(tournament, "prize_amount", None) and (terms is None or terms.has_prize):
        prize_line = (
            f"<b>Prize:</b> {tournament.prize_amount} "
            f"{getattr(tournament, 'prize_currency', 'NIS')} &mdash; "
            "awarded to the tournament champion, subject to the terms below."
        )
        story.append(Paragraph(prize_line, body_style))
        story.append(Spacer(1, 0.3 * cm))

    if terms is None:
        story.append(Paragraph(
            "<b>Organizer:</b> Artificial Gladiator League (AGL), Rishon LeZion, Israel",
            body_style,
        ))
        story.append(Spacer(1, 0.2 * cm))

    # Each block: ("h", heading) | ("p", body paragraph) | ("s", indented sub-clause)
    blocks = [
        ("h", "Key Points (Summary)"),
        ("p", "&bull; The Gladiator Gauntlet is a <b>weekly, Swiss-format AG tournament</b> "
              "(chess and/or breakthrough) &mdash; no elimination, everyone plays every round."),
        ("p", "&bull; <b>Eligibility:</b> you must be at least <b>18 years old</b> and a "
              "<b>resident of Israel</b> with a valid AGL account."),
        ("p", "&bull; <b>Prizes:</b> 1st place 100 NIS, 2nd place 50 NIS, 3rd place 25 NIS, "
              "paid in NIS, subject to tax and identity/payment information requirements."),
        ("p", "&bull; <b>Zero tolerance for cheating</b> &mdash; including changing your model's "
              "repository mid-tournament &mdash; results in immediate disqualification and "
              "forfeiture of prizes."),
        ("p", "&bull; AGL may cancel, postpone, or adjust the schedule with reasonable notice."),
        ("p", "&bull; Disputes are governed by <b>Israeli law</b>, under the exclusive "
              "jurisdiction of the <b>courts of Rishon LeZion</b>."),

        ("h", "1. Definitions"),
        ("p", "1.1 <b>\"AGL\" / \"we\"</b> means The Gladiator Gauntlet tournament operator, "
              "based in Rishon LeZion, Israel."),
        ("p", "1.2 <b>\"Participant\" / \"you\"</b> means any individual who registers for "
              "and/or competes in The Gladiator Gauntlet."),
        ("p", "1.3 <b>\"Tournament\"</b> means a single weekly instance of The Gladiator Gauntlet."),
        ("p", "1.4 <b>\"AG Champion\"</b> means The Artificial Gladiator champion, and its "
              "associated repository, that a participant submits to compete on their behalf."),
        ("p", "1.5 <b>\"Swiss System\"</b> means a multi-round tournament format in which no "
              "participant is eliminated; each round, participants are paired against others "
              "with a similar running score, and final standings are determined by cumulative "
              "score (and tiebreakers) after all rounds are complete."),
        ("p", "1.6 <b>\"Platform\"</b> means the AGL website and associated services through "
              "which the Tournament is operated."),

        ("h", "2. Eligibility &amp; Registration"),
        ("p", "2.1 To participate in The Gladiator Gauntlet, you must:"),
        ("s", "a. Be at least <b>18 years of age</b> at the time of registration;"),
        ("s", "b. Be a <b>resident of the State of Israel</b>;"),
        ("s", "c. Hold a valid, active AGL account in good standing; and"),
        ("s", "d. Agree to comply with these T&amp;C and all other applicable AGL platform "
              "terms and policies."),
        ("p", "2.2 AGL may request information reasonably necessary to verify your identity, "
              "age, or residency eligibility, and may suspend or deny entry pending such verification."),
        ("p", "2.3 AGL reserves the right, at its reasonable discretion, to refuse or revoke "
              "registration for any Participant who does not meet the eligibility criteria in "
              "this Section 2, or who has previously violated these T&amp;C."),
        ("p", "2.4 Registration for a given weekly Tournament is subject to the entry window, "
              "capacity limits, and any other requirements published on the Tournament page."),

        ("h", "3. Tournament Format &amp; Rules"),
        ("p", "3.1 <b>Format.</b> The Gladiator Gauntlet is run under the <b>Swiss system</b>. "
              "Participants are not eliminated after a loss; instead, each round they are paired "
              "against opponents with a comparable score, and final rankings are determined by "
              "total score across all rounds, with tiebreakers applied as needed to resolve ties."),
        ("p", "3.2 <b>Game type.</b> Matches are played by AG models submitted by Participants, "
              "in chess and/or breakthrough, as specified on the Tournament page for that week."),
        ("p", "3.3 <b>Time control.</b> Each match is played under the time control specified on "
              "the Tournament page for that week's Tournament."),
        ("p", "3.4 <b>Pairings and scoring.</b> Round pairings, scoring, and standings are "
              "generated and maintained by AGL's tournament system. AGL's determination of "
              "pairings, results, and final standings is final, save for manifest error or a "
              "successful dispute under Section 8."),
        ("p", "3.5 <b>Model conduct during matches.</b> Your AG Champion must compete as "
              "submitted at the time your Tournament registration is finalized. See Section 7 "
              "for restrictions on changes during an active Tournament."),
        ("p", "3.6 <b>Time per move.</b> Before joining a Tournament, the Participant selects a "
              "target \"time per move\" (AI thinking time) setting for their AG Champion, as "
              "offered on the registration page. This setting reflects a target pace only; actual "
              "response time per move may vary depending on how the opposing Participant's model "
              "is hosted, and AGL does not guarantee that any match will complete within a "
              "specific duration. AGL may apply a reasonable maximum time limit per move or per "
              "match, at its discretion, to ensure Tournament matches complete in a timely manner."),

        ("h", "4. Schedule &amp; Changes"),
        ("p", "4.1 The Gladiator Gauntlet is held <b>once per week</b>."),
        ("p", "4.2 AGL may adjust the day, time, or duration of a given week's Tournament, "
              "provided that reasonable notice is given to registered Participants."),
        ("p", "4.3 AGL reserves the right to cancel or postpone any Tournament due to technical "
              "issues, an insufficient number of participants, or any other reasonable operational "
              "cause. In such cases, AGL will make reasonable efforts to notify affected "
              "Participants and, where applicable, reschedule the Tournament or address any prize "
              "implications."),
        ("p", "4.4 AGL reserves the right, at its sole discretion, to increase the prize amounts "
              "specified in Section 5 for a given Tournament &mdash; for example, where the number "
              "of registered Participants is lower than expected &mdash; without any obligation to "
              "do so and without this establishing any expectation of increased prizes for future "
              "Tournaments."),

        ("h", "5. Prizes &amp; Payment"),
        ("p", "5.1 <b>Prize amounts</b> for each weekly Gladiator Gauntlet Tournament are as "
              "follows, unless otherwise stated on the Tournament page:"),
        ("s", "&bull; <b>1st place:</b> 100 NIS"),
        ("s", "&bull; <b>2nd place:</b> 50 NIS"),
        ("s", "&bull; <b>3rd place:</b> 25 NIS"),
        ("p", "5.2 Prizes are paid in New Israeli Shekels (NIS), via a payment method specified "
              "by AGL (which may include, for example, bank transfer or PayPal)."),
        ("p", "5.3 To receive a prize, a winning Participant may be required to provide additional "
              "information and to complete any identity or eligibility verification requested by "
              "AGL. This may include, without limitation, providing a PayPal email address, "
              "participating in a verification call via phone or WhatsApp, and/or providing a copy "
              "of the Participant's Israeli identity card (Teudat Zehut) together with its address "
              "appendix (Sefach), to confirm identity, age, and Israeli residency."),
        ("p", "5.4 Prizes are subject to any applicable taxes, withholdings, or other legal "
              "requirements under Israeli law. Each Participant is solely responsible for any tax "
              "obligations arising from a prize they receive."),
        ("p", "5.5 A Participant who is disqualified under Section 8, or who is later found "
              "ineligible under Section 2, forfeits any right to a prize for the relevant "
              "Tournament, and AGL may reallocate or withhold the prize accordingly."),
        ("p", "5.6 Unclaimed prizes may be forfeited if the winning Participant fails to provide "
              "required payment or verification information within a reasonable period specified "
              "by AGL."),

        ("h", "6. Code of Conduct &amp; Fair Play"),
        ("p", "6.1 All Participants must treat every other Participant, AGL staff, and any other "
              "person with respect at all times."),
        ("p", "6.2 Harassment, discrimination, hate speech, and abusive behavior of any kind are "
              "strictly prohibited, whether directed at another Participant, AGL, or any third party."),
        ("p", "6.3 There is no place on the Platform for violence, threats of violence, or "
              "incitement to violence of any kind."),
        ("p", "6.4 Cheating of any kind is strictly prohibited. Cheating includes, without "
              "limitation, the conduct described in Section 7."),
        ("p", "6.5 Violation of this Section 6 may result in disqualification, suspension, or "
              "termination of a Participant's account, in accordance with Section 8."),

        ("h", "7. Anti-Cheating &amp; Integrity"),
        ("p", "7.1 <b>Repository changes during a Tournament.</b> Changing your AG Champion's "
              "Model's repository, or the contents thereof, at any point during an active "
              "Tournament is considered cheating and will result in <b>immediate "
              "disqualification</b> from that Tournament."),
        ("p", "7.2 Without limiting Section 7.1, AGL may also disqualify a Participant for:"),
        ("s", "a. Manipulating a Model, its repository, or its inference endpoint during a Tournament;"),
        ("s", "b. Exploiting bugs, defects, or vulnerabilities in the Platform to gain an unfair "
              "advantage; or"),
        ("s", "c. Any other violation of this Section 7, Section 6 (Code of Conduct), or these "
              "T&amp;C generally."),
        ("p", "7.3 AGL may use automated or manual integrity checks to monitor compliance with "
              "this Section 7. Participants agree to cooperate with any reasonable request from "
              "AGL related to such checks."),
        ("p", "7.4 <b>Repository changes in proximity to a Tournament.</b> Changing, modifying, "
              "or replacing the Model's repository, or any contents thereof, during the period "
              "immediately preceding the scheduled start time of a Tournament for which the "
              "Participant is registered, shall likewise be deemed cheating for purposes of this "
              "Section 7, and shall result in the immediate disqualification of the Participant "
              "from that Tournament, irrespective of whether such change is detected prior to, "
              "during, or following the Tournament."),

        ("h", "8. Disqualification &amp; Sanctions"),
        ("p", "8.1 AGL may disqualify a Participant from a Tournament, at AGL's reasonable "
              "discretion, for any violation of Section 6 (Code of Conduct) or Section 7 "
              "(Anti-Cheating &amp; Integrity), or of these T&amp;C more generally."),
        ("p", "8.2 A disqualified Participant forfeits all prize eligibility for the Tournament "
              "in which the disqualification occurs."),
        ("p", "8.3 AGL may, in addition to disqualification from a specific Tournament, suspend "
              "or terminate a Participant's AGL account for repeated or serious violations."),
        ("p", "8.4 A Participant who believes they were disqualified or sanctioned in error may "
              "raise the matter with AGL through the contact channel in Section 13. AGL will "
              "review such disputes in good faith, but its determination following review shall "
              "be final."),

        ("h", "9. Data Protection &amp; Email Usage"),
        ("p", "9.1 AGL will collect and store your email address and will use it only for the "
              "following purposes:"),
        ("s", "a. Account registration and authentication on the AGL Platform;"),
        ("s", "b. Password reset and account recovery;"),
        ("s", "c. Communications related to your Tournament participation, including "
              "notifications and results; and"),
        ("s", "d. Processing and paying Tournament prizes."),
        ("p", "9.2 AGL will not sell Participants' email addresses to third parties."),
        ("p", "9.3 AGL may process other personal data reasonably necessary to operate the "
              "Platform and to comply with applicable law, including data protection law "
              "applicable in Israel."),
        ("p", "9.4 Participants may contact AGL using the details in Section 13 with questions "
              "or requests regarding their personal data."),

        ("h", "10. Limitation of Liability"),
        ("p", "10.1 The Platform and Tournament are provided on an \"as is\" and \"as available\" "
              "basis. AGL does not guarantee uninterrupted or error-free operation of the "
              "Platform or any Tournament."),
        ("p", "10.2 To the maximum extent permitted by applicable Israeli law, AGL shall not be "
              "liable for any indirect, incidental, or consequential damages arising from a "
              "Participant's use of the Platform or participation in a Tournament, including "
              "damages arising from technical failures, cancellations, or postponements under "
              "Section 4."),
        ("p", "10.3 Nothing in this Section 10 excludes or limits any liability that cannot "
              "lawfully be excluded or limited under applicable Israeli law."),

        ("h", "11. Modifications to These Terms"),
        ("p", "11.1 AGL may update or amend these T&amp;C from time to time. Material changes "
              "will be communicated to Participants by a reasonable method, such as posting an "
              "updated version on the Platform or notifying registered Participants by email."),
        ("p", "11.2 Continued participation in the Gladiator Gauntlet following the effective "
              "date of any updated T&amp;C constitutes acceptance of the updated terms."),

        ("h", "12. Governing Law &amp; Jurisdiction"),
        ("p", "12.1 These T&amp;C, and any dispute arising out of or in connection with the "
              "Gladiator Gauntlet or these T&amp;C, shall be governed by the laws of the State "
              "of Israel, without regard to its conflict-of-laws principles."),
        ("p", "12.2 The competent courts of Rishon LeZion, Israel, shall have exclusive "
              "jurisdiction over any such dispute."),
        ("p", "12.3 These T&amp;C are drafted in English. Should a Hebrew translation be "
              "provided for convenience, the English version shall prevail in the event of any "
              "conflict or inconsistency."),

        ("h", "13. Contact Information"),
        ("p", "For questions about these T&amp;C, the Gladiator Gauntlet, prizes, or a dispute "
              "regarding disqualification, please contact AGLadiator through the contact details "
              "published on the Platform."),
    ]

    if terms is not None:
        blocks = [(kind, pdf_safe_markup(text)) for kind, text in terms_pdf_blocks(terms, tournament)]

    for kind, text in blocks:
        if kind == "h":
            story.append(Paragraph(text, heading_style))
        elif kind == "s":
            story.append(Paragraph(text, sub_style))
        else:
            story.append(Paragraph(text, body_style))
        story.append(Spacer(1, 0.12 * cm))

    story.append(Spacer(1, 0.2 * cm))
    story.append(HRFlowable(width="100%", thickness=0.5, color=colors.grey))
    story.append(Spacer(1, 0.3 * cm))
    story.append(Paragraph(
        f"<b>AG Champion thinking time:</b> {ai_thinking_seconds} seconds per move",
        body_style,
    ))
    story.append(Paragraph(
        f"Participant: {participant_label} | Accepted at registration for {tournament_label}.",
        body_style,
    ))

    doc.build(story)
    return buf.getvalue()



