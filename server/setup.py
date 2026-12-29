"""Zero-dependency client setup generator for specself-local.

Inspects only directory entry names when expanding globs or bare filenames:
never reads private Markdown note contents, never follows symlinks/junctions,
never touches `.sensitive/`, and never prints unselected filenames.
"""
from __future__ import annotations

from fnmatch import fnmatchcase
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
from typing import Sequence

try:
    from . import confined
    from .corpus import (
        CorpusError,
        ExposurePolicy,
        MAX_SELECTIONS,
        _DEVICE,
        _FLAT_HORIZONS,
        _SLUG,
        _selector,
        load_policy_file,
    )
    from ._vendor.kit_validate import DOMAIN_ENUM
except ImportError:  # Direct script invocation fallback.
    import confined
    from corpus import (
        CorpusError,
        ExposurePolicy,
        MAX_SELECTIONS,
        _DEVICE,
        _FLAT_HORIZONS,
        _SLUG,
        _selector,
        load_policy_file,
    )
    from _vendor.kit_validate import DOMAIN_ENUM

VALID_CLIENTS = ("codex", "claude-code", "cursor", "claude-desktop", "generic", "policy")
VALID_LAUNCHERS = ("uvx", "specself")
VALID_LAYOUTS = ("auto", "flat", "starter")
DEFAULT_POLICY_FILENAME = "specself-policy.json"

_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$", re.ASCII)
_SINGLETONS = ("vision.md", "aspirational.md")
_HORIZON_DIRS = ("goals", "areas", "projects", "habits", "journal")
_GLOB_CHARS = frozenset("*?[")
_WIN_REPARSE_OR_CLOUD = 0x400 | 0x1000 | 0x40000 | 0x400000


class SetupError(ValueError):
    """Actionable, privacy-safe setup failure (no note contents or unselected paths)."""

    def __init__(self, message: str, *, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


def _is_link_or_reparse(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    if getattr(st, "st_file_attributes", 0) & _WIN_REPARSE_OR_CLOUD:
        return True
    return False


def _resolve_corpus_paths(corpus_arg: Path, layout: str) -> tuple[Path, Path, Path]:
    """Return (corpus_base, mcp_root, scan_dir) without following symlinks."""
    if layout not in VALID_LAYOUTS:
        raise SetupError("Layout must be auto, flat, or starter.")
    raw = os.fspath(corpus_arg)
    if not raw or "\x00" in raw:
        raise SetupError("Corpus path is invalid.")
    base = Path(os.path.abspath(raw))
    if any(part.lower() == ".sensitive" for part in base.parts):
        raise SetupError("Refused: corpus path targets a restricted directory.")
    if not base.exists() or not base.is_dir() or _is_link_or_reparse(base):
        raise SetupError("Corpus directory must be an existing local non-symlinked directory.")

    if layout == "starter":
        if base.name == "your-life":
            mcp_root, scan_dir = base.parent, base
        else:
            mcp_root, scan_dir = base, base / "your-life"
    elif layout == "flat":
        mcp_root, scan_dir = base, base
    else:
        nested = base / "your-life"
        has_flat = any(
            (base / name).exists() and not _is_link_or_reparse(base / name)
            for name in ("principles", "goals", "areas", "projects", "habits", "journal", "vision.md", "aspirational.md")
        )
        if nested.is_dir() and not _is_link_or_reparse(nested) and not has_flat:
            mcp_root, scan_dir = nested, nested
        else:
            mcp_root, scan_dir = base, base

    if not scan_dir.exists() or not scan_dir.is_dir() or _is_link_or_reparse(scan_dir):
        raise SetupError("Corpus directory could not be resolved safely.")
    try:
        confined.read_selected(scan_dir, [])
    except confined.ConfinedError as exc:
        raise SetupError(str(exc), hint=exc.hint) from None
    return base, mcp_root, scan_dir


def _normalize_pattern(raw: str) -> str:
    if not isinstance(raw, str):
        raise SetupError("Selection pattern must be a string.")
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if text.startswith("your-life/"):
        text = text[len("your-life/"):]
    if not text or len(text) > 240 or "\x00" in text or text.startswith("/") or ":" in text:
        raise SetupError("Unsupported selection pattern.")
    parts = text.split("/")
    if any(part in ("", ".", "..", ".sensitive") for part in parts):
        raise SetupError("Unsupported selection pattern: forbidden path segment.")
    return text


def _is_canonical_selector(value: str) -> bool:
    try:
        _selector(value)
        return True
    except CorpusError:
        return False


def _discover_valid_selectors(scan_dir: Path) -> list[str]:
    """Discover valid SpecSelf relative selectors under scan_dir without reading file contents."""
    candidates: list[str] = []

    for singleton in _SINGLETONS:
        p = scan_dir / singleton
        if p.exists() and not _is_link_or_reparse(p) and p.is_file():
            candidates.append(singleton)

    principles_dir = scan_dir / "principles"
    if principles_dir.is_dir() and not _is_link_or_reparse(principles_dir):
        for domain in sorted(DOMAIN_ENUM):
            ddir = principles_dir / domain
            if not ddir.is_dir() or _is_link_or_reparse(ddir):
                continue
            for entry in sorted(ddir.iterdir(), key=lambda p: p.name):
                if _is_link_or_reparse(entry) or not entry.is_file():
                    continue
                if entry.name in ("README.md", ".gitkeep") or entry.suffix != ".md":
                    continue
                rel = f"principles/{domain}/{entry.name}"
                if _is_canonical_selector(rel):
                    candidates.append(rel)

    for horizon in _HORIZON_DIRS:
        hdir = scan_dir / horizon
        if not hdir.is_dir() or _is_link_or_reparse(hdir):
            continue
        for entry in sorted(hdir.iterdir(), key=lambda p: p.name):
            if _is_link_or_reparse(entry) or not entry.is_file():
                continue
            if entry.name in ("README.md", ".gitkeep") or entry.suffix != ".md":
                continue
            rel = f"{horizon}/{entry.name}"
            if _is_canonical_selector(rel):
                candidates.append(rel)

    return candidates


def resolve_selections(scan_dir: Path, patterns: Sequence[str]) -> list[str]:
    """Resolve explicit selectors, unique bare filenames, or globs without leaking unselected files."""
    if not patterns:
        raise SetupError("At least one --select pattern is required.")

    discovered: list[str] | None = None

    def get_discovered() -> list[str]:
        nonlocal discovered
        if discovered is None:
            discovered = _discover_valid_selectors(scan_dir)
        return discovered

    resolved: list[str] = []
    seen: set[str] = set()

    for raw in patterns:
        pat = _normalize_pattern(raw)
        has_glob = any(ch in pat for ch in _GLOB_CHARS)
        if has_glob:
            candidates = get_discovered()
            if "/" in pat:
                matches = [c for c in candidates if fnmatchcase(c, pat)]
            else:
                matches = [c for c in candidates if fnmatchcase(PurePosixPath(c).name, pat)]
            if not matches:
                raise SetupError("No valid SpecSelf Markdown files matched the selection pattern.")
            for item in matches:
                if item not in seen:
                    seen.add(item)
                    resolved.append(item)
            continue

        if _is_canonical_selector(pat):
            if pat not in seen:
                seen.add(pat)
                resolved.append(pat)
            continue

        # Support bare filename shorthand (e.g. goal-alpha.md -> goals/goal-alpha.md)
        # when it resolves uniquely inside a valid SpecSelf folder.
        if "/" not in pat and pat.endswith(".md"):
            stem = pat[:-3]
            if not _SLUG.fullmatch(stem) or _DEVICE.fullmatch(stem):
                raise SetupError(
                    "Unsupported selector filename; stems must be lowercase ASCII "
                    "[a-z0-9][a-z0-9_-]* and not a reserved device name."
                )
            candidates = get_discovered()
            matches = [c for c in candidates if PurePosixPath(c).name == pat]
            if len(matches) == 1:
                if matches[0] not in seen:
                    seen.add(matches[0])
                    resolved.append(matches[0])
                continue
            if len(matches) > 1:
                raise SetupError(
                    "Selected filename matches multiple SpecSelf folders; "
                    "pass the relative path (for example goals/<slug>.md or principles/<domain>/<slug>.md)."
                )
            raise SetupError(
                "Selected filename was not found under a supported SpecSelf folder "
                "(vision.md, aspirational.md, principles/<domain>/, goals/, areas/, projects/, habits/, or journal/)."
            )

        raise SetupError(
            "Unsupported selector; expected vision.md, aspirational.md, "
            "principles/<domain>/<slug>.md, (goals|areas|projects|habits|journal)/<slug>.md, "
            "a unique Markdown filename, or a glob pattern."
        )

    if len(resolved) > MAX_SELECTIONS:
        raise SetupError(f"Too many selected files ({len(resolved)}); maximum is {MAX_SELECTIONS}.")
    return resolved


def build_policy_manifest(
    selectors: Sequence[str],
    *,
    layout: str = "auto",
    journal_days: int | None = None,
    journal_since: str | None = None,
) -> dict[str, object]:
    """Build a specself-local v1 policy manifest."""
    manifest: dict[str, object] = {
        "version": 1,
        "layout": layout,
        "allow": list(selectors),
    }
    if journal_days is not None:
        manifest["journal_days"] = journal_days
    elif journal_since is not None:
        manifest["journal_since"] = journal_since
    return manifest


def build_mcp_command(
    mcp_root: Path,
    *,
    policy_file: Path,
    launcher: str = "uvx",
    specself_bin: str | None = None,
    layout: str = "auto",
) -> tuple[str, list[str]]:
    """Build (command, args) matching specself-starter/scripts/mcp-config.py."""
    if specself_bin:
        command = specself_bin.replace("\\", "/")
        args = ["mcp", mcp_root.as_posix()]
    elif launcher == "uvx":
        command = "uvx"
        args = ["--from", "specself-local", "specself", "mcp", mcp_root.as_posix()]
    elif launcher == "specself":
        command = "specself"
        args = ["mcp", mcp_root.as_posix()]
    else:
        raise SetupError("Launcher must be uvx or specself.")

    args.extend(["--policy-file", policy_file.as_posix()])
    if layout != "auto":
        args.extend(["--layout", layout])
    return command, args


def render_client_config(
    client: str,
    *,
    server_name: str,
    command: str,
    args: Sequence[str],
    policy_manifest: dict[str, object],
) -> tuple[str, str | None, str]:
    """Return (config_snippet, cli_command_or_none, config_target_hint)."""
    if client == "policy":
        return json.dumps(policy_manifest, indent=2) + "\n", None, DEFAULT_POLICY_FILENAME

    if client == "codex":
        lines = [
            f"[mcp_servers.{server_name}]",
            f"command = {json.dumps(command)}",
        ]
        if args:
            lines.append("args = [")
            for item in args:
                lines.append(f"  {json.dumps(item)},")
            lines.append("]")
        else:
            lines.append("args = []")
        toml_snippet = "\n".join(lines) + "\n"
        cli_cmd = shlex.join(["codex", "mcp", "add", server_name, "--", command, *args])
        return toml_snippet, cli_cmd, "~/.codex/config.toml"

    mcp_json = json.dumps(
        {
            "mcpServers": {
                server_name: {
                    "command": command,
                    "args": list(args),
                }
            }
        },
        indent=2,
    ) + "\n"

    if client == "claude-code":
        cli_cmd = shlex.join(
            ["claude", "mcp", "add", "--transport", "stdio", server_name, "--", command, *args]
        )
        return mcp_json, cli_cmd, ".mcp.json"

    if client == "cursor":
        return mcp_json, None, ".cursor/mcp.json"

    if client in ("claude-desktop", "generic"):
        return mcp_json, None, "mcp.json"

    raise SetupError(f"Unsupported client: {client}")


def _validate_managed_path(path: Path, *, kind: str = "path") -> Path:
    raw = os.fspath(path)
    if not raw or "\x00" in raw:
        raise SetupError(f"Invalid {kind}.")
    raw_parts = raw.replace("\\", "/").split("/")
    if ".." in raw_parts:
        raise SetupError(f"Refused: {kind} must not contain parent traversal segments.")
    if any(part.lower() == ".sensitive" for part in raw_parts):
        raise SetupError(f"Refused: {kind} targets a restricted directory.")
    absolute = Path(os.path.abspath(raw))
    if any(part.lower() == ".sensitive" for part in absolute.parts):
        raise SetupError(f"Refused: {kind} targets a restricted directory.")
    if absolute.name.split(".")[0].lower() in confined._RESERVED:
        raise SetupError(f"Refused: {kind} uses a reserved device filename.")
    # Reject symlinks/junctions on any existing ancestor or the target itself.
    for ancestor in [absolute, *absolute.parents]:
        if ancestor.exists() or ancestor.is_symlink():
            if _is_link_or_reparse(ancestor):
                raise SetupError(f"Refused: {kind} traverses a symlink, junction, or reparse point.")
    return absolute


def _validate_output_path(path: Path) -> Path:
    return _validate_managed_path(path, kind="output path")


def _safe_write_text(path: Path, content: str, *, force: bool) -> None:
    target = _validate_output_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Re-verify ancestors after mkdir.
    _validate_output_path(target)
    data = content.encode("utf-8")

    if not force:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        try:
            fd = os.open(target, flags, 0o644)
        except FileExistsError:
            raise SetupError(
                "Refusing to overwrite existing file; pass --force to overwrite."
            ) from None
        except OSError:
            raise SetupError("Could not write output file safely.") from None
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        return

    # --force path: either exclusively create or safely replace an existing regular file.
    try:
        before = target.lstat()
    except FileNotFoundError:
        _safe_write_text(target, content, force=False)
        return
    if stat.S_ISLNK(before.st_mode) or getattr(before, "st_file_attributes", 0) & _WIN_REPARSE_OR_CLOUD:
        raise SetupError("Refusing to overwrite a symlink, junction, or reparse point.")
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise SetupError("Refusing to overwrite a non-regular or hardlinked file.")

    flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(target, flags)
    except OSError:
        raise SetupError("Could not open existing file safely for overwrite.") from None
    with os.fdopen(fd, "wb") as stream:
        opened = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
        ):
            raise SetupError("Target file changed during overwrite; aborted safely.")
        stream.truncate(0)
        stream.write(data)


def run_setup(
    *,
    corpus: str,
    select: Sequence[str] = (),
    policy_file: str | None = None,
    client: str = "generic",
    launcher: str = "uvx",
    specself_bin: str | None = None,
    server_name: str = "specself",
    layout: str = "auto",
    journal_days: int | None = None,
    journal_since: str | None = None,
    write: bool = False,
    force: bool = False,
    config_file: str | None = None,
) -> dict[str, object]:
    """Execute setup logic and return structured result without reading private notes."""
    if client not in VALID_CLIENTS:
        raise SetupError(f"Unsupported client '{client}'.")
    if launcher not in VALID_LAUNCHERS:
        raise SetupError(f"Unsupported launcher '{launcher}'.")
    if not _SERVER_NAME_RE.fullmatch(server_name):
        raise SetupError("Invalid --server-name; use ASCII letters, digits, '-' or '_'.")
    if journal_days is not None and journal_since is not None:
        raise SetupError("Cannot specify both --journal-days and --journal-since.")

    corpus_base, mcp_root, scan_dir = _resolve_corpus_paths(Path(corpus), layout)
    validated_policy_path = (
        _validate_managed_path(Path(policy_file), kind="policy path")
        if policy_file is not None
        else None
    )
    config_path = (
        _validate_managed_path(Path(config_file), kind="config path")
        if config_file is not None
        else None
    )

    if select:
        selectors = resolve_selections(scan_dir, select)
        effective_layout = layout
        effective_journal_days = journal_days
        effective_journal_since = journal_since
        policy_path = (
            validated_policy_path
            if validated_policy_path is not None
            else _validate_managed_path(corpus_base / DEFAULT_POLICY_FILENAME, kind="policy path")
        )
        should_write_policy = write
    elif validated_policy_path is not None:
        try:
            loaded = load_policy_file(validated_policy_path)
        except CorpusError as exc:
            raise SetupError(str(exc), hint=exc.hint) from None
        selectors = list(loaded.allow)
        effective_layout = layout if layout != "auto" else (loaded.layout or "auto")
        effective_journal_days = journal_days if journal_days is not None else loaded.journal_days
        effective_journal_since = journal_since if journal_since is not None else loaded.journal_since
        if journal_days is not None:
            effective_journal_since = None
        elif journal_since is not None:
            effective_journal_days = None
        policy_path = validated_policy_path
        should_write_policy = False
    else:
        raise SetupError(
            "Explicit selection required: pass --select <path-or-glob> or an existing --policy-file PATH."
        )

    # Validate final selection and journal boundaries with the exact runtime policy engine.
    try:
        ExposurePolicy(
            selectors,
            effective_journal_since,
            journal_days=effective_journal_days,
        )
    except CorpusError as exc:
        if any(s.startswith("journal/") for s in selectors) and effective_journal_days is None and effective_journal_since is None:
            raise SetupError(
                "Journal files were selected; pass --journal-days N or --journal-since YYYY-MM-DD."
            ) from None
        raise SetupError(str(exc), hint=exc.hint) from None

    policy_manifest = build_policy_manifest(
        selectors,
        layout=effective_layout,
        journal_days=effective_journal_days,
        journal_since=effective_journal_since,
    )
    policy_text = json.dumps(policy_manifest, indent=2) + "\n"

    command, cmd_args = build_mcp_command(
        mcp_root,
        policy_file=policy_path,
        launcher=launcher,
        specself_bin=specself_bin,
        layout=effective_layout,
    )
    config_snippet, cli_command, config_target = render_client_config(
        client,
        server_name=server_name,
        command=command,
        args=cmd_args,
        policy_manifest=policy_manifest,
    )

    policy_written = False
    config_written = False

    if write:
        if should_write_policy:
            _safe_write_text(policy_path, policy_text, force=force)
            policy_written = True
        if config_path is not None:
            _safe_write_text(config_path, config_snippet, force=force)
            config_written = True

    return {
        "dry_run": not write,
        "client": client,
        "launcher": launcher,
        "server_name": server_name,
        "corpus": mcp_root.as_posix(),
        "policy_file": policy_path.as_posix(),
        "policy_written": policy_written,
        "config_file": config_path.as_posix() if config_path is not None else None,
        "config_written": config_written,
        "selected_count": len(selectors),
        "policy": policy_manifest,
        "command": command,
        "args": cmd_args,
        "config_target": config_target,
        "config_snippet": config_snippet,
        "cli_command": cli_command,
    }


def format_setup_output(result: dict[str, object], *, as_json: bool = False) -> str:
    """Format setup output for stdout without leaking any note contents or unselected files."""
    if as_json:
        return json.dumps(result, indent=2, ensure_ascii=True, allow_nan=False) + "\n"

    client = str(result["client"])
    if client == "policy":
        return json.dumps(result["policy"], indent=2, ensure_ascii=True, allow_nan=False) + "\n"

    lines: list[str] = []
    if result["dry_run"]:
        lines.append("# Dry run (no files written; pass --write to save policy)")
    else:
        if result["policy_written"]:
            lines.append(f"# Wrote policy: {result['policy_file']}")
        else:
            lines.append(f"# Using policy: {result['policy_file']}")
        if result["config_written"] and result["config_file"]:
            lines.append(f"# Wrote client config: {result['config_file']}")

    count = result["selected_count"]
    noun = "file" if count == 1 else "files"
    lines.append(f"# Policy file: {result['policy_file']} ({count} selected {noun})")

    if result["dry_run"] and not result["policy_written"]:
        lines.append("# Policy JSON preview:")
        lines.append(json.dumps(result["policy"], indent=2, ensure_ascii=True, allow_nan=False))

    lines.append("")
    if client == "codex":
        lines.append(f"# Codex CLI ({result['config_target']}):")
        lines.append(str(result["config_snippet"]).rstrip("\n"))
        if result["cli_command"]:
            lines.append("")
            lines.append("# Or register via Codex CLI:")
            lines.append(str(result["cli_command"]))
    elif client == "claude-code":
        if result["cli_command"]:
            lines.append("# Claude Code CLI:")
            lines.append(str(result["cli_command"]))
            lines.append("")
        lines.append(f"# Or save to {result['config_target']}:")
        lines.append(str(result["config_snippet"]).rstrip("\n"))
    elif client == "cursor":
        lines.append(f"# Cursor ({result['config_target']}):")
        lines.append(str(result["config_snippet"]).rstrip("\n"))
    else:
        lines.append(f"# MCP client config ({result['config_target']}):")
        lines.append(str(result["config_snippet"]).rstrip("\n"))

    return "\n".join(lines) + "\n"
