"""Jumi harness skills: bundled SKILL.md bundles + bundle lifecycle.

This extends the existing skills/plugins layers (``skills.py`` registry,
``skill_manifest.py`` gate, ``plugins.py`` license/pin/preview conventions,
``pocket_runtime/isolated_runner.py`` for any script execution) instead of
building a parallel system. A harness skill is a plain-text bundle: YAML-like
frontmatter (name, description, optional license / allowed-tools /
compatibility / metadata) plus a markdown body. Nothing in a bundle is
executed by this module: there is no code loading, no import, no eval, no
shell and no network.

Bundled skills ship inside the app package (``bundled_skills/*.md``) and are
enabled by default. Lifecycle rules:

  * Progressive (lazy) load - the agent's initial context carries ONLY the
    frontmatter name + description of each enabled skill (``prompt_block`` /
    ``index``). The full body is returned only by ``load`` or ``context``
    for an enabled skill whose description matches the task. Disabled skills
    are never listed, matched, loaded or registered.
  * Off toggle - ``set_enabled(name, False)`` persists the choice and removes
    the skill from index, match, load and (if it declares tools) disables it
    in the shared ``SkillRegistry`` so the existing manifest gate denies it.
  * Version + rollback - every skill carries a version. ``update`` validates
    the new text first (quick_validate-equivalent rules, allowlisted license,
    allowlisted tools, size caps) and only a valid update replaces the
    installed text; the previous working version is kept and can be restored
    with ``rollback``. A failed or invalid update restores the previous
    entry with zero partial writes to the store.
  * Catalog install - non-bundled skills come only from a separate catalog
    list (``catalog.json``), never auto-installed. ``preview_catalog_install``
    shows license, pin/commit, size, files it reads, commands it runs (a
    declarative skill never runs commands, so any non-empty list is refused)
    and network use; ``install_catalog`` installs only with
    ``confirmed=True``. Cancel installs nothing.
  * Tool access - a bundle that declares ``allowed-tools`` registers one
    ``Skill`` in the shared ``SkillRegistry`` with the exact permission union
    from ``skill_manifest.required_permission_for``; the existing
    ``SkillManifestGate`` / permission gateway / allowlist still judge every
    call. A bundle can never introduce a tool outside the allowlist.

Skill Creator's init / validate / package behaviour is kept here and runs
only through Jumi's own Python runtime: ``init_skill`` creates a skill folder
in the host-configured skills root, ``validate_skill_text`` /
``validate_skill_dir`` apply the quick_validate rules plus symlink rejection,
and ``package_skill`` writes a ``.skill`` zip excluding local build artifacts.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import time
import zipfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .plugins import ALLOWED_LICENSES, normalize_license
from .skill_manifest import required_permission_for
from .skills import Skill, SkillError, SkillRegistry

BUNDLE_VERSION = 1
SKILL_FILENAME = "SKILL.md"

MAX_BUNDLE_BYTES = 64 * 1024
MAX_BODY_CHARS = 24_000
MAX_BUNDLED_SKILLS = 32
MAX_CATALOG_ENTRIES = 64
MAX_CATALOG_FILE_BYTES = 512 * 1024
MAX_SKILL_FILES = 64
MAX_SKILL_DIR_BYTES = 512 * 1024
MAX_DESCRIPTION_CHARS = 1024
MAX_COMPATIBILITY_CHARS = 500
MAX_SOURCE_URL_CHARS = 300
MAX_TOOLS = 16

ALLOWED_FRONTMATTER_KEYS = frozenset({
    "name", "description", "license", "allowed-tools", "metadata", "compatibility",
})
ALLOWED_METADATA_KEYS = frozenset({
    "version", "source_url", "source_commit", "copyright", "adaptation",
})
ADAPTATIONS = frozenset({"adapted", "pattern-only", "original"})
NETWORK_TOOLS = frozenset({"browser_open_url", "browser_search_web", "seo_audit_url"})

_PACKAGE_EXCLUDE_DIRS = frozenset({"__pycache__", "node_modules"})
_PACKAGE_EXCLUDE_FILES = frozenset({".DS_Store"})
_PACKAGE_ROOT_EXCLUDE_DIRS = frozenset({"evals"})
_PACKAGE_EXCLUDE_GLOBS = ("*.pyc",)

_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+(\.[0-9]+)?([-.+][A-Za-z0-9.-]{1,20})?$")
_PIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{6,63}$")
_TOOL_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CATALOG_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$")

_SAVE_SKILL_QUESTION = "eta skill hishebe save korbo?"

#: Words too generic to select a skill on their own. Matching needs at least
#: two content-token hits (or the skill name itself) so a stray "for"/"this"
#: never loads an unrelated skill body.
_MATCH_STOPWORDS = frozenset({
    "the", "and", "for", "with", "use", "when", "this", "that", "are", "you",
    "your", "can", "not", "but", "its", "has", "have", "into", "from", "out",
    "all", "any", "how", "what", "who", "why", "was", "were", "will", "would",
    "should", "could", "about", "then", "than", "them", "they", "there",
    "here", "just", "like", "want", "wants", "please",
})


def skill_sha256(text: Any) -> str:
    """Content pin for one bundle text."""
    if not isinstance(text, str):
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Parsing + validation (quick_validate-equivalent rules, stdlib only)
# ---------------------------------------------------------------------------


def _unquote(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
        return v[1:-1]
    return v


def _parse_frontmatter(text: Any) -> tuple[list[str], dict[str, Any], str]:
    if not isinstance(text, str):
        return ["skill_not_text"], {}, ""
    if not text.strip():
        return ["empty_skill"], {}, ""
    if "\x00" in text:
        return ["skill_has_nul"], {}, ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(normalized.encode("utf-8")) > MAX_BUNDLE_BYTES:
        return ["skill_too_large"], {}, ""
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        return ["missing_frontmatter"], {}, ""
    close = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            close = index
            break
    if close is None:
        return ["bad_frontmatter"], {}, ""
    header_lines = lines[1:close]
    body = "\n".join(lines[close + 1:]).strip("\n")

    data: dict[str, Any] = {}
    errors: list[str] = []
    nested: str | None = None
    for raw in header_lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw.startswith((" ", "\t")):
            if nested != "metadata":
                errors.append("bad_frontmatter")
                continue
            part = raw.strip()
            if ":" not in part:
                errors.append("bad_frontmatter")
                continue
            key, value = part.split(":", 1)
            key = key.strip()
            value = _unquote(value)
            if key not in ALLOWED_METADATA_KEYS:
                errors.append("unexpected_metadata_key:%s" % key)
            elif key in data["metadata"]:
                errors.append("duplicate_key:%s" % key)
            else:
                data["metadata"][key] = value
            continue
        nested = None
        if ":" not in raw:
            errors.append("bad_frontmatter")
            continue
        key, value = raw.split(":", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            errors.append("bad_frontmatter")
            continue
        if key not in ALLOWED_FRONTMATTER_KEYS:
            errors.append("unexpected_key:%s" % key)
            continue
        if key in data:
            errors.append("duplicate_key:%s" % key)
            continue
        if key == "metadata":
            if value:
                errors.append("bad_metadata")
                continue
            data["metadata"] = {}
            nested = "metadata"
            continue
        data[key] = _unquote(value)
    return errors, data, body


def _validate_source_url(value: Any) -> bool:
    """Pure syntactic https check (no DNS, no network)."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or len(text) > MAX_SOURCE_URL_CHARS:
        return False
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        return False
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname:
        return False
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return False
    host = parts.hostname.lower()
    if host == "localhost" or host.endswith((".local", ".internal", ".home", ".lan")):
        return False
    return bool(_HOST_RE.match(host))


def _parse_allowed_tools(raw: Any) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    tools: list[str] = []
    if raw is None:
        return tools, errors
    if not isinstance(raw, str):
        return tools, ["bad_allowed_tools"]
    for part in raw.split(","):
        clean = part.strip()
        if not clean:
            continue
        if not _TOOL_RE.match(clean):
            errors.append("bad_tool_name")
            continue
        if clean not in tools:
            tools.append(clean)
    if len(tools) > MAX_TOOLS:
        errors.append("too_many_tools")
    return tools, errors


def _tool_manifest(
    tools: tuple[str, ...] | list[str], allowed_tools: Any = None
) -> tuple[list[str], list[str]]:
    """Exact permission union + allowlist/allowlist failures for tools."""
    errors: list[str] = []
    permissions: list[str] = []
    allowed = set(allowed_tools) if allowed_tools is not None else None
    for tool in tools:
        if allowed is not None and tool not in allowed:
            errors.append("tool_not_available:%s" % tool)
            continue
        mapped, permission = required_permission_for(tool)
        if not mapped:
            errors.append("unmapped_tool:%s" % tool)
            continue
        if permission is not None and permission not in permissions:
            permissions.append(permission)
    return permissions, errors


def validate_skill_text(
    text: Any, allowed_tools: Any = None
) -> tuple[list[str], dict[str, Any] | None]:
    """Validate one SKILL.md text. Pure; fail closed; never executes.

    Rules mirror the upstream quick_validate: frontmatter fence, allowed
    keys, kebab-case name (<= 64), description (<= 1024, no angle brackets),
    compatibility (<= 500). Jumi adds: allowlisted license when present,
    syntactically valid source metadata, allowlisted ``allowed-tools``, and
    a non-empty bounded body.
    """
    errors, data, body = _parse_frontmatter(text)
    if errors:
        return errors, None

    name = data.get("name")
    if name is None:
        errors.append("missing_name")
        name = ""
    elif not isinstance(name, str):
        errors.append("bad_name")
        name = ""
    else:
        name = name.strip()
        if (
            not _NAME_RE.match(name)
            or name.startswith("-")
            or name.endswith("-")
            or "--" in name
            or len(name) > 64
        ):
            errors.append("bad_name")

    description = data.get("description")
    if description is None:
        errors.append("missing_description")
        description = ""
    elif not isinstance(description, str):
        errors.append("bad_description")
        description = ""
    else:
        description = description.strip()
        if "<" in description or ">" in description:
            errors.append("bad_description")
        if len(description) > MAX_DESCRIPTION_CHARS:
            errors.append("bad_description")

    compatibility = data.get("compatibility", "")
    if not isinstance(compatibility, str):
        errors.append("bad_compatibility")
        compatibility = ""
    else:
        compatibility = compatibility.strip()
        if len(compatibility) > MAX_COMPATIBILITY_CHARS:
            errors.append("bad_compatibility")

    license_clean = ""
    if "license" in data:
        raw_license = data.get("license")
        if not isinstance(raw_license, str):
            errors.append("bad_license")
        else:
            license_clean = normalize_license(raw_license)
            if not license_clean or license_clean not in ALLOWED_LICENSES:
                errors.append("license_not_allowed:%s" % (license_clean or "missing"))

    tools, tool_errors = _parse_allowed_tools(data.get("allowed-tools"))
    errors.extend(tool_errors)
    if allowed_tools is not None and tools:
        _, manifest_errors = _tool_manifest(tools, allowed_tools)
        errors.extend(manifest_errors)

    meta = data.get("metadata") or {}
    if not isinstance(meta, dict):
        errors.append("bad_metadata")
        meta = {}
    version = meta.get("version", "1.0.0")
    if not isinstance(version, str) or not _VERSION_RE.match(version.strip()):
        errors.append("bad_version")
        version = "1.0.0"
    else:
        version = version.strip()
    source_url = meta.get("source_url", "")
    if source_url:
        if not _validate_source_url(source_url):
            errors.append("bad_source_url")
        else:
            source_url = source_url.strip()
    source_commit = meta.get("source_commit", "")
    if source_commit:
        if not _PIN_RE.match(source_commit.strip()):
            errors.append("bad_source_commit")
        else:
            source_commit = source_commit.strip()
    copyright_text = meta.get("copyright", "")
    if not isinstance(copyright_text, str) or len(copyright_text) > 200:
        errors.append("bad_copyright")
        copyright_text = ""
    else:
        copyright_text = copyright_text.strip()
    adaptation = meta.get("adaptation", "")
    if adaptation:
        if adaptation not in ADAPTATIONS:
            errors.append("bad_adaptation")
    if not body.strip():
        errors.append("empty_body")
    elif len(body) > MAX_BODY_CHARS:
        errors.append("body_too_large")

    if errors:
        return errors, None
    text_pin = skill_sha256(text)
    return [], {
        "name": name,
        "description": description,
        "license": license_clean,
        "allowed_tools": tuple(tools),
        "compatibility": compatibility,
        "metadata": dict(meta),
        "version": version,
        "source_url": source_url,
        "source_commit": source_commit,
        "copyright": copyright_text,
        "adaptation": adaptation,
        "body": body,
        "sha256": text_pin,
    }


# ---------------------------------------------------------------------------
# Skill folder helpers: scan / validate / init / package (Skill Creator)
# ---------------------------------------------------------------------------


def _scan_skill_dir(skill_dir: Any) -> tuple[list[str], Path | None, list[Path]]:
    try:
        root = Path(str(skill_dir))
    except (TypeError, ValueError, OSError):
        return ["bad_skill_dir"], None, []
    if root.is_symlink():
        return ["symlink_rejected"], None, []
    if not root.is_dir():
        return ["skill_dir_missing"], None, []
    try:
        root = root.resolve(strict=True)
    except OSError:
        return ["skill_dir_missing"], None, []
    files: list[Path] = []
    total = 0
    for current, dirs, names in os.walk(root, followlinks=False):
        cur = Path(current)
        for dir_name in dirs:
            if (cur / dir_name).is_symlink():
                return ["symlink_rejected"], root, []
        for file_name in names:
            path = cur / file_name
            if path.is_symlink():
                return ["symlink_rejected"], root, []
            if not path.is_file():
                return ["bad_skill_file"], root, []
            try:
                if not path.resolve().is_relative_to(root):
                    return ["path_escape_rejected"], root, []
                total += path.stat().st_size
            except OSError:
                return ["bad_skill_file"], root, []
            if len(files) >= MAX_SKILL_FILES or total > MAX_SKILL_DIR_BYTES:
                return ["skill_dir_too_large"], root, []
            files.append(path)
    files.sort()
    return [], root, files


def validate_skill_dir(
    skill_dir: Any, allowed_tools: Any = None
) -> tuple[list[str], dict[str, Any] | None]:
    """Validate one skill directory (SKILL.md present, no symlinks)."""
    errors, root, files = _scan_skill_dir(skill_dir)
    if errors or root is None:
        return errors, None
    skill_md = root / SKILL_FILENAME
    if skill_md not in files:
        return ["missing_skill_md"], None
    try:
        text = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ["skill_md_unreadable"], None
    return validate_skill_text(text, allowed_tools)


def _should_exclude(rel_path: Path) -> bool:
    parts = rel_path.parts
    if any(part in _PACKAGE_EXCLUDE_DIRS for part in parts):
        return True
    if len(parts) > 1 and parts[1] in _PACKAGE_ROOT_EXCLUDE_DIRS:
        return True
    name = rel_path.name
    if name in _PACKAGE_EXCLUDE_FILES:
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in _PACKAGE_EXCLUDE_GLOBS)


def package_skill(
    skill_dir: Any, output_dir: Any, *, allowed_tools: Any = None
) -> dict[str, Any]:
    """Package one validated skill folder into a ``.skill`` zip.

    Validation runs first; symlinks are rejected; local build artifacts and
    the skill's own ``evals/`` folder are excluded. No network access and no
    child process are used.
    """
    errors, root, files = _scan_skill_dir(skill_dir)
    if errors or root is None:
        return {"ok": False, "reasons": errors or ["skill_dir_missing"],
                "path": "", "files": []}
    if root / SKILL_FILENAME not in files:
        return {"ok": False, "reasons": ["missing_skill_md"], "path": "", "files": []}
    try:
        text = (root / SKILL_FILENAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {"ok": False, "reasons": ["skill_md_unreadable"], "path": "", "files": []}
    errors, parsed = validate_skill_text(text, allowed_tools)
    if errors or parsed is None:
        return {"ok": False, "reasons": errors or ["invalid_skill"],
                "path": "", "files": []}
    try:
        out_root = Path(str(output_dir))
        if out_root.is_symlink():
            return {"ok": False, "reasons": ["symlink_rejected"], "path": "", "files": []}
        out_root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return {"ok": False, "reasons": ["output_dir_unavailable"], "path": "", "files": []}
    target = out_root / ("%s.skill" % parsed["name"])
    tmp = out_root / (".%s.skill.tmp" % parsed["name"])
    added: list[str] = []
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                arcname = path.relative_to(root.parent)
                if _should_exclude(arcname):
                    continue
                archive.write(path, str(arcname))
                added.append(str(arcname))
            archive.writestr("zip-readme.txt", "jumi skill package\n")
        if not added:
            raise ValueError("empty_package")
        os.replace(tmp, target)
    except Exception as exc:  # noqa: BLE001 - clean failure, no partial file
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        return {"ok": False, "reasons": ["package_failed:%s" % type(exc).__name__],
                "path": "", "files": []}
    return {"ok": True, "reasons": [], "path": str(target), "files": sorted(added)}


def _frontmatter_text(
    name: str,
    description: str,
    *,
    license: str = "",
    version: str = "1.0.0",
    source_url: str = "",
    source_commit: str = "",
    copyright_text: str = "",
    adaptation: str = "original",
) -> str:
    lines = ["---", "name: %s" % name, "description: %s" % description]
    if license:
        lines.append("license: %s" % license)
    meta = ["  version: %s" % version]
    if source_url:
        meta.append("  source_url: %s" % source_url)
    if source_commit:
        meta.append("  source_commit: %s" % source_commit)
    if copyright_text:
        meta.append("  copyright: %s" % copyright_text)
    if adaptation:
        meta.append("  adaptation: %s" % adaptation)
    lines.append("metadata:")
    lines.extend(meta)
    lines.append("---")
    return "\n".join(lines)


def _write_new_skill_dir(
    skills_root: Any, name: str, text: str, *, parsed: dict[str, Any]
) -> dict[str, Any]:
    try:
        root = Path(str(skills_root))
        if root.is_symlink():
            return {"ok": False, "reasons": ["symlink_rejected"], "path": "", "sha256": ""}
        root.mkdir(parents=True, exist_ok=True)
        root = root.resolve(strict=True)
    except (OSError, ValueError):
        return {"ok": False, "reasons": ["skills_root_unavailable"], "path": "", "sha256": ""}
    target = root / parsed["name"]
    if target.exists() or target.is_symlink():
        return {"ok": False, "reasons": ["skill_exists"], "path": str(target), "sha256": ""}
    if target.parent != root:
        return {"ok": False, "reasons": ["path_escape_rejected"], "path": "", "sha256": ""}
    tmp = root / (".%s.md.tmp" % parsed["name"])
    try:
        target.mkdir()
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target / SKILL_FILENAME)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
            if target.is_dir():
                target.rmdir()
        except OSError:
            pass
        return {"ok": False, "reasons": ["skill_write_failed"], "path": "", "sha256": ""}
    return {"ok": True, "reasons": [], "path": str(target / SKILL_FILENAME),
            "sha256": parsed["sha256"]}


def init_skill(
    skills_root: Any,
    name: Any,
    description: Any,
    *,
    license: str = "",
    version: str = "0.1.0",
    source_url: str = "",
    source_commit: str = "",
    copyright_text: str = "",
    adaptation: str = "original",
) -> dict[str, Any]:
    """Create ``<skills_root>/<name>/SKILL.md`` with validated frontmatter."""
    if not isinstance(name, str) or not _NAME_RE.match(name.strip()):
        return {"ok": False, "reasons": ["bad_name"], "path": "", "sha256": ""}
    name = name.strip()
    if not isinstance(description, str) or not description.strip():
        return {"ok": False, "reasons": ["bad_description"], "path": "", "sha256": ""}
    description = " ".join(description.split())
    header = _frontmatter_text(
        name,
        description,
        license=license,
        version=version,
        source_url=source_url,
        source_commit=source_commit,
        copyright_text=copyright_text,
        adaptation=adaptation,
    )
    text = "%s\n\n# %s\n\nDescribe the steps here.\n" % (header, name.replace("-", " ").title())
    errors, parsed = validate_skill_text(text)
    if errors or parsed is None:
        return {"ok": False, "reasons": errors or ["invalid_skill"], "path": "", "sha256": ""}
    return _write_new_skill_dir(skills_root, name, text, parsed=parsed)


def offer_save_from_work(
    *, verified: bool, name: Any, description: Any, body: Any
) -> dict[str, Any]:
    """Offer to save a completed workflow as a skill.

    Only a verified completion may trigger the offer; the returned question is
    the one Jumi asks the user. Nothing is written here.
    """
    if verified is not True:
        return {"ask": "", "pending": False, "offer": None, "reason": "completion_not_verified"}
    if not isinstance(name, str) or not _NAME_RE.match(name.strip()):
        return {"ask": "", "pending": False, "offer": None, "reason": "bad_name"}
    if not isinstance(description, str) or not description.strip():
        return {"ask": "", "pending": False, "offer": None, "reason": "bad_description"}
    if not isinstance(body, str) or not body.strip():
        return {"ask": "", "pending": False, "offer": None, "reason": "empty_body"}
    text = "%s\n\n%s\n" % (
        _frontmatter_text(name.strip(), " ".join(description.split()), version="0.1.0"),
        body.strip(),
    )
    errors, parsed = validate_skill_text(text)
    if errors or parsed is None:
        return {"ask": "", "pending": False, "offer": None, "reason": errors[0]}
    return {
        "ask": _SAVE_SKILL_QUESTION,
        "pending": True,
        "offer": {"name": parsed["name"], "text": text, "sha256": parsed["sha256"]},
        "reason": "ok",
    }


def confirm_save_from_work(
    offer: Any, *, user_confirmed: bool = False, skills_root: Any = None
) -> dict[str, Any]:
    """Create the offered skill only on the user's explicit confirmation."""
    if not isinstance(offer, dict) or not offer.get("pending") or not isinstance(offer.get("offer"), dict):
        return {"saved": False, "reason": "no_pending_offer", "path": ""}
    if user_confirmed is not True:
        return {"saved": False, "reason": "not_confirmed", "path": ""}
    root = skills_root if skills_root is not None else offer.get("skills_root")
    if not root:
        return {"saved": False, "reason": "no_skills_root", "path": ""}
    text = offer["offer"].get("text")
    errors, parsed = validate_skill_text(text)
    if errors or parsed is None:
        return {"saved": False, "reason": errors[0] if errors else "invalid_skill", "path": ""}
    result = _write_new_skill_dir(root, parsed["name"], text, parsed=parsed)
    if not result.get("ok"):
        return {"saved": False, "reason": result["reasons"][0], "path": ""}
    return {"saved": True, "reason": "ok", "path": result["path"],
            "name": parsed["name"], "sha256": parsed["sha256"]}


# ---------------------------------------------------------------------------
# Library: bundled + installed bundles, toggle, rollback, catalog install
# ---------------------------------------------------------------------------


def _registry_name(name: str) -> str:
    return name.replace("-", "_")


class SkillBundleLibrary:
    """Installed harness skills: bundled defaults + catalog installs.

    State persists to one host-chosen JSON file (atomic tmp + replace) when a
    store path is supplied; RAM-only otherwise (``status`` reports
    ``persisted`` honestly). A supplied ``SkillRegistry`` receives one
    ``Skill`` per enabled bundle that declares ``allowed-tools``, so the
    existing manifest gate judges those tools; bundles without
    ``allowed-tools`` claim nothing and only provide instruction text.
    """

    def __init__(
        self,
        *,
        store_path: Any = None,
        skills_root: Any = None,
        bundled_dir: Any = None,
        catalog: Any = None,
        catalog_path: Any = None,
        registry: SkillRegistry | None = None,
        allowed_tools: Any = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._clock = clock or time.time
        self._path = Path(str(store_path)) if store_path else None
        self._skills_root = Path(str(skills_root)) if skills_root else None
        self._bundled_dir = (
            Path(str(bundled_dir)) if bundled_dir
            else Path(__file__).resolve().parent / "bundled_skills"
        )
        self._registry = registry
        self._allowed = list(allowed_tools) if allowed_tools is not None else None
        self._entries: dict[str, dict[str, Any]] = {}
        self._previous: dict[str, dict[str, Any]] = {}
        self._bundled_defaults: dict[str, dict[str, Any]] = {}
        self._audit: list[dict[str, Any]] = []
        self._load_error = ""
        self._load_skipped = 0
        self._load_bundled()
        if self._path is not None and self._path.exists():
            self._load_store()
        self._catalog = self._load_catalog(catalog, catalog_path)
        for name in sorted(self._entries):
            entry = self._entries[name]
            if entry["parsed"]["allowed_tools"]:
                try:
                    self._register_skill(entry)
                except (SkillError, ValueError):
                    if entry["kind"] == "bundled" and name in self._bundled_defaults \
                            and entry["text"] == self._bundled_defaults[name]["text"]:
                        # A bundled skill whose declared tools do not fit
                        # the current allowlist is withheld, not fatal.
                        self._unregister_skill(name)
                        self._load_skipped += 1

    # -- loading -------------------------------------------------------------

    def _load_bundled(self) -> None:
        if not self._bundled_dir.is_dir():
            return
        count = 0
        for path in sorted(self._bundled_dir.glob("*.md")):
            if count >= MAX_BUNDLED_SKILLS:
                break
            if path.is_symlink():
                self._load_skipped += 1
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                self._load_skipped += 1
                continue
            errors, parsed = validate_skill_text(text, self._allowed)
            if errors or parsed is None:
                self._load_skipped += 1
                continue
            if parsed["name"] in self._bundled_defaults:
                self._load_skipped += 1
                continue
            _, tool_errors = _tool_manifest(parsed["allowed_tools"], self._allowed)
            if tool_errors:
                self._load_skipped += 1
                continue
            entry = {
                "name": parsed["name"],
                "kind": "bundled",
                "text": text,
                "parsed": parsed,
                "enabled": True,
                "source": {
                    "kind": "bundled",
                    "url": parsed["source_url"],
                    "pin": parsed["source_commit"],
                    "license": parsed["license"],
                    "version": parsed["version"],
                },
            }
            self._bundled_defaults[entry["name"]] = dict(entry)
            self._entries[entry["name"]] = entry
            count += 1

    def _saved_skill(self, record: Any) -> dict[str, Any] | None:
        if not isinstance(record, dict):
            return None
        text = record.get("text")
        errors, parsed = validate_skill_text(text, self._allowed)
        if errors or parsed is None:
            return None
        _, tool_errors = _tool_manifest(parsed["allowed_tools"], self._allowed)
        if tool_errors:
            return None
        return {
            "text": text,
            "parsed": parsed,
            "saved_at": float(record.get("saved_at") or 0.0),
        }

    def _load_store(self) -> None:
        assert self._path is not None
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != BUNDLE_VERSION:
                raise ValueError("bad store version")
            skills = data.get("skills")
            if not isinstance(skills, dict):
                raise ValueError("bad store shape")
        except Exception as exc:  # noqa: BLE001 - corrupt store fails closed
            self._load_error = type(exc).__name__
            return
        for name, record in skills.items():
            if not isinstance(name, str) or not isinstance(record, dict):
                self._load_skipped += 1
                continue
            enabled = record.get("enabled")
            if not isinstance(enabled, bool):
                self._load_skipped += 1
                continue
            current = record.get("current")
            if current is None:
                entry = self._entries.get(name)
                if entry is None or name not in self._bundled_defaults:
                    self._load_skipped += 1
                    continue
                entry["enabled"] = enabled
                previous = self._saved_skill(record.get("previous"))
                if previous is not None:
                    self._previous[name] = previous
                continue
            if not isinstance(current, dict):
                self._load_skipped += 1
                continue
            text = current.get("text")
            errors, parsed = validate_skill_text(text, self._allowed)
            if errors or parsed is None or parsed["name"] != name:
                self._load_skipped += 1
                continue
            _, tool_errors = _tool_manifest(parsed["allowed_tools"], self._allowed)
            if tool_errors:
                self._load_skipped += 1
                continue
            kind = record.get("kind")
            if kind not in ("bundled", "catalog", "user"):
                kind = "catalog"
            if kind == "bundled" and name not in self._bundled_defaults:
                kind = "catalog"
            source = record.get("source") if isinstance(record.get("source"), dict) else {}
            self._entries[name] = {
                "name": name,
                "kind": kind,
                "text": text,
                "parsed": parsed,
                "enabled": enabled,
                "source": dict(source),
            }
            previous = self._saved_skill(record.get("previous"))
            if previous is not None:
                self._previous[name] = previous

    def _save(self) -> None:
        if self._path is None:
            return
        skills: dict[str, Any] = {}
        for name in sorted(self._entries):
            entry = self._entries[name]
            default = self._bundled_defaults.get(name)
            record: dict[str, Any] = {
                "kind": entry["kind"],
                "enabled": bool(entry["enabled"]),
                "source": dict(entry.get("source") or {}),
            }
            if default is not None and entry["text"] == default["text"]:
                record["current"] = None
            else:
                record["current"] = {
                    "text": entry["text"],
                    "version": entry["parsed"]["version"],
                    "sha256": entry["parsed"]["sha256"],
                }
            previous = self._previous.get(name)
            record["previous"] = (
                {
                    "text": previous["text"],
                    "version": previous["parsed"]["version"],
                    "sha256": previous["parsed"]["sha256"],
                    "saved_at": float(previous.get("saved_at") or 0.0),
                }
                if previous
                else None
            )
            skills[name] = record
        payload = {"version": BUNDLE_VERSION, "skills": skills}
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=True, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self._path)

    # -- catalog loading -------------------------------------------------------

    @staticmethod
    def _load_catalog(catalog: Any, catalog_path: Any) -> dict[str, dict[str, Any]]:
        entries: dict[str, dict[str, Any]] = {}
        raw: Any = None
        if catalog is not None:
            raw = {"version": 1, "catalog": list(catalog) if isinstance(catalog, (list, tuple)) else []}
        else:
            path = (
                Path(str(catalog_path)) if catalog_path
                else Path(__file__).resolve().parent / "bundled_skills" / "catalog.json"
            )
            if path.is_file() and not path.is_symlink():
                try:
                    if path.stat().st_size <= MAX_CATALOG_FILE_BYTES:
                        raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raw = None
        if not isinstance(raw, dict) or raw.get("version") != 1:
            return entries
        items = raw.get("catalog")
        if not isinstance(items, list):
            return entries
        for item in items[:MAX_CATALOG_ENTRIES]:
            if not isinstance(item, dict):
                continue
            entry_id = item.get("id")
            if not isinstance(entry_id, str) or not _CATALOG_ID_RE.match(entry_id):
                continue
            if entry_id in entries:
                continue
            entries[entry_id] = dict(item)
        return entries

    # -- registry integration --------------------------------------------------

    def _register_skill(self, entry: dict[str, Any]) -> None:
        parsed = entry["parsed"]
        tools = tuple(parsed["allowed_tools"])
        if self._registry is None or not tools:
            return
        permissions, errors = _tool_manifest(tools, self._allowed)
        if errors:
            raise SkillError(errors[0])
        rname = _registry_name(entry["name"])
        existing = self._registry.get(rname)
        if existing is not None:
            unregister = getattr(self._registry, "unregister", None)
            if callable(unregister):
                unregister(rname)
        skill = Skill(
            name=rname,
            version=parsed["version"],
            description=parsed["description"],
            tools=tools,
            bangla_first=True,
            enabled=bool(entry["enabled"]),
            permissions=tuple(permissions),
        )
        self._registry.register(skill)
        if not entry["enabled"]:
            self._registry.disable(rname)

    def _unregister_skill(self, name: str) -> None:
        if self._registry is None:
            return
        rname = _registry_name(name)
        if self._registry.get(rname) is None:
            return
        unregister = getattr(self._registry, "unregister", None)
        if callable(unregister):
            unregister(rname)

    # -- audit + status --------------------------------------------------------

    def _log(self, kind: str, **fields: Any) -> None:
        event: dict[str, Any] = {"seq": len(self._audit) + 1, "kind": kind}
        event.update(fields)
        self._audit.append(event)

    def audit(self) -> list[dict[str, Any]]:
        return [dict(event) for event in self._audit]

    def status(self) -> dict[str, Any]:
        return {
            "persisted": self._path is not None,
            "load_error": self._load_error,
            "load_skipped": self._load_skipped,
            "bundled": len(self._bundled_defaults),
            "installed": sum(1 for e in self._entries.values() if e["kind"] != "bundled"),
            "enabled": sum(1 for e in self._entries.values() if e["enabled"]),
            "catalog": len(self._catalog),
            "code_loading": False,
            "envelope": "skill_md_text_only_bundled_and_catalog",
        }

    # -- visible state ---------------------------------------------------------

    def _public(self, entry: dict[str, Any]) -> dict[str, Any]:
        parsed = entry["parsed"]
        return {
            "name": entry["name"],
            "version": parsed["version"],
            "description": parsed["description"],
            "enabled": bool(entry["enabled"]),
            "kind": entry["kind"],
            "license": parsed["license"],
            "source_url": parsed["source_url"],
            "source_commit": parsed["source_commit"],
            "copyright": parsed["copyright"],
            "adaptation": parsed["adaptation"],
            "tools": list(parsed["allowed_tools"]),
            "sha256": parsed["sha256"],
            "has_previous": entry["name"] in self._previous,
        }

    def list_skills(self) -> list[dict[str, Any]]:
        return [self._public(self._entries[n]) for n in sorted(self._entries)]

    def get(self, name: Any) -> dict[str, Any] | None:
        entry = self._entries.get(name) if isinstance(name, str) else None
        return self._public(entry) if entry else None

    def index(self) -> list[dict[str, Any]]:
        """Frontmatter-only index: name + description (+ version/enabled).

        The markdown body is never part of this index.
        """
        out: list[dict[str, Any]] = []
        for name in sorted(self._entries):
            entry = self._entries[name]
            out.append({
                "name": entry["name"],
                "description": entry["parsed"]["description"],
                "version": entry["parsed"]["version"],
                "enabled": bool(entry["enabled"]),
            })
        return out

    def prompt_block(self) -> str:
        """Initial agent context: name + description of enabled skills only."""
        lines = []
        for name in sorted(self._entries):
            entry = self._entries[name]
            if not entry["enabled"]:
                continue
            lines.append("- %s: %s" % (entry["name"], entry["parsed"]["description"]))
        if not lines:
            return ""
        return (
            "Skills available (name and description only; the full instructions "
            "load only when a task needs them):\n" + "\n".join(lines)
        )

    # -- lazy match + load -----------------------------------------------------

    @staticmethod
    def _tokens(text: str) -> set[str]:
        return {
            t for t in re.split(r"[^a-z0-9]+", text.lower())
            if len(t) >= 3 and t not in _MATCH_STOPWORDS
        }

    @staticmethod
    def _token_matches(query_token: str, description_tokens: set[str]) -> bool:
        if query_token in description_tokens:
            return True
        return any(
            d.startswith(query_token) or query_token.startswith(d)
            for d in description_tokens
        )

    def match(self, query: Any) -> list[str]:
        if not isinstance(query, str) or not query.strip():
            return []
        lowered = query.lower()
        query_tokens = self._tokens(query)
        names: list[str] = []
        for name in sorted(self._entries):
            entry = self._entries[name]
            if not entry["enabled"]:
                continue
            if name.lower() in lowered or name.replace("-", " ").lower() in lowered:
                names.append(name)
                continue
            description_tokens = self._tokens(entry["parsed"]["description"])
            score = sum(
                1 for token in query_tokens
                if self._token_matches(token, description_tokens)
            )
            if score >= 2:
                names.append(name)
        return names

    def load(self, name: Any) -> dict[str, Any]:
        """Full SKILL.md body for one enabled skill; fails closed otherwise."""
        entry = self._entries.get(name) if isinstance(name, str) else None
        if entry is None:
            return {"ok": False, "reason": "unknown_skill", "name": str(name or ""), "body": ""}
        if not entry["enabled"]:
            return {"ok": False, "reason": "skill_disabled", "name": entry["name"], "body": ""}
        parsed = entry["parsed"]
        self._log("skill_loaded", skill=entry["name"], version=parsed["version"])
        return {
            "ok": True,
            "reason": "ok",
            "name": entry["name"],
            "description": parsed["description"],
            "version": parsed["version"],
            "body": parsed["body"],
            "license": parsed["license"],
            "source_url": parsed["source_url"],
            "source_commit": parsed["source_commit"],
            "sha256": parsed["sha256"],
        }

    def context(self, query: Any) -> dict[str, Any]:
        """Initial name+description context plus bodies for matched skills."""
        initial = self.prompt_block()
        matched = self.match(query)
        loaded: list[str] = []
        parts: list[str] = [initial] if initial else []
        for name in matched:
            result = self.load(name)
            if result.get("ok"):
                loaded.append(name)
                parts.append(
                    "Skill %s (full instructions):\n%s" % (name, result["body"])
                )
        return {
            "ok": True,
            "initial": initial,
            "matched": matched,
            "loaded": loaded,
            "text": "\n\n".join(parts),
        }

    # -- off toggle ------------------------------------------------------------

    def set_enabled(self, name: Any, enabled: Any) -> dict[str, Any]:
        entry = self._entries.get(name) if isinstance(name, str) else None
        if entry is None:
            return {"ok": False, "reason": "unknown_skill", "skill": None}
        if not isinstance(enabled, bool):
            return {"ok": False, "reason": "bad_enabled_flag", "skill": None}
        old = entry["enabled"]
        entry["enabled"] = enabled
        try:
            if entry["parsed"]["allowed_tools"] and self._registry is not None:
                if enabled:
                    self._register_skill(entry)
                else:
                    self._register_skill(entry)
                    self._registry.disable(_registry_name(entry["name"]))
            self._save()
        except Exception as exc:  # noqa: BLE001 - restore on failure
            entry["enabled"] = old
            try:
                if entry["parsed"]["allowed_tools"] and self._registry is not None:
                    self._register_skill(entry)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "reason": "skill_update_failed:%s" % type(exc).__name__,
                    "skill": None}
        self._log("skill_enabled" if enabled else "skill_disabled", skill=entry["name"])
        return {"ok": True, "reason": "ok", "skill": self._public(entry)}

    # -- version + rollback ----------------------------------------------------

    def update(self, name: Any, text: Any, *, source: Any = None) -> dict[str, Any]:
        entry = self._entries.get(name) if isinstance(name, str) else None
        if entry is None:
            return {"ok": False, "reason": "unknown_skill", "version": "",
                    "previous_version": "", "reasons": ["unknown_skill"]}
        if self._load_error:
            return {"ok": False, "reason": "skill_store_corrupt", "version": "",
                    "previous_version": "", "reasons": ["skill_store_corrupt"]}
        old_version = entry["parsed"]["version"]
        errors, parsed = validate_skill_text(text, self._allowed)
        if errors or parsed is None:
            return {"ok": False, "reason": errors[0] if errors else "invalid_skill",
                    "reasons": errors or ["invalid_skill"],
                    "version": old_version, "previous_version": ""}
        if parsed["name"] != name:
            return {"ok": False, "reason": "name_mismatch", "reasons": ["name_mismatch"],
                    "version": old_version, "previous_version": ""}
        _, tool_errors = _tool_manifest(parsed["allowed_tools"], self._allowed)
        if tool_errors:
            return {"ok": False, "reason": tool_errors[0], "reasons": tool_errors,
                    "version": old_version, "previous_version": ""}
        if parsed["sha256"] == entry["parsed"]["sha256"]:
            return {"ok": False, "reason": "same_content", "reasons": ["same_content"],
                    "version": old_version, "previous_version": ""}
        old_entry = dict(entry)
        old_previous = self._previous.get(name)
        new_source = dict(source or {}) or dict(old_entry.get("source") or {})
        new_entry = {
            "name": name,
            "kind": old_entry["kind"],
            "text": text,
            "parsed": parsed,
            "enabled": old_entry["enabled"],
            "source": new_source,
        }
        self._entries[name] = new_entry
        self._previous[name] = {
            "text": old_entry["text"],
            "parsed": old_entry["parsed"],
            "saved_at": float(self._clock()),
        }
        try:
            if parsed["allowed_tools"]:
                self._register_skill(new_entry)
            else:
                self._unregister_skill(name)
            self._save()
        except Exception as exc:  # noqa: BLE001 - restore previous, zero partial writes
            self._entries[name] = old_entry
            if old_previous is None:
                self._previous.pop(name, None)
            else:
                self._previous[name] = old_previous
            try:
                if old_entry["parsed"]["allowed_tools"]:
                    self._register_skill(old_entry)
                else:
                    self._unregister_skill(name)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "reason": "update_rolled_back:%s" % type(exc).__name__,
                    "reasons": ["update_rolled_back"], "version": old_version,
                    "previous_version": ""}
        self._log("skill_updated", skill=name, version=parsed["version"],
                  sha256=parsed["sha256"])
        return {"ok": True, "reason": "ok", "version": parsed["version"],
                "previous_version": old_version, "skill": self._public(new_entry)}

    def rollback(self, name: Any) -> dict[str, Any]:
        entry = self._entries.get(name) if isinstance(name, str) else None
        if entry is None:
            return {"ok": False, "reason": "unknown_skill", "version": "", "skill": None}
        previous = self._previous.get(name)
        if previous is None:
            return {"ok": False, "reason": "no_previous_version",
                    "version": entry["parsed"]["version"], "skill": None}
        old_entry = dict(entry)
        restored = {
            "name": name,
            "kind": old_entry["kind"],
            "text": previous["text"],
            "parsed": previous["parsed"],
            "enabled": old_entry["enabled"],
            "source": old_entry.get("source") or {},
        }
        self._entries[name] = restored
        self._previous[name] = {
            "text": old_entry["text"],
            "parsed": old_entry["parsed"],
            "saved_at": float(self._clock()),
        }
        try:
            if restored["parsed"]["allowed_tools"]:
                self._register_skill(restored)
            else:
                self._unregister_skill(name)
            self._save()
        except Exception as exc:  # noqa: BLE001 - restore on failure
            self._entries[name] = old_entry
            self._previous[name] = previous
            try:
                if old_entry["parsed"]["allowed_tools"]:
                    self._register_skill(old_entry)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "reason": "rollback_failed:%s" % type(exc).__name__,
                    "version": old_entry["parsed"]["version"], "skill": None}
        self._log("skill_rolled_back", skill=name, version=previous["parsed"]["version"])
        return {"ok": True, "reason": "ok", "version": previous["parsed"]["version"],
                "skill": self._public(restored)}

    # -- catalog ---------------------------------------------------------------

    def catalog(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for entry_id in sorted(self._catalog):
            item = self._catalog[entry_id]
            name = item.get("name") or entry_id
            installed = (
                isinstance(name, str)
                and name in self._entries
                and self._entries[name]["kind"] == "catalog"
            )
            out.append({
                "id": entry_id,
                "name": name,
                "version": str(item.get("version") or ""),
                "description": str(item.get("description") or ""),
                "license": normalize_license(item.get("license")) or "",
                "source_url": str(item.get("source_url") or ""),
                "pin": str(item.get("pin") or ""),
                "installed": installed,
            })
        return out

    def preview_catalog_install(self, entry_id: Any) -> dict[str, Any]:
        item = self._catalog.get(entry_id) if isinstance(entry_id, str) else None
        if item is None:
            return {"ok": False, "reasons": ["unknown_catalog_entry"], "preview": {},
                    "parsed": None}
        errors: list[str] = []
        license_clean = normalize_license(item.get("license"))
        if not license_clean or license_clean not in ALLOWED_LICENSES:
            errors.append("license_not_allowed:%s" % (license_clean or "missing"))
        source_url = item.get("source_url")
        if not isinstance(source_url, str) or not source_url.strip():
            errors.append("missing_source_url")
            source_url = ""
        elif not _validate_source_url(source_url):
            errors.append("source_url_not_public_https")
            source_url = ""
        else:
            source_url = source_url.strip()
        pin = item.get("pin")
        if not isinstance(pin, str) or not _PIN_RE.match(pin.strip()):
            errors.append("missing_or_bad_pin")
            pin = ""
        else:
            pin = pin.strip()
        skill_text = item.get("skill_md")
        if not isinstance(skill_text, str) or not skill_text.strip():
            errors.append("missing_skill_md")
            skill_text = ""
        size_bytes = len(skill_text.encode("utf-8")) if skill_text else 0
        declared = item.get("size_bytes")
        if isinstance(declared, (int, float)) and not isinstance(declared, bool):
            if declared > MAX_BUNDLE_BYTES or declared > size_bytes * 2 + 256:
                errors.append("candidate_too_large_for_phone")
        if size_bytes > MAX_BUNDLE_BYTES:
            errors.append("candidate_too_large_for_phone")
        files_read: list[str] = []
        files_raw = item.get("files_read")
        if files_raw is None:
            files_raw = []
        if not isinstance(files_raw, (list, tuple)):
            errors.append("bad_files_read")
        else:
            for value in files_raw:
                if isinstance(value, str) and _SAFE_NAME_RE.match(value):
                    files_read.append(value)
                else:
                    errors.append("bad_files_read")
        commands: list[str] = []
        commands_raw = item.get("commands")
        if commands_raw is None:
            commands_raw = []
        if not isinstance(commands_raw, (list, tuple)):
            errors.append("bad_commands")
        else:
            commands = [str(c) for c in commands_raw]
            if commands:
                errors.append("commands_not_allowed")
        parsed = None
        manifest_errors: list[str] = []
        sha = ""
        if skill_text:
            manifest_errors, parsed = validate_skill_text(skill_text, self._allowed)
            errors.extend(manifest_errors)
            if parsed is not None:
                sha = parsed["sha256"]
                _, tool_errors = _tool_manifest(parsed["allowed_tools"], self._allowed)
                errors.extend(tool_errors)
        network = bool(item.get("network")) or bool(
            parsed and any(t in NETWORK_TOOLS for t in parsed["allowed_tools"])
        )
        clean: list[str] = []
        for error in errors:
            if error not in clean:
                clean.append(error)
        preview = {
            "id": str(item.get("id") or ""),
            "name": (parsed or {}).get("name") or str(item.get("name") or item.get("id") or ""),
            "version": (parsed or {}).get("version") or str(item.get("version") or ""),
            "description": str(item.get("description") or (parsed or {}).get("description") or ""),
            "license": license_clean,
            "source_url": source_url,
            "source_host": urlsplit(source_url).hostname if source_url else "",
            "pin": pin,
            "size_bytes": size_bytes,
            "files_read": files_read,
            "commands": commands,
            "network": network,
            "tools": list((parsed or {}).get("allowed_tools") or []),
            "manifest_sha256": sha,
            "remote_code_executed": False,
            "install_format": "skill_md_text_only",
            "requires_confirmation": True,
        }
        return {"ok": not clean, "reasons": clean, "preview": preview, "parsed": parsed}

    def install_catalog(self, entry_id: Any, *, confirmed: bool = False) -> dict[str, Any]:
        if not isinstance(entry_id, str) or entry_id not in self._catalog:
            return {"status": "rejected", "reason": "unknown_catalog_entry",
                    "installed": False, "skill": None, "preview": {}}
        result = self.preview_catalog_install(entry_id)
        preview = result["preview"]
        name = preview.get("name") or ""
        existing = self._entries.get(name) if name else None
        if existing is not None and existing["kind"] == "catalog":
            return {"status": "already_installed", "reason": "already_installed",
                    "installed": False, "skill": self._public(existing),
                    "preview": preview}
        if not result["ok"] or result.get("parsed") is None:
            return {"status": "rejected",
                    "reason": (result["reasons"] or ["invalid_candidate"])[0],
                    "reasons": result["reasons"], "installed": False,
                    "skill": None, "preview": preview}
        if confirmed is not True:
            return {"status": "cancelled", "reason": "explicit_confirmation_required",
                    "installed": False, "skill": None, "preview": preview}
        if not name or existing is not None or self._load_error:
            return {"status": "rejected",
                    "reason": "skill_store_corrupt" if self._load_error else "name_conflict",
                    "installed": False, "skill": None, "preview": preview}
        item = self._catalog[entry_id]
        parsed = result["parsed"]
        entry = {
            "name": name,
            "kind": "catalog",
            "text": item["skill_md"],
            "parsed": parsed,
            "enabled": True,
            "source": {
                "kind": "catalog",
                "url": preview["source_url"],
                "pin": preview["pin"],
                "license": preview["license"],
                "version": parsed["version"],
                "sha256": parsed["sha256"],
            },
        }
        self._entries[name] = entry
        try:
            if parsed["allowed_tools"]:
                self._register_skill(entry)
            self._save()
        except Exception as exc:  # noqa: BLE001 - install rolls back cleanly
            self._entries.pop(name, None)
            try:
                if parsed["allowed_tools"]:
                    self._unregister_skill(name)
            except Exception:  # noqa: BLE001
                pass
            return {"status": "install_failed",
                    "reason": "catalog_install_failed:%s" % type(exc).__name__,
                    "installed": False, "skill": None, "preview": preview}
        self._log("skill_installed", skill=name, version=parsed["version"],
                  sha256=parsed["sha256"], license=preview["license"],
                  pin=preview["pin"])
        return {"status": "installed", "reason": "ok", "installed": True,
                "skill": self._public(entry), "preview": preview}
