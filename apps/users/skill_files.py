"""Skill files: what a user may upload, and how an upload is checked.

Every limit and every list lives at the top of this file so it can be changed in one place.
The Agent Skills format is shared by Claude, ChatGPT and Perplexity, so ONE validator serves all three.

These files are STORED AND SHOWN ONLY. Nothing in them is ever executed, imported, extracted to disk or
sent to the game engine. A zip is inspected in memory with ``zipfile`` and never unpacked.

Agent Skills specification used for SKILL.md (https://agentskills.io/specification):
  name         required, 1-64 characters, lowercase letters, digits and single hyphens,
               not starting or ending with a hyphen (it should match the skill folder name)
  description  required, 1-1024 characters
  anything else (license, compatibility, metadata, allowed-tools ...) is optional: a problem there is
  only a warning.
"""
from __future__ import annotations

import posixpath
import re
import stat
import zipfile
from dataclasses import dataclass, field
from io import BytesIO

from django.conf import settings

# ── Limits ───────────────────────────────────────────────────────────────────────────────────────
MAX_FILES_PER_USER = 5
MAX_FILE_BYTES = 1_048_576          # 1 MB; DATA_UPLOAD_MAX_MEMORY_SIZE and FILE_UPLOAD_MAX_MEMORY_SIZE match
UPLOAD_OVERHEAD_BYTES = 65_536      # room for the form fields around the file in one request
RATE_LIMITS = {"skill_file_upload": "20/h"}   # can be overridden with settings.SKILL_FILE_RATE_LIMITS

ZIP_MAX_ENTRIES = 50
ZIP_MAX_TOTAL_BYTES = 5 * 1024 * 1024        # all entries together, uncompressed
ZIP_MAX_RATIO = 100                          # uncompressed / compressed, per entry and for the whole archive
ZIP_MAX_PATH_LENGTH = 255
SKILL_MD_MAX_BYTES = MAX_FILE_BYTES          # SKILL.md inside a zip may not be larger than an upload
PREVIEW_MAX_CHARS = 20_000

# ── What may be uploaded ─────────────────────────────────────────────────────────────────────────
ALLOWED_EXTENSIONS = (".md", ".zip", ".txt")
SKILL_FILE_NAME = "SKILL.md"
IGNORED_ZIP_PREFIXES = ("__MACOSX/",)        # folders that macOS adds to a zip

# Inside a skill folder: text scripts are allowed (real skills have scripts/ folders and nothing is ever run);
# compiled or binary programs are not.
ALLOWED_SCRIPT_EXTENSIONS = (".py", ".sh", ".js")
BLOCKED_EXTENSIONS = (".exe", ".dll", ".so", ".dylib", ".msi", ".bat", ".cmd", ".apk", ".jar", ".dmg")
BLOCKED_MAGIC = (b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
                 b"\xca\xfe\xba\xbe")        # ELF and Mach-O programs, whatever they are called
NESTED_ARCHIVE_EXTENSIONS = (".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".skill")
NESTED_ARCHIVE_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"\x1f\x8b", b"7z\xbc\xaf\x27\x1c", b"Rar!", b"BZh")

# ── SKILL.md rules ───────────────────────────────────────────────────────────────────────────────
SKILL_NAME_MAX = 64
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DESCRIPTION_MAX = 1024
COMPATIBILITY_MAX = 500


def max_size_label() -> str:
    return f"{MAX_FILE_BYTES // (1024 * 1024)} MB" if MAX_FILE_BYTES >= 1024 * 1024 else f"{MAX_FILE_BYTES // 1024} KB"


def rate_limit(action: str = "skill_file_upload") -> str:
    limits = dict(RATE_LIMITS)
    limits.update(getattr(settings, "SKILL_FILE_RATE_LIMITS", {}) or {})
    return limits[action]


# ── Help text: how to get a skill file from each AI ──────────────────────────────────────────────
# Keep it generic: menu names change, so none are named. A new AI needs one entry here and one choice in
# ``CustomUser.AiProvider``.
AI_HELP = {
    "claude": {
        "label": "Claude",
        "steps": [
            "Ask Claude to write your skill in the Agent Skills format: one SKILL.md file that starts with a "
            "block between two --- lines holding a name and a description.",
            "Ask Claude to give you the skill as a downloadable SKILL.md file, or as a zip of the skill folder "
            "if it has more than one file.",
            "If Claude only shows the text, copy it into a plain text editor and save it as SKILL.md.",
            "Upload that file here.",
        ],
    },
    "chatgpt": {
        "label": "ChatGPT",
        "steps": [
            "Ask ChatGPT to write your skill in the Agent Skills format: one SKILL.md file that starts with a "
            "block between two --- lines holding a name and a description.",
            "Ask ChatGPT to give you a download link for the file, or for a zip of the skill folder if it has "
            "more than one file.",
            "If you only get text, copy it into a plain text editor and save it as SKILL.md.",
            "Upload that file here.",
        ],
    },
    "perplexity": {
        "label": "Perplexity",
        "steps": [
            "Ask Perplexity to write your skill in the Agent Skills format: one SKILL.md file that starts with a "
            "block between two --- lines holding a name and a description.",
            "Perplexity usually answers with text. Copy the whole answer into a plain text editor and save it "
            "as SKILL.md.",
            "If your skill has several files, put them in one folder next to SKILL.md and zip the folder.",
            "Upload that file here.",
        ],
    },
}


def help_for(provider: str) -> dict:
    return AI_HELP.get(provider) or {"label": "", "steps": []}


def guide_context() -> dict:
    """What the How it works and How to register pages show: the limits and the help for each AI.

    Read from this one config, so the pages never go out of date when a limit changes.
    """
    from apps.skills import conf as skills_conf
    from apps.users.models import CustomUser

    return {
        "skill_limits": {"max_files": MAX_FILES_PER_USER, "max_size": max_size_label(), "zip_entries": ZIP_MAX_ENTRIES,
                         "zip_total_mb": ZIP_MAX_TOTAL_BYTES // (1024 * 1024),
                         "name_min": skills_conf.NAME_MIN, "name_max": skills_conf.NAME_MAX},
        "ai_help": [{"label": label, **help_for(value)} for value, label in CustomUser.AiProvider.choices],
    }


# ── Errors and results ───────────────────────────────────────────────────────────────────────────
class SkillFileError(Exception):
    """A problem the user can fix. The message is plain English."""

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


@dataclass
class Inspection:
    kind: str                                  # "skill_md", "zip" or "text"
    skill_name: str = ""
    description: str = ""
    warnings: list[str] = field(default_factory=list)
    entries: list[str] = field(default_factory=list)   # zip only: the file paths, for display


KIND_LABELS = {"skill_md": "SKILL.md", "zip": "Skill folder (zip)", "text": "Text"}


# ── File names ───────────────────────────────────────────────────────────────────────────────────
def sanitize_filename(name: str, default: str = "skill-file") -> str:
    """A safe display and download name: no folders, no control characters, only simple characters."""
    base = re.split(r"[\\/]", name or "")[-1]
    base = "".join(ch for ch in base if ch.isprintable())
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    stem = re.sub(r"[^\w\- ]", "_", stem, flags=re.UNICODE).strip(" ._") or default
    ext = re.sub(r"[^A-Za-z0-9]", "", ext).lower()
    return f"{stem[:100]}.{ext}" if ext else stem[:100]


def extension_of(name: str) -> str:
    return posixpath.splitext((name or "").lower())[1]


# ── SKILL.md frontmatter ─────────────────────────────────────────────────────────────────────────
_KEY_LINE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.-]*)\s*:(?:\s+(.*))?$")


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        return inner.replace("''", "'") if value[0] == "'" else inner.replace('\\"', '"').replace("\\\\", "\\")
    return re.sub(r"\s+#.*$", "", value)   # an unquoted value ends at a comment


def parse_frontmatter(text: str) -> tuple[dict, str, list[str]]:
    """Read the ``---`` block at the top of a SKILL.md. Returns (fields, body, warnings).

    A small reader on purpose: it never builds objects from the file (so there is nothing to execute)
    and it understands what skills really use: plain and quoted values, ``|`` and ``>`` blocks, and
    values that continue on indented lines. Nested values (such as ``metadata:``) are kept as text.
    Raises SkillFileError when the block is missing or unclosed.
    """
    text = text.lstrip("\ufeff")
    lines = text.split("\n")
    if not lines or lines[0].rstrip("\r").rstrip() != "---":
        raise SkillFileError(
            "SKILL.md must start with a block between two --- lines that holds a name and a description. "
            "Add one at the very top of the file.")
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r").rstrip() in ("---", "...")), None)
    if end is None:
        raise SkillFileError("The block at the top of SKILL.md never closes. Add a second --- line after it.")

    fields: dict[str, str] = {}
    warnings: list[str] = []
    block = [ln.rstrip("\r") for ln in lines[1:end]]
    i = 0
    while i < len(block):
        line = block[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _KEY_LINE.match(line) if not line[0].isspace() else None
        if not match:
            warnings.append(f'Could not read this line at the top of SKILL.md and ignored it: "{line.strip()[:60]}".')
            continue
        key, raw = match.group(1), (match.group(2) or "").strip()
        following = []
        while i < len(block) and (not block[i].strip() or block[i][0].isspace()):
            following.append(block[i].strip())
            i += 1
        while following and not following[-1]:
            following.pop()
        if raw[:1] in ("|", ">"):
            joiner = "\n" if raw[0] == "|" else " "
            value = joiner.join(part for part in following if part or raw[0] == "|").strip()
        elif raw == "":
            value = "\n".join(following).strip()
        else:
            value = " ".join([_unquote(raw)] + [part for part in following if part]).strip()
        if key in fields:
            warnings.append(f'"{key}" appears twice at the top of SKILL.md. The first one is used.')
            continue
        fields[key] = value
    return fields, "\n".join(lines[end + 1:]), warnings


def inspect_skill_md(text: str, *, folder: str | None = None) -> Inspection:
    """Check one SKILL.md. ``folder`` is the name of the folder it came from (zip), when there is one."""
    fields, body, warnings = parse_frontmatter(text)
    name = fields.get("name", "").strip()
    description = fields.get("description", "").strip()
    if not name:
        raise SkillFileError('SKILL.md needs a "name" line in the block at the top, for example: name: my-skill')
    if len(name) > SKILL_NAME_MAX or not SKILL_NAME_RE.match(name):
        raise SkillFileError(
            f'The skill name "{name[:70]}" is not allowed. Use 1 to {SKILL_NAME_MAX} lowercase letters, numbers '
            "and single hyphens, and do not start or end with a hyphen. Example: my-skill")
    if not description:
        raise SkillFileError(
            'SKILL.md needs a "description" line in the block at the top that says what the skill does and when to use it.')
    if len(description) > DESCRIPTION_MAX:
        raise SkillFileError(f"The description is {len(description)} characters. Shorten it to {DESCRIPTION_MAX} or fewer.")
    if folder and folder != name:
        warnings.append(f'The skill name "{name}" is different from its folder "{folder}". '
                        "Some tools expect them to match.")
    if len(fields.get("compatibility", "")) > COMPATIBILITY_MAX:
        warnings.append(f'"compatibility" is longer than {COMPATIBILITY_MAX} characters.')
    if not body.strip():
        warnings.append("SKILL.md has no instructions below the top block yet.")
    return Inspection(kind="skill_md", skill_name=name, description=description, warnings=warnings)


# ── Plain files ──────────────────────────────────────────────────────────────────────────────────
def decode_text(data: bytes, what: str = "That file") -> str:
    if b"\x00" in data:
        raise SkillFileError(f"{what} is not a plain text file. Save it as plain text and try again.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SkillFileError(f"{what} is not plain UTF-8 text. Save it as plain text (UTF-8) and try again.") from None


# ── Zip ──────────────────────────────────────────────────────────────────────────────────────────
def _bad_path(name: str) -> str | None:
    if "\x00" in name or any(ord(ch) < 32 for ch in name):
        return "has unreadable characters in a file name"
    unified = name.replace("\\", "/")
    if unified.startswith("/") or re.match(r"^[A-Za-z]:", unified):
        return "has a file with an absolute path"
    if ".." in unified.split("/"):
        return 'has a file path that contains ".."'
    if len(unified) > ZIP_MAX_PATH_LENGTH:
        return "has a file path that is too long"
    return None


def inspect_zip(data: bytes) -> Inspection:
    """Look inside a zip without extracting anything. Raises SkillFileError for anything unsafe."""
    try:
        archive = zipfile.ZipFile(BytesIO(data))
    except (zipfile.BadZipFile, ValueError, OSError):
        raise SkillFileError("That file is not a valid zip. Zip the skill folder again and try again.") from None
    with archive:
        infos = archive.infolist()
        if len(infos) > ZIP_MAX_ENTRIES:
            raise SkillFileError(f"The zip has {len(infos)} files. A skill zip can have at most {ZIP_MAX_ENTRIES}.")
        seen, files, total = set(), [], 0
        for info in infos:
            name = info.filename
            problem = _bad_path(name)
            if problem:
                raise SkillFileError(f"The zip {problem}. Zip the skill folder again with normal relative paths.")
            if name in seen:
                raise SkillFileError("The zip lists the same file twice. Zip the skill folder again.")
            seen.add(name)
            mode = info.external_attr >> 16
            if mode and stat.S_ISLNK(mode):
                raise SkillFileError("The zip contains a symbolic link, which is not allowed. Replace it with the real file.")
            if info.flag_bits & 0x1:
                raise SkillFileError("The zip is password protected, so it cannot be checked. Zip it again without a password.")
            if info.is_dir() or any(name.startswith(prefix) for prefix in IGNORED_ZIP_PREFIXES):
                continue
            total += info.file_size
            if total > ZIP_MAX_TOTAL_BYTES:
                raise SkillFileError(
                    f"The files in the zip are too large together (over {ZIP_MAX_TOTAL_BYTES // (1024 * 1024)} MB unpacked).")
            if info.compress_size == 0 and info.file_size > 0 or (
                    info.compress_size and info.file_size / info.compress_size > ZIP_MAX_RATIO):
                raise SkillFileError("The zip is packed in a way that is not allowed (it expands far too much).")
            extension = extension_of(name)
            if extension in BLOCKED_EXTENSIONS:
                raise SkillFileError(f'The zip contains a program file ("{posixpath.basename(name)}"). '
                                     "Programs are not allowed. Text scripts such as .py, .sh and .js are fine.")
            if extension in NESTED_ARCHIVE_EXTENSIONS:
                raise SkillFileError(f'The zip contains another archive ("{posixpath.basename(name)}"). '
                                     "Put the files in the zip directly.")
            files.append(info)
        if total > 0 and len(data) and total / len(data) > ZIP_MAX_RATIO:
            raise SkillFileError("The zip is packed in a way that is not allowed (it expands far too much).")

        for info in files:
            head = archive.open(info).read(8) if info.file_size else b""
            if any(head.startswith(magic) for magic in BLOCKED_MAGIC):
                raise SkillFileError(f'"{posixpath.basename(info.filename)}" in the zip is a program, not text. '
                                     "Programs are not allowed.")
            if any(head.startswith(magic) for magic in NESTED_ARCHIVE_MAGIC):
                raise SkillFileError(f'"{posixpath.basename(info.filename)}" in the zip is another archive. '
                                     "Put the files in the zip directly.")

        paths = [info.filename.replace("\\", "/") for info in files]
        skill_files = [p for p in paths if posixpath.basename(p) == SKILL_FILE_NAME]
        if not skill_files:
            raise SkillFileError("The zip has no SKILL.md. Put one SKILL.md in the skill folder and zip it again.")
        if len(skill_files) > 1:
            raise SkillFileError("The zip has more than one SKILL.md. A skill zip must have exactly one.")
        skill_path = skill_files[0]
        folder = posixpath.dirname(skill_path)
        if folder and "/" in folder:
            raise SkillFileError("SKILL.md must be at the top of the zip or directly inside one folder, "
                                 "not in a deeper folder.")
        if folder and any(not p.startswith(folder + "/") for p in paths):
            raise SkillFileError("Everything in the zip must be inside one folder (or all at the top). "
                                 "Put the files in the skill folder and zip that folder.")

        skill_info = next(i for i in files if i.filename.replace("\\", "/") == skill_path)
        if skill_info.file_size > SKILL_MD_MAX_BYTES:
            raise SkillFileError("SKILL.md inside the zip is too large.")
        raw = archive.open(skill_info).read(SKILL_MD_MAX_BYTES + 1)
        if len(raw) > skill_info.file_size or len(raw) > SKILL_MD_MAX_BYTES:
            raise SkillFileError("SKILL.md inside the zip is larger than the zip says it is. Zip the folder again.")
        result = inspect_skill_md(decode_text(raw, "SKILL.md in the zip"), folder=folder or None)
    result.kind = "zip"
    result.entries = sorted(paths)
    return result


# ── The one entry point ──────────────────────────────────────────────────────────────────────────
def inspect_upload(filename: str, data: bytes) -> Inspection:
    """Check an uploaded file by its name and bytes. Raises SkillFileError with a message the user can act on."""
    extension = extension_of(filename)
    if extension not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(ALLOWED_EXTENSIONS)
        raise SkillFileError(f"This file type is not allowed. Upload a SKILL.md file (.md), a zip of the skill "
                             f"folder (.zip) or a plain text file (.txt). Allowed: {allowed}.")
    if not data:
        raise SkillFileError("That file is empty. Choose a file that has content.")
    if len(data) > MAX_FILE_BYTES:
        raise SkillFileError(f"That file is too large. Each file can be at most {max_size_label()}.")
    if extension == ".zip":
        return inspect_zip(data)
    text = decode_text(data)
    if extension == ".md":
        return inspect_skill_md(text)
    return Inspection(kind="text")
