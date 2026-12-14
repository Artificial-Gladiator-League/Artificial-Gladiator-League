"""Pages for "My skill files": upload, download, preview, delete, and choosing the AI.

The files are STORED AND SHOWN ONLY. Nothing here executes, imports, unpacks or forwards them to the game
engine. Every view checks that the signed-in person owns the file (anyone else gets a plain 404), and only
real accounts can use any of it (guests are blocked).
"""
from __future__ import annotations

import hashlib
import logging
import zipfile
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from . import skill_files as cfg
from .guests import rate_allowed, registered_required
from .models import CustomUser, UserSkillFile

log = logging.getLogger(__name__)

TAB_URL = "{}?tab=skill-files"
TOO_FAST = "You have uploaded a lot of files. Wait a few minutes, then try again."


def _tab_url() -> str:
    return TAB_URL.format(reverse("users:profile"))


def _fail(request, message: str, status: int = 400):
    """Show one plain error page with a way back. Used for every refused upload."""
    return render(request, "users/skill_file_error.html", {"message": message, "back_url": _tab_url()}, status=status)


def _kind_of(extension: str) -> str:
    return {".md": "skill_md", ".zip": "zip"}.get(extension, "text")


@login_required
@registered_required
@require_POST
def skill_file_upload(request):
    user = request.user
    if not rate_allowed("skill-file-upload", f"user:{user.pk}", cfg.rate_limit("skill_file_upload")):
        return _fail(request, TOO_FAST, 429)

    # Refuse a huge request before Django reads any of it.
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        declared = 0
    if declared > cfg.MAX_FILE_BYTES + cfg.UPLOAD_OVERHEAD_BYTES:
        return _fail(request, f"That file is too large. Each file can be at most {cfg.max_size_label()}.", 413)

    upload = request.FILES.get("file")
    if upload is None:
        return _fail(request, "Choose a file to upload. It can be a SKILL.md file or a zip of the skill folder.")
    if upload.size > cfg.MAX_FILE_BYTES:
        return _fail(request, f"That file is too large. Each file can be at most {cfg.max_size_label()}.", 413)

    full_message = f"You already have {cfg.MAX_FILES_PER_USER} files. Delete one to add another."
    if user.skill_files.count() >= cfg.MAX_FILES_PER_USER:
        return _fail(request, full_message)

    name = cfg.sanitize_filename(upload.name)
    data = upload.read(cfg.MAX_FILE_BYTES + 1)
    try:
        result = cfg.inspect_upload(name, data)
    except cfg.SkillFileError as exc:
        return _fail(request, exc.message)

    with transaction.atomic():
        # Lock the user's row so two quick uploads cannot both slip under the limit.
        CustomUser.objects.select_for_update().get(pk=user.pk)
        if user.skill_files.count() >= cfg.MAX_FILES_PER_USER:
            return _fail(request, full_message)
        record = UserSkillFile(
            user=user, original_name=name, kind=_kind_of(cfg.extension_of(name)), size=len(data),
            sha256=hashlib.sha256(data).hexdigest(), skill_name=result.skill_name, description=result.description,
            warnings=result.warnings, ai_provider=user.ai_provider,
        )
        record.file.save(name, ContentFile(data), save=False)
        try:
            record.save()
        except Exception:
            record.file.storage.delete(record.file.name)
            raise
    messages.success(request, f"Uploaded {name}.")
    for warning in result.warnings:
        messages.warning(request, f"{name}: {warning}")
    return redirect(_tab_url())


def _owned(request, pk) -> UserSkillFile:
    """The file if it belongs to the signed-in person; anyone else gets a 404 that reveals nothing."""
    return get_object_or_404(UserSkillFile, pk=pk, user=request.user)


@login_required
@registered_required
@require_GET
def skill_file_download(request, pk):
    record = _owned(request, pk)
    try:
        handle = record.file.open("rb")
    except (FileNotFoundError, ValueError):
        raise Http404
    response = FileResponse(handle, as_attachment=True, filename=record.original_name,
                            content_type="application/octet-stream")
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@registered_required
@require_POST
def skill_file_delete(request, pk):
    record = _owned(request, pk)
    name = record.original_name
    record.delete()
    messages.success(request, f"Deleted {name}.")
    return redirect(_tab_url())


def _preview_text(record: UserSkillFile) -> tuple[str, list[str]]:
    """Plain text of the file (SKILL.md for a zip) and, for a zip, its file list. Read in memory only."""
    try:
        with record.file.open("rb") as handle:
            data = handle.read(cfg.MAX_FILE_BYTES + 1)
    except (FileNotFoundError, ValueError):
        raise Http404
    if record.kind != "zip":
        return data[: cfg.PREVIEW_MAX_CHARS * 4].decode("utf-8", errors="replace")[: cfg.PREVIEW_MAX_CHARS], []
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            files = [i for i in archive.infolist() if not i.is_dir()]
            names = sorted(i.filename for i in files)
            skill = next((i for i in files if i.filename.replace("\\", "/").split("/")[-1] == cfg.SKILL_FILE_NAME), None)
            text = archive.open(skill).read(cfg.SKILL_MD_MAX_BYTES + 1).decode("utf-8", errors="replace") if skill else ""
    except zipfile.BadZipFile:
        return "", []
    return text[: cfg.PREVIEW_MAX_CHARS], names


@login_required
@registered_required
@require_GET
def skill_file_preview(request, pk):
    record = _owned(request, pk)
    text, entries = _preview_text(record)
    response = render(request, "users/skill_file_preview.html", {
        "record": record, "text": text, "entries": entries, "truncated": len(text) >= cfg.PREVIEW_MAX_CHARS,
        "back_url": _tab_url(),
    })
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
@registered_required
@require_POST
def save_ai_provider(request):
    choice = request.POST.get("ai_provider", "")
    if choice not in CustomUser.AiProvider.values:
        messages.error(request, "Choose Claude, ChatGPT or Perplexity.")
    else:
        request.user.ai_provider = choice
        request.user.save(update_fields=["ai_provider"])
        messages.success(request, f"Your AI is now {CustomUser.AiProvider(choice).label}.")
    return redirect(_tab_url())
