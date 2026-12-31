#!/usr/bin/env python3
"""Offline SSLF-4 candidate gate. Nothing is uploaded or published."""
from __future__ import annotations

import base64
import configparser
import csv
from email.parser import BytesParser
import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
import zlib

NAME = "specself_local"
VERSION = "0.3.3"
PREFIX = f"{NAME}-{VERSION}"
DIST_INFO = f"{PREFIX}.dist-info"
SOURCE_COMMIT = "5b22bd90801c4964657d7453def715d19aa7fb7c"
UPSTREAM_HASHES = {
    "kit_validate.py": "57f86a292ff1a2b969eb4f24b82b5ba69d21f0be253cd0f656c612f95591f4b7",
    "LICENSE": "cda1cba7fbbdb3bebea5a54986d4010a2e3502aaecfb0409b8bc18f94fefb80a",
    "templates/principle.md": "3107e70d0dbba177f2f86ee4886e56eae63dff75c277c89e7625fbc9d563e6d1",
    "templates/vision.md": "3e78212bfeb3d49bf631a0f0292b5a812976f5c8f187c38be40c8e1ac9330b4b",
    "templates/journal-entry.md": "1433d768f12d18418870c810efaf793cf0fc16678d0e0f4cf0311749b4ebd561",
}
# Intentional exact files, never globbed from the checkout or inferred from Git.
PACKAGE_FILES = frozenset({
    "server/__init__.py", "server/__main__.py", "server/cli.py",
    "server/confined.py", "server/corpus.py", "server/setup.py",
    "server/snapshot.py", "server/tools_corpus.py", "server/mcp_server.py",
    "server/stdio_server.py",
    "server/_vendor/__init__.py", "server/_vendor/kit_validate.py",
    "server/_vendor/provenance.json", "server/_vendor/LICENSE",
    "server/_vendor/templates/principle.md", "server/_vendor/templates/vision.md",
    "server/_vendor/templates/journal-entry.md",
})
PUBLIC_MIRROR_EXTRAS = frozenset({
    ".gitignore", ".gitattributes",
    "server.json",
    "docs/002-local-contract.md", "docs/release.md",
    "scripts/pypi_canary.py", "scripts/release_check.py",
    "tests/test_cli.py", "tests/test_confined.py", "tests/test_distribution.py",
    "tests/test_local_policy.py", "tests/test_mcp_protocol.py",
    "tests/test_pypi_canary.py", "tests/test_server_manifest.py",
    "tests/test_setup.py",
    ".github/workflows/ci.yml", ".github/workflows/publish.yml",
    ".github/workflows/pypi-canary.yml",
})
SOURCE_FILES = PACKAGE_FILES | PUBLIC_MIRROR_EXTRAS | {
    "pyproject.toml", "MANIFEST.in", "README.md", "LICENSE", "NOTICE",
}
EGG_FILES = frozenset(f"{NAME}.egg-info/{name}" for name in (
    "PKG-INFO", "SOURCES.txt", "dependency_links.txt", "entry_points.txt", "top_level.txt", "requires.txt"))
SDIST_FILES = SOURCE_FILES | EGG_FILES | {"PKG-INFO", "setup.cfg"}
WHEEL_FILES = frozenset(p.replace("server/", "specself/", 1) for p in PACKAGE_FILES) | {
    f"{DIST_INFO}/{name}" for name in (
        "METADATA", "WHEEL", "entry_points.txt", "top_level.txt", "RECORD",
        "licenses/LICENSE", "licenses/NOTICE")}
# Minimum installed build-tool versions; avoids brittle drift across current releases.
MIN_BUILD_TOOLS = {
    "build": (1, 0),
    "setuptools": (77, 0),
    "packaging": (23, 0),
    "pyproject-hooks": (1, 0),
}
EXPECTED_MCP_TOOLS = frozenset({
    "get_principles", "get_principle", "get_vision", "recent_journal",
    "get_goals", "get_goal", "get_areas", "get_area",
    "get_projects", "get_project", "get_habits", "get_habit",
    "get_coherence", "get_snapshot_status",
})
EXPECTED_CLASSIFIERS = frozenset({
    "Programming Language :: Python :: 3",
    "Programming Language :: Python :: 3.11",
    "Programming Language :: Python :: 3.12",
    "Programming Language :: Python :: 3.13",
})
MAX_FILE = 256 * 1024
MAX_TOTAL = 4 * 1024 * 1024
MAX_ARCHIVE = 8 * 1024 * 1024
MAX_MEMBERS = 128
SECRET_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----",
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})",
    r"\b(?:aws_secret_access_key|api[_-]?key|access[_-]?token|password)\s*[:=]\s*['\"]?[^\s'\"]{8,}",
    r"\bSYNTHETIC_" + r"SECRET_MARKER\b",
    r"[A-Z]:[/\x5c]+(?:Users|Documents and Settings)[/\x5c]+[^\s/\x5c]+",
    r"/(?:home|Users)/[^\s/]+",
    r"\x5c\x5c[^\s\x5c]+\x5c[^\s\x5c]+",
))


class ReleaseError(Exception):
    """Bounded diagnostic with no source content or private paths."""


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def scan_content(data):
    require(len(data) <= MAX_FILE, "file size limit exceeded")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ReleaseError("non-UTF-8 payload") from None
    require("\x00" not in text, "binary payload forbidden")
    # JSON and Python documentation often escape Windows separators.
    require(not any(p.search(text) for p in SECRET_PATTERNS), "sensitive content detected")


def safe_name(name):
    require(isinstance(name, str) and 0 < len(name) <= 240, "invalid member path")
    require(bool(re.fullmatch(r"[A-Za-z0-9_.\-/]+", name)), "invalid member path")
    parts = name.split("/")
    require(all(p not in ("", ".", "..") and not p.endswith(".") for p in parts), "invalid member path")
    require(all(not re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", p, re.I) for p in parts), "invalid member path")
    return name


def check_zip_envelope(raw, archive):
    """Reject prefixes, appendices and hidden bytes that ZipFile otherwise ignores."""
    require(len(raw) >= 22, "invalid ZIP envelope")
    end = struct.unpack("<4s4H2IH", raw[-22:])
    require(end[0] == b"PK\x05\x06" and end[1:3] == (0, 0) and end[3] == end[4] == len(archive.infolist()) and end[7] == 0, "invalid ZIP envelope")
    central_size, central_offset = end[5:7]
    require(central_offset + central_size == len(raw) - 22, "unlisted ZIP bytes")
    offset, calculated_central = 0, 0
    for item in archive.infolist():
        require(item.header_offset == offset, "unlisted ZIP bytes")
        require(offset + 30 <= len(raw), "invalid ZIP envelope")
        header = struct.unpack("<4s5H3I2H", raw[offset:offset + 30])
        require(header[0] == b"PK\x03\x04" and header[2] == item.flag_bits and not header[2] & ~0x800, "unsupported ZIP flags")
        require(header[3] == item.compress_type and item.compress_type in (0, 8), "unsupported ZIP compression")
        require(header[6:9] == (item.CRC, item.compress_size, item.file_size) and header[10] == 0, "invalid ZIP member metadata")
        require(not item.extra and not item.comment, "archive extra metadata forbidden")
        filename = item.orig_filename.encode("utf-8" if item.flag_bits & 0x800 else "cp437")
        start = offset + 30 + header[9]
        require(raw[offset + 30:start] == filename, "ZIP filename mismatch")
        offset = start + item.compress_size
        require(offset <= central_offset, "invalid ZIP member extent")
        require(item.file_size <= MAX_FILE, "file size limit exceeded")
        if item.compress_type == 8:
            decoder = zlib.decompressobj(-15)
            expanded = decoder.decompress(raw[start:offset], MAX_FILE + 1)
            require(len(expanded) == item.file_size and decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail, "unlisted compressed member bytes")
        else:
            require(item.compress_size == item.file_size, "invalid stored member size")
        calculated_central += 46 + len(filename)
    require(offset == central_offset and calculated_central == central_size, "unlisted ZIP bytes")


def read_gzip(raw, path):
    require(len(raw) >= 18 and raw[:3] == b"\x1f\x8b\x08" and raw[3] in (0, 8), "unsupported gzip metadata")
    if raw[3] == 8:
        end = raw.find(b"\x00", 10, 251)
        require(end != -1 and raw[10:end] == Path(path).name.removesuffix(".gz").encode("ascii"), "unexpected gzip filename")
    decoder = zlib.decompressobj(31)
    expanded = decoder.decompress(raw, MAX_ARCHIVE + 1)
    require(len(expanded) <= MAX_ARCHIVE, "archive expansion limit exceeded")
    require(decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail, "unlisted gzip bytes")
    return expanded


def inspect_archive(path, allowed, *, required=None):
    """Return audited regular-file bytes; callers never extract untrusted members."""
    allowed = frozenset(safe_name(p) for p in allowed)
    required = allowed if required is None else frozenset(required)
    require(required <= allowed, "invalid archive policy")
    directories = {str(parent) for p in allowed for parent in PurePosixPath(p).parents if str(parent) != "."}
    result, seen = {}, set()
    total = 0

    def accept(name, is_dir, size, reader):
        nonlocal total
        safe_name(name)
        require(name.casefold() not in seen, "duplicate member")
        seen.add(name.casefold())
        require(len(seen) <= MAX_MEMBERS, "member count limit exceeded")
        if is_dir:
            require(name in directories and size == 0, "unexpected member directory")
            return
        require(name in allowed, "unexpected member")
        require(0 <= size <= MAX_FILE, "file size limit exceeded")
        total += size
        require(total <= MAX_TOTAL, "archive expansion limit exceeded")
        data = reader(MAX_FILE + 1)
        require(len(data) == size, "member size mismatch")
        scan_content(data)
        result[name] = data

    try:
        raw = read_regular(Path(path), MAX_ARCHIVE)
        if str(path).endswith((".zip", ".whl")):
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                require(not archive.comment, "archive comments forbidden")
                require(len(archive.infolist()) <= MAX_MEMBERS, "member count limit exceeded")
                check_zip_envelope(raw, archive)
                for item in archive.infolist():
                    safe_name(item.orig_filename.removesuffix("/") if item.is_dir() else item.orig_filename)
                    require(not item.flag_bits & 1, "encrypted member forbidden")
                    require(not item.comment and not item.extra, "archive extra metadata forbidden")
                    mode = stat.S_IFMT(item.external_attr >> 16)
                    directory = item.is_dir()
                    require(mode in ((0, stat.S_IFDIR) if directory else (0, stat.S_IFREG)), "non-regular archive member")
                    require(not item.external_attr & 0x400, "reparse archive member forbidden")
                    with archive.open(item) as stream:
                        accept(item.filename[:-1] if directory else item.filename, directory, item.file_size, stream.read)
        elif str(path).endswith(".tar.gz"):
            tar_bytes = read_gzip(raw, path)
            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as archive:
                for item in archive:
                    require(item.isdir() or item.isreg(), "non-regular archive member")
                    require(not item.linkname and not item.issparse(), "linked or sparse member forbidden")
                    require(set(item.pax_headers) <= {"mtime"}, "archive extra metadata forbidden")
                    require(all(len(value) <= 32 and re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value) for value in item.pax_headers.values()), "invalid tar timestamp metadata")
                    for value in (item.uname, item.gname):
                        scan_content(value.encode("utf-8"))
                    if item.isdir():
                        accept(item.name.removesuffix("/"), True, item.size, None)
                    else:
                        with archive.extractfile(item) as stream:
                            accept(item.name, False, item.size, stream.read)
                require(not any(tar_bytes[archive.offset:]), "unlisted tar bytes")
        else:
            raise ReleaseError("unsupported archive format")
    except (OSError, ValueError, EOFError, tarfile.TarError, zipfile.BadZipFile, RuntimeError, struct.error, zlib.error):
        raise ReleaseError("unreadable archive") from None
    require(required <= result.keys(), "missing required member")
    return result


def read_regular(path, limit=MAX_FILE):
    """Snapshot only regular, single-link input files; reject reparse ancestry."""
    path = path.absolute()
    try:
        parents = [path, *path.parents]
        before = [p.lstat() for p in parents]
        require(all(not stat.S_ISLNK(s.st_mode) and not getattr(s, "st_file_attributes", 0) & 0x400 for s in before), "linked source forbidden")
        require(stat.S_ISREG(before[0].st_mode) and before[0].st_nlink == 1, "non-regular or hardlinked source")
        require(before[0].st_size <= limit, "file size limit exceeded")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            require((opened.st_dev, opened.st_ino) == (before[0].st_dev, before[0].st_ino), "source changed during read")
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
        key = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_nlink)
        cross = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_nlink)
        identity = lambda s: (s.st_dev, s.st_ino, s.st_mode, getattr(s, "st_file_attributes", 0))
        require(
            key(before[0]) == key(path.lstat())
            and key(opened) == key(after)
            and cross(before[0]) == cross(after)
            and all(identity(s) == identity(p.lstat()) for p, s in zip(parents[1:], before[1:])),
            "source changed during read",
        )
        require(len(data) == after.st_size and len(data) <= limit, "file size limit exceeded")
        return data
    except OSError:
        raise ReleaseError("missing or inaccessible required input") from None


def verify_provenance(files, prefix="server/_vendor/"):
    for name, expected in UPSTREAM_HASHES.items():
        require(hashlib.sha256(files.get(prefix + name, b"")).hexdigest() == expected, "upstream byte provenance mismatch")
    try:
        provenance = json.loads(files[prefix + "provenance.json"])
    except (KeyError, ValueError):
        raise ReleaseError("missing or invalid validator provenance") from None
    require(provenance == {"source_commit": SOURCE_COMMIT, "source_path": "specself-starter/scripts/validate.py", "sha256": UPSTREAM_HASHES["kit_validate.py"]}, "validator provenance mismatch")


def stage_source(root, stage):
    missing = sorted(p for p in SOURCE_FILES if not (root / p).exists())
    require(not missing, "integration pending: missing allowlisted inputs: " + ", ".join(missing))
    files = {name: read_regular(root / name) for name in sorted(SOURCE_FILES)}
    for name, data in files.items():
        try:
            scan_content(data)
        except ReleaseError as exc:
            raise ReleaseError(f"{name}: {exc}") from None
    require(sum(map(len, files.values())) <= MAX_TOTAL, "source size limit exceeded")
    verify_provenance(files)
    require(hashlib.sha256(files["LICENSE"]).hexdigest() == UPSTREAM_HASHES["LICENSE"], "candidate MIT license mismatch")
    require(files["server/_vendor/LICENSE"] in files["NOTICE"], "upstream MIT notice missing")
    config = tomllib.loads(files["pyproject.toml"].decode())
    project = config.get("project", {})
    require(project.get("name") == "specself-local" and project.get("version") == VERSION, "project identity mismatch")
    require(project.get("requires-python") == ">=3.11" and project.get("dependencies", []) == [] and not project.get("dynamic"), "runtime dependency or dynamic metadata forbidden")
    require(config.get("build-system", {}).get("build-backend") == "setuptools.build_meta" and not config.get("build-system", {}).get("backend-path"), "unexpected build backend")
    try:
        manifest = json.loads(files["server.json"].decode("utf-8"))
    except ValueError:
        raise ReleaseError("invalid server.json manifest") from None
    require(
        isinstance(manifest, dict)
        and manifest.get("name") == "ai.specself/specself-local"
        and manifest.get("version") == VERSION
        and isinstance(manifest.get("description"), str)
        and 1 <= len(manifest["description"]) <= 100
        and isinstance(manifest.get("packages"), list)
        and len(manifest["packages"]) >= 1
        and manifest["packages"][0].get("registryType") == "pypi"
        and manifest["packages"][0].get("identifier") == "specself-local"
        and manifest["packages"][0].get("version") == VERSION,
        "server.json manifest identity or version mismatch",
    )
    require("mcp-name: ai.specself/specself-local" in files["README.md"].decode("utf-8"), "README.md missing MCP registry mcp-name marker")
    write_files(stage, files)
    return files


def write_files(root, files):
    for name, data in files.items():
        destination = root / safe_name(name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)


def verify_current_source(root, source):
    require(all(read_regular(root / name) == data for name, data in source.items()), "source changed during release checks; rerun with a stable checkout")


def clean_env():
    # Explicit environment avoids credentials, PYTHONPATH, user site and pip config.
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR",
        # Python's Windows platform.machine() depends on these OS variables.
        "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432",
    }}
    env.update(PYTHONNOUSERSITE="1", PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_CONFIG_FILE=os.devnull, PYTHONUTF8="1", SOURCE_DATE_EPOCH="1791580800")
    return env


def run(command, cwd, *, stdin=None, timeout=120, label="candidate subprocess", env=None):
    try:
        process = subprocess.run(command, cwd=cwd, env=clean_env() if env is None else env, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise ReleaseError(label + " unavailable or timed out") from None
    require(process.returncode == 0, f"{label} failed (exit {process.returncode}; output withheld to avoid private paths)")
    require(len(process.stdout) <= MAX_TOTAL and len(process.stderr) <= MAX_TOTAL, "subprocess output limit exceeded")
    return process.stdout


def _version_tuple(raw):
    parts = re.findall(r"[0-9]+", raw or "")
    return tuple(int(p) for p in parts[:3])


def check_tooling():
    for package, minimum in MIN_BUILD_TOOLS.items():
        try:
            installed = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            installed = None
        min_text = ".".join(str(p) for p in minimum)
        require(installed is not None and _version_tuple(installed) >= minimum,
                f"offline build prerequisite: {package}>={min_text}")


def check_metadata(data):
    meta = BytesParser().parsebytes(data)
    require(meta.get_all("Name") == ["specself-local"] and meta.get_all("Version") == [VERSION], "distribution identity mismatch")
    development = {
        'build>=1.0; extra == "dev"', 'pytest>=8.0; extra == "dev"',
        'build==1.5.1; extra == "dev"', 'pytest==9.1.1; extra == "dev"',
    }
    require(meta.get_all("Requires-Python") == [">=3.11"] and set(meta.get_all("Requires-Dist", [])) <= development, "distribution runtime dependency forbidden")
    require(set(meta.get_all("License-File", [])) == {"LICENSE", "NOTICE"}, "distribution licenses missing")
    require(EXPECTED_CLASSIFIERS <= set(meta.get_all("Classifier", [])), "Python 3.11-3.13 classifiers missing")
    require("mcp-name: ai.specself/specself-local" in data.decode("utf-8"), "distribution metadata missing MCP registry mcp-name marker")


def verify_wheel(files, source):
    verify_provenance(files, "specself/_vendor/")
    for name in PACKAGE_FILES:
        require(files[name.replace("server/", "specself/", 1)] == source[name], "wheel source bytes changed")
    for name in ("LICENSE", "NOTICE"):
        require(files[f"{DIST_INFO}/licenses/{name}"] == source[name], "wheel license bytes changed")
    check_metadata(files[f"{DIST_INFO}/METADATA"])
    entry = configparser.ConfigParser()
    entry.read_string(files[f"{DIST_INFO}/entry_points.txt"].decode())
    require(entry.sections() == ["console_scripts"] and dict(entry["console_scripts"]) == {"specself": "specself.cli:main"}, "console entry point mismatch")
    record = f"{DIST_INFO}/RECORD"
    rows = list(csv.reader(io.StringIO(files[record].decode())))
    require(all(len(row) == 3 for row in rows), "invalid wheel RECORD")
    require(len(rows) == len(files) and {row[0] for row in rows} == files.keys(), "wheel RECORD members mismatch")
    for name, digest, size in rows:
        if name == record:
            require(not digest and not size, "invalid wheel RECORD self entry")
        else:
            actual = base64.urlsafe_b64encode(hashlib.sha256(files[name]).digest()).rstrip(b"=").decode()
            require(digest == "sha256=" + actual and size == str(len(files[name])), "wheel RECORD digest mismatch")


def smoke(wheel, work):
    work.mkdir()
    environment = work / "venv"
    run([sys.executable, "-I", "-m", "venv", str(environment)], work, label="fresh venv creation")
    scripts = environment / ("Scripts" if os.name == "nt" else "bin")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    command = scripts / ("specself.exe" if os.name == "nt" else "specself")
    # Python 3.11 seeds setuptools; remove it to expose hidden build-tool imports.
    run([str(python), "-I", "-m", "pip", "uninstall", "--yes", "setuptools"], work, label="remove venv bootstrap build dependency")
    run([str(python), "-I", "-m", "pip", "install", "--no-index", "--no-deps", "--no-compile", str(wheel)], work, label="offline wheel installation")
    run([str(python), "-I", "-c", "import importlib.metadata as m, pathlib, sys, specself; assert pathlib.Path(specself.__file__).is_relative_to(pathlib.Path(sys.prefix)); assert all('; extra == '+chr(34)+'dev'+chr(34) in r for r in (m.requires('specself-local') or [])); assert {d.metadata['Name'].lower() for d in m.distributions()} == {'pip', 'specself-local'}"], work, label="installed import and dependency isolation")
    corpus = work / "synthetic-corpus"
    run([str(command), "init", str(corpus)], work, label="installed init")
    require(not (corpus / "vision.md").exists() and not list((corpus / "principles").rglob("*.md")) and not list((corpus / "journal").rglob("*.md")), "init authored corpus content")
    for name, expected in UPSTREAM_HASHES.items():
        if name.startswith("templates/"):
            require(hashlib.sha256(read_regular(corpus / name)).hexdigest() == expected, "init template mismatch")
    fixtures = {
        "principles/core/synthetic-rule.md": "---\ntitle: Synthetic release test\nstatus: draft\nkind: aspirational\ndomain: core\nconfidence: low\nserves: []\ncreated: 2026-10-10\nlast_reviewed: 2026-10-10\nended_on:\nsupersedes: []\n---\n# SYNTHETIC_PRINCIPLE\n## Why\nExplicitly synthetic test.\n## Evidence\n## Falsification\nA synthetic counterexample.\n## Tensions\nNone in this synthetic test.\n",
        "vision.md": "---\nstatus: draft\nhorizon: 3-5yr\ncreated: 2026-10-10\nlast_reviewed: 2026-10-10\nended_on:\nsupersedes: []\n---\n# SYNTHETIC_VISION\nExplicitly synthetic release fixture.\n",
        "journal/synthetic-day.md": "---\ndate: 2026-10-10\ntier: daily\n---\n# SYNTHETIC_JOURNAL\nExplicitly synthetic release fixture.\n",
    }
    unselected = {
        "principles/core/unselected-rule.md": "---\ntitle: Unselected synthetic test\nstatus: draft\nkind: aspirational\ndomain: core\nconfidence: low\nserves: []\ncreated: 2026-10-10\nlast_reviewed: 2026-10-10\nended_on:\nsupersedes: []\n---\n# SYNTHETIC_UNSELECTED_PRINCIPLE\n## Why\nMust never be returned or exposed.\n## Evidence\n## Falsification\nA synthetic counterexample.\n## Tensions\nNone in this synthetic test.\n",
    }
    write_files(corpus, {k: v.encode() for k, v in (fixtures | unselected).items()})
    before = {p.relative_to(corpus).as_posix(): p.read_bytes() for p in corpus.rglob("*") if p.is_file()}
    options = [str(corpus)]
    for name in fixtures:
        options.extend(("--allow", name))
    options.extend(("--journal-since", "2026-10-10"))
    setup_preview = run(
        [str(command), "setup", "--corpus", str(corpus), "--select", "synthetic-rule.md", "--client", "codex"],
        work,
        label="installed setup dry-run",
    )
    require(b"[mcp_servers.specself]" in setup_preview, "setup dry-run missing codex snippet")
    require(b"SYNTHETIC_UNSELECTED_PRINCIPLE" not in setup_preview and b"unselected-rule" not in setup_preview and b"SYNTHETIC_PRINCIPLE" not in setup_preview, "setup leaked note content or unselected filename")
    require(not (corpus / "specself-policy.json").exists(), "setup dry-run wrote policy file")
    doctor = run([str(command), "doctor", *options], work, label="installed selected-scope doctor")
    require(b"SYNTHETIC_UNSELECTED_PRINCIPLE" not in doctor and b"unselected-rule" not in doctor, "doctor exposed unselected fixture")
    try:
        report = json.loads(doctor)
        require(
            isinstance(report, dict)
            and report.get("scope") == "selected-files"
            and report.get("valid") is True
            and report.get("files_checked") == 3
            and report.get("snapshot_file_count") == 3
            and isinstance(report.get("snapshot_loaded_at"), str)
            and "restart" in str(report.get("restart_hint", "")).lower(),
            "doctor selected-scope result mismatch",
        )
    except ValueError:
        raise ReleaseError("invalid doctor response") from None
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "synthetic-release-check", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    calls = [
        ("get_principles", {}),
        ("get_principle", {"id": "synthetic-rule"}),
        ("get_principle", {"id": "unselected-rule"}),
        ("get_vision", {}),
        ("recent_journal", {"limit": 1}),
        ("get_coherence", {}),
        ("get_snapshot_status", {}),
    ]
    requests.extend({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}} for i, (name, args) in enumerate(calls, 3))
    output = run([str(command), "mcp", *options], work, stdin=("\n".join(json.dumps(r) for r in requests) + "\n").encode(), timeout=30, label="installed MCP session")
    require(b"SYNTHETIC_UNSELECTED_PRINCIPLE" not in output and b"unselected-rule" not in output, "MCP exposed unselected fixture")
    try:
        lines = output.splitlines()
        require(len(lines) == 9 and all(len(line) + 1 <= 512 * 1024 for line in lines), "MCP framing mismatch")
        replies = [json.loads(line) for line in lines]
        require([r.get("id") for r in replies] == list(range(1, 10)), "MCP response lifecycle mismatch")
        require(all(r.get("jsonrpc") == "2.0" and "result" in r and "error" not in r for r in replies), "MCP response failed")
        require(replies[0]["result"]["protocolVersion"] == "2025-06-18", "MCP protocol mismatch")
        require(replies[0]["result"]["serverInfo"]["version"] == VERSION, "MCP server version mismatch")
        require("human decides" in replies[0]["result"].get("instructions", "").lower(), "MCP initialize instructions missing")
        listed = replies[1]["result"]["tools"]
        require({t["name"] for t in listed} == EXPECTED_MCP_TOOLS, "MCP tool surface mismatch")
        for reply in replies[2:]:
            require(not reply["result"].get("isError", False) and reply["result"].get("content"), "MCP tool call failed")
        require([p["id"] for p in replies[2]["result"]["structuredContent"]["principles"]] == ["synthetic-rule"], "MCP selected principles mismatch")
        require("SYNTHETIC_PRINCIPLE" in json.dumps(replies[3]["result"]), "MCP selected principle content missing")
        require(replies[4]["result"]["structuredContent"] == {"available": False}, "MCP unselected principle exposed")
        for reply, marker in zip(replies[5:7], ("SYNTHETIC_VISION", "SYNTHETIC_JOURNAL")):
            require(marker in json.dumps(reply["result"]), "MCP selected content missing")
        require(replies[7]["result"]["structuredContent"]["advisory_only"] is True, "MCP coherence result mismatch")
        require(replies[7]["result"]["structuredContent"]["counts"]["principles"] == 1, "MCP coherence count mismatch")
        status = replies[8]["result"]["structuredContent"]
        require(
            set(status.keys()) == {"snapshot_loaded_at", "snapshot_file_count", "restart_hint"}
            and status["snapshot_file_count"] == 3
            and isinstance(status["snapshot_loaded_at"], str)
            and "restart" in status["restart_hint"].lower()
            and "synthetic" not in json.dumps(status).lower()
            and ".md" not in json.dumps(status).lower(),
            "MCP snapshot status mismatch",
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ReleaseError("invalid MCP response") from None
    stripped_env = {
        k: v for k, v in clean_env().items()
        if k.upper() not in {"PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432"}
    }
    stripped_doctor = run([str(command), "doctor", *options], work, label="installed stripped-env doctor", env=stripped_env)
    try:
        stripped_report = json.loads(stripped_doctor)
        require(stripped_report.get("valid") is True and stripped_report.get("files_checked") == 3, "stripped-env doctor mismatch")
    except ValueError:
        raise ReleaseError("invalid stripped-env doctor response") from None
    stripped_output = run([str(command), "mcp", *options], work, stdin=("\n".join(json.dumps(r) for r in requests) + "\n").encode(), timeout=30, label="installed stripped-env MCP session", env=stripped_env)
    require(b"SYNTHETIC_UNSELECTED_PRINCIPLE" not in stripped_output and b"unselected-rule" not in stripped_output, "stripped-env MCP exposed unselected fixture")
    try:
        stripped_replies = [json.loads(line) for line in stripped_output.splitlines()]
        require([r.get("id") for r in stripped_replies] == list(range(1, 10)), "stripped-env MCP lifecycle mismatch")
        require(stripped_replies[0]["result"]["serverInfo"]["version"] == VERSION, "stripped-env MCP version mismatch")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ReleaseError("invalid stripped-env MCP response") from None
    after = {p.relative_to(corpus).as_posix(): p.read_bytes() for p in corpus.rglob("*") if p.is_file()}
    require(before == after, "read-only smoke mutated corpus")


def release(root):
    require(sys.version_info >= (3, 11), "Python 3.11+ required")
    check_tooling()
    # Fail before writing candidates if the supervisor has not ignored dist/.
    destinations = {f"dist/release-check/{name}" for name in (f"{PREFIX}-py3-none-any.whl", f"{PREFIX}.tar.gz", f"{PREFIX}-source.zip", f"sdist-derived/{PREFIX}-py3-none-any.whl", "SHA256SUMS")}
    ignored = subprocess.run(["git", "check-ignore", "--stdin"], cwd=root, input="\n".join(sorted(destinations)).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    require(ignored.returncode == 0 and set(ignored.stdout.decode().splitlines()) == destinations, "integration pending: supervisor must ignore dist/ artifacts")
    output = root / "dist" / "release-check"
    require(not output.exists(), "candidate output already exists; preserve or remove it before rerunning")
    with tempfile.TemporaryDirectory(prefix="specself-release-") as temporary:
        work = Path(temporary).resolve()
        stage = work / "source"
        source = stage_source(root, stage)
        artifacts = work / "artifacts"
        print("CHECK source allowlist, content, MIT notice and upstream hashes passed", flush=True)
        run([sys.executable, "-I", "-m", "build", "--no-isolation", "--sdist", "--wheel", "--outdir", str(artifacts), str(stage)], work, label="offline wheel and sdist build")
        wheel = artifacts / f"{PREFIX}-py3-none-any.whl"
        sdist = artifacts / f"{PREFIX}.tar.gz"
        require({p.name for p in artifacts.iterdir()} == {wheel.name, sdist.name}, "unexpected build outputs")
        wheel_files = inspect_archive(wheel, WHEEL_FILES)
        verify_wheel(wheel_files, source)
        sdist_files = inspect_archive(sdist, {f"{PREFIX}/{p}" for p in SDIST_FILES})
        stripped = {name[len(PREFIX) + 1:]: data for name, data in sdist_files.items()}
        require(all(stripped[p] == data for p, data in source.items()), "sdist source bytes changed")
        check_metadata(stripped["PKG-INFO"])
        check_metadata(stripped[f"{NAME}.egg-info/PKG-INFO"])
        require(stripped[f"{NAME}.egg-info/requires.txt"] == b"\n[dev]\nbuild>=1.0\npytest>=8.0\n", "sdist development dependency metadata mismatch")
        rebuild = work / "from-sdist"
        write_files(rebuild, stripped)
        rebuilt_dir = work / "rebuilt"
        run([sys.executable, "-I", "-m", "build", "--no-isolation", "--wheel", "--outdir", str(rebuilt_dir), str(rebuild)], work, label="offline wheel rebuild from sdist")
        require({p.name for p in rebuilt_dir.iterdir()} == {wheel.name}, "unexpected rebuilt outputs")
        rebuilt = rebuilt_dir / wheel.name
        rebuilt_files = inspect_archive(rebuilt, WHEEL_FILES)
        verify_wheel(rebuilt_files, source)
        require(rebuilt_files == wheel_files, "sdist-derived wheel payload differs")
        source_zip = artifacts / f"{PREFIX}-source.zip"
        with zipfile.ZipFile(source_zip, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in sorted(source.items()):
                item = zipfile.ZipInfo(f"{PREFIX}/{name}", (2026, 10, 10, 0, 0, 0))
                item.external_attr = (stat.S_IFREG | 0o644) << 16
                archive.writestr(item, data)
        inspect_archive(source_zip, {f"{PREFIX}/{p}" for p in SOURCE_FILES})
        print("CHECK original wheel, sdist, rebuilt wheel and history-free source archive passed", flush=True)
        smoke(wheel, work / "smoke-original")
        smoke(rebuilt, work / "smoke-rebuilt")
        print("CHECK both fresh installs: init, doctor and MCP handshake/list/calls passed", flush=True)
        verify_current_source(root, source)
        output.mkdir(parents=True)
        candidates = [(p.name, read_regular(p, MAX_ARCHIVE)) for p in (wheel, sdist, source_zip)]
        candidates.append(("sdist-derived/" + rebuilt.name, read_regular(rebuilt, MAX_ARCHIVE)))
        write_files(output, dict(candidates))
        manifest = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(candidates))
        (output / "SHA256SUMS").write_text(manifest, encoding="utf-8", newline="\n")
        print("PASS local candidate only; artifacts: dist/release-check", flush=True)


def main():
    try:
        release(Path(__file__).resolve().parents[1])
    except (ReleaseError, OSError, ValueError, KeyError, configparser.Error) as exc:
        message = str(exc) if isinstance(exc, ReleaseError) else "invalid candidate input or unavailable filesystem operation"
        print("FAIL " + message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
