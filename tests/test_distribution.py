"""Release boundaries use only synthetic content, independent of runtime readiness."""
import importlib.util
import gzip
import io
import json
import os
from pathlib import Path
import stat
import sys
import tarfile
import zipfile

import pytest


def checker():
    path = Path(__file__).resolve().parents[1] / "scripts" / "release_check.py"
    assert path.is_file(), "release guard must exist"
    spec = importlib.util.spec_from_file_location("release_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unexpected_archive_member_is_rejected(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("README.md", "Synthetic public candidate")
        output.writestr("fixtures/private.md", "Synthetic excluded content")
    with pytest.raises(guard.ReleaseError, match="unexpected member"):
        guard.inspect_archive(archive, {"README.md"})


def test_synthetic_secret_in_allowlisted_file_is_rejected(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("README.md", "Synthetic credential: AK" + "IA" + "Z" * 16)
    with pytest.raises(guard.ReleaseError, match="sensitive content"):
        guard.inspect_archive(archive, {"README.md"})


def make_archive(path, members, *, tar=False):
    if tar:
        with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as output:
            for name, data in members:
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                output.addfile(entry, io.BytesIO(data))
    else:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as output:
            for name, data in members:
                entry = zipfile.ZipInfo(name)
                # Preserve raw archive names even on Windows, where ZipInfo normalizes.
                entry.filename = name
                entry.compress_type = zipfile.ZIP_DEFLATED
                output.writestr(entry, data)


@pytest.mark.parametrize("tar", [False, True])
def test_exact_regular_payload_passes(tmp_path, tar):
    guard = checker()
    archive = tmp_path / ("candidate.tar.gz" if tar else "candidate.zip")
    make_archive(archive, [("README.md", b"Synthetic public candidate")], tar=tar)
    assert guard.inspect_archive(archive, {"README.md"}) == {"README.md": b"Synthetic public candidate"}


@pytest.mark.parametrize("name", ["../README.md", "/README.md", "a//README.md", "a/./README.md", "a/../README.md", "C:/README.md", "a\\README.md", "README.md:stream", "a./README.md", "CON.md", "caf\u00e9.md"])
@pytest.mark.parametrize("tar", [False, True])
def test_alias_and_traversal_members_are_rejected(tmp_path, name, tar):
    guard = checker()
    archive = tmp_path / ("candidate.tar.gz" if tar else "candidate.zip")
    make_archive(archive, [(name, b"Synthetic")], tar=tar)
    with pytest.raises(guard.ReleaseError, match="invalid member path|extra metadata"):
        guard.inspect_archive(archive, {"README.md"})


@pytest.mark.parametrize("tar", [False, True])
def test_duplicate_members_are_rejected(tmp_path, tar):
    guard = checker()
    archive = tmp_path / ("candidate.tar.gz" if tar else "candidate.zip")
    if tar:
        make_archive(archive, [("README.md", b"One"), ("README.md", b"Two")], tar=True)
    else:
        with pytest.warns(UserWarning, match="Duplicate name"):
            make_archive(archive, [("README.md", b"One"), ("README.md", b"Two")])
    with pytest.raises(guard.ReleaseError, match="duplicate member"):
        guard.inspect_archive(archive, {"README.md"})


@pytest.mark.parametrize("mode", [stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR, stat.S_IFBLK, stat.S_IFSOCK])
def test_zip_special_file_types_are_rejected(tmp_path, mode):
    guard = checker()
    archive = tmp_path / "candidate.zip"
    with zipfile.ZipFile(archive, "w") as output:
        entry = zipfile.ZipInfo("README.md")
        entry.create_system = 3
        entry.external_attr = (mode | 0o644) << 16
        output.writestr(entry, "Synthetic target")
    with pytest.raises(guard.ReleaseError, match="non-regular"):
        guard.inspect_archive(archive, {"README.md"})


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE])
def test_tar_special_file_types_are_rejected(tmp_path, kind):
    guard = checker()
    archive = tmp_path / "candidate.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        entry = tarfile.TarInfo("README.md")
        entry.type = kind
        if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            entry.linkname = "outside.md"
        output.addfile(entry)
    with pytest.raises(guard.ReleaseError, match="non-regular"):
        guard.inspect_archive(archive, {"README.md"})


@pytest.mark.parametrize("payload", [
    b"SYNTHETIC_" + b"SECRET_MARKER", b"-----BEGIN " + b"PRIVATE KEY-----",
    b"api_" + b"key = synthetic-credential-value", b"gh" + b"p_" + b"Z" * 36,
    b"C:\\" + b"Users\\SyntheticPerson\\private.md", b"C:\\\\" + b"Users\\\\SyntheticPerson\\\\private.md",
    b"/ho" + b"me/synthetic-person/private.md", b"/Us" + b"ers/synthetic-person/private.md",
])
@pytest.mark.parametrize("tar", [False, True])
def test_content_scanning_catches_secrets_and_private_paths(tmp_path, payload, tar):
    guard = checker()
    archive = tmp_path / ("candidate.tar.gz" if tar else "candidate.zip")
    make_archive(archive, [("README.md", payload)], tar=tar)
    with pytest.raises(guard.ReleaseError, match="sensitive content") as caught:
        guard.inspect_archive(archive, {"README.md"})
    assert "SyntheticPerson" not in str(caught.value)
    assert "credential-value" not in str(caught.value)


@pytest.mark.parametrize("tar", [False, True])
def test_oversized_member_is_rejected_before_acceptance(tmp_path, tar):
    guard = checker()
    archive = tmp_path / ("candidate.tar.gz" if tar else "candidate.zip")
    make_archive(archive, [("README.md", b"x" * (256 * 1024 + 1))], tar=tar)
    with pytest.raises(guard.ReleaseError, match="file size limit"):
        guard.inspect_archive(archive, {"README.md"})


def test_archive_expansion_total_is_bounded(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.zip"
    members = [(f"file-{n}.md", b"x" * (256 * 1024)) for n in range(17)]
    make_archive(archive, members)
    with pytest.raises(guard.ReleaseError, match="archive expansion limit"):
        guard.inspect_archive(archive, {name for name, _ in members})


def test_member_count_is_bounded(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.zip"
    members = [(f"file-{n}.md", b"x") for n in range(129)]
    make_archive(archive, members)
    with pytest.raises(guard.ReleaseError, match="member count limit"):
        guard.inspect_archive(archive, {name for name, _ in members})


def test_compressed_archive_size_is_bounded(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.zip"
    archive.write_bytes(b"x" * (8 * 1024 * 1024 + 1))
    with pytest.raises(guard.ReleaseError, match="file size limit"):
        guard.inspect_archive(archive, {"README.md"})


@pytest.mark.parametrize("payload", [b"\xff", b"text\x00hidden"])
def test_nontext_payload_is_rejected(tmp_path, payload):
    guard = checker()
    archive = tmp_path / "candidate.zip"
    make_archive(archive, [("README.md", payload)])
    with pytest.raises(guard.ReleaseError, match="UTF-8|binary"):
        guard.inspect_archive(archive, {"README.md"})


def test_missing_required_member_fails(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.zip"
    make_archive(archive, [("README.md", b"Synthetic")])
    with pytest.raises(guard.ReleaseError, match="missing required member"):
        guard.inspect_archive(archive, {"README.md", "LICENSE"})


def test_unexpected_empty_directory_fails(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.zip"
    make_archive(archive, [("README.md", b"Synthetic"), (".git/", b"")])
    with pytest.raises(guard.ReleaseError, match="unexpected member directory"):
        guard.inspect_archive(archive, {"README.md"})


def test_zip_comment_cannot_hide_excluded_content(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("README.md", "Synthetic")
        output.comment = b"Synthetic private note"
    with pytest.raises(guard.ReleaseError, match="comments forbidden"):
        guard.inspect_archive(archive, {"README.md"})


def test_tar_pax_metadata_cannot_hide_content(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.tar.gz"
    with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as output:
        entry = tarfile.TarInfo("README.md")
        entry.pax_headers = {"comment": "Synthetic private note"}
        output.addfile(entry, io.BytesIO())
    with pytest.raises(guard.ReleaseError, match="extra metadata"):
        guard.inspect_archive(archive, {"README.md"})


def vendor_files():
    root = Path(__file__).resolve().parents[1] / "server" / "_vendor"
    names = ["kit_validate.py", "LICENSE", "provenance.json", "templates/principle.md", "templates/vision.md", "templates/journal-entry.md"]
    return {"server/_vendor/" + name: (root / name).read_bytes() for name in names}


def test_pinned_upstream_payload_passes():
    checker().verify_provenance(vendor_files())


@pytest.mark.parametrize("member", ["kit_validate.py", "LICENSE", "templates/principle.md", "templates/vision.md", "templates/journal-entry.md"])
def test_modified_upstream_payload_fails(member):
    guard = checker()
    files = vendor_files()
    files["server/_vendor/" + member] += b"\nSynthetic modification\n"
    with pytest.raises(guard.ReleaseError, match="provenance mismatch"):
        guard.verify_provenance(files)


@pytest.mark.parametrize("field,value", [("source_commit", "0" * 40), ("source_path", "other/validate.py"), ("sha256", "0" * 64)])
def test_forged_provenance_is_rejected(field, value):
    guard = checker()
    files = vendor_files()
    provenance = json.loads(files["server/_vendor/provenance.json"])
    provenance[field] = value
    files["server/_vendor/provenance.json"] = json.dumps(provenance).encode()
    with pytest.raises(guard.ReleaseError, match="provenance mismatch"):
        guard.verify_provenance(files)


def synthetic_source(tmp_path):
    guard = checker()
    root = tmp_path / "input"
    files = {name: b"# Synthetic public source\n" for name in guard.SOURCE_FILES}
    files.update(vendor_files())
    files["LICENSE"] = files["server/_vendor/LICENSE"]
    files["NOTICE"] = b"Synthetic candidate notice\n" + files["LICENSE"]
    files["README.md"] = b"# Synthetic SpecSelf local\n\n<!-- mcp-name: ai.specself/specself-local -->\n"
    files["server.json"] = json.dumps({
        "$schema": "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
        "name": "ai.specself/specself-local",
        "title": "SpecSelf Local",
        "description": "Synthetic local stdio MCP server for SpecSelf.",
        "version": "0.3.3",
        "packages": [{
            "registryType": "pypi",
            "identifier": "specself-local",
            "version": "0.3.3",
            "transport": {"type": "stdio"},
        }],
    }).encode("utf-8")
    files["pyproject.toml"] = b'''[build-system]
requires = ["setuptools>=77"]
build-backend = "setuptools.build_meta"
[project]
name = "specself-local"
version = "0.3.3"
requires-python = ">=3.11"
classifiers = [
  "Programming Language :: Python :: 3",
  "Programming Language :: Python :: 3.11",
  "Programming Language :: Python :: 3.12",
  "Programming Language :: Python :: 3.13",
]
dependencies = []
'''
    guard.write_files(root, files)
    return guard, root


def test_staging_never_copies_unlisted_checkout_data(tmp_path):
    guard, root = synthetic_source(tmp_path)
    marker = b"SYNTHETIC_" + b"SECRET_MARKER"
    for name in ("fixtures/private.md", ".git/config", "tests/secret.py", "docs/internal.md", "server/__pycache__/cached.pyc", "server/unreviewed.py"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(marker)
    stage = tmp_path / "stage"
    guard.stage_source(root, stage)
    assert not (stage / "fixtures").exists()
    assert not (stage / ".git").exists()
    assert not (stage / "tests/secret.py").exists()
    assert not (stage / "docs/internal.md").exists()
    assert not (stage / "server/__pycache__").exists()
    assert not (stage / "server/unreviewed.py").exists()
    assert (stage / "tests/test_cli.py").is_file()
    assert (stage / "docs/002-local-contract.md").is_file()
    assert (stage / ".github/workflows/ci.yml").is_file()
    assert (stage / "LICENSE").read_bytes() == (root / "LICENSE").read_bytes()


def test_staging_fails_before_copying_secrets(tmp_path):
    guard, root = synthetic_source(tmp_path)
    (root / "README.md").write_text("SYNTHETIC_" + "SECRET_MARKER")
    stage = tmp_path / "stage"
    with pytest.raises(guard.ReleaseError, match="sensitive content"):
        guard.stage_source(root, stage)
    assert not stage.exists()


def test_source_hardlink_is_rejected(tmp_path):
    guard = checker()
    original = tmp_path / "original.md"
    original.write_text("Synthetic")
    linked = tmp_path / "linked.md"
    os.link(original, linked)
    with pytest.raises(guard.ReleaseError, match="hardlinked"):
        guard.read_regular(linked)


def test_source_directory_junction_is_rejected(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows junction test")
    import _winapi
    guard = checker()
    original = tmp_path / "original"
    original.mkdir()
    (original / "file.md").write_text("Synthetic")
    linked = tmp_path / "junction"
    _winapi.CreateJunction(str(original), str(linked))
    try:
        with pytest.raises(guard.ReleaseError, match="linked source"):
            guard.read_regular(linked / "file.md")
    finally:
        linked.rmdir()


def test_build_environment_drops_ambient_secrets_and_pythonpath(monkeypatch):
    guard = checker()
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic-value")
    monkeypatch.setenv("PYTHONPATH", "synthetic-checkout")
    monkeypatch.setenv("SPECSELF_CORPUS_DIR", "synthetic-corpus")
    monkeypatch.setenv("PIP_INDEX_URL", "https://synthetic.invalid")
    environment = guard.clean_env()
    assert all(name not in environment for name in ("AWS_SECRET_ACCESS_KEY", "PYTHONPATH", "SPECSELF_CORPUS_DIR", "PIP_INDEX_URL"))
    assert environment["PIP_NO_INDEX"] == "1"


def test_build_environment_preserves_windows_platform_detection(monkeypatch):
    guard = checker()
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")
    monkeypatch.setenv("PROCESSOR_ARCHITEW6432", "AMD64")
    environment = guard.clean_env()
    assert environment.get("PROCESSOR_ARCHITECTURE") == "AMD64"
    assert environment.get("PROCESSOR_ARCHITEW6432") == "AMD64"


@pytest.mark.parametrize("prefix,suffix", [(b"Synthetic unlisted prefix", b""), (b"", b"Synthetic unlisted suffix")])
def test_zip_cannot_carry_unlisted_bytes_outside_members(tmp_path, prefix, suffix):
    guard = checker()
    archive = tmp_path / "candidate.zip"
    make_archive(archive, [("README.md", b"Synthetic")])
    archive.write_bytes(prefix + archive.read_bytes() + suffix)
    with pytest.raises(guard.ReleaseError):
        guard.inspect_archive(archive, {"README.md"})


def test_tar_cannot_carry_unlisted_bytes_after_end_marker(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.tar.gz"
    make_archive(archive, [("README.md", b"Synthetic")], tar=True)
    tar_bytes = gzip.decompress(archive.read_bytes())
    archive.write_bytes(gzip.compress(tar_bytes + b"Synthetic unlisted appendix"))
    with pytest.raises(guard.ReleaseError):
        guard.inspect_archive(archive, {"README.md"})


def test_gzip_cannot_carry_a_second_stream(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.tar.gz"
    make_archive(archive, [("README.md", b"Synthetic")], tar=True)
    archive.write_bytes(archive.read_bytes() + gzip.compress(b"Synthetic unlisted appendix"))
    with pytest.raises(guard.ReleaseError):
        guard.inspect_archive(archive, {"README.md"})


def test_unexpected_gzip_filename_is_rejected(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.tar.gz"
    make_archive(archive, [("README.md", b"Synthetic")], tar=True)
    tar_bytes = gzip.decompress(archive.read_bytes())
    with archive.open("wb") as destination:
        with gzip.GzipFile(filename="Synthetic-unlisted-name.tar", fileobj=destination, mode="wb") as output:
            output.write(tar_bytes)
    with pytest.raises(guard.ReleaseError):
        guard.inspect_archive(archive, {"README.md"})


def test_file_substitution_between_inspection_and_open_is_rejected(tmp_path, monkeypatch):
    guard = checker()
    selected = tmp_path / "selected.md"
    replacement = tmp_path / "replacement.md"
    selected.write_text("Selected synthetic bytes")
    replacement.write_text("Substituted synthetic bytes")
    real_open = os.open

    def substitute(path, flags, *args, **kwargs):
        if Path(path) == selected:
            os.replace(replacement, selected)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(guard.os, "open", substitute)
    with pytest.raises(guard.ReleaseError, match="source changed"):
        guard.read_regular(selected)


@pytest.mark.parametrize("requirement", ["Requires-Dist: requests\n", 'Requires-Dist: requests; extra == "dev"\n', "Requires-Dist: boto3; sys_platform == 'win32'\n"])
def test_unapproved_distribution_dependencies_fail(requirement):
    guard = checker()
    metadata = (
        "Metadata-Version: 2.4\nName: specself-local\nVersion: 0.3.3\n"
        "Requires-Python: >=3.11\nLicense-File: LICENSE\nLicense-File: NOTICE\n"
        "Classifier: Programming Language :: Python :: 3\n"
        "Classifier: Programming Language :: Python :: 3.11\n"
        "Classifier: Programming Language :: Python :: 3.12\n"
        "Classifier: Programming Language :: Python :: 3.13\n"
        + requirement
        + "\n<!-- mcp-name: ai.specself/specself-local -->\n"
    ).encode()
    with pytest.raises(guard.ReleaseError, match="runtime dependency"):
        guard.check_metadata(metadata)


def test_missing_python_classifiers_fail_metadata_check():
    guard = checker()
    metadata = (
        "Metadata-Version: 2.4\nName: specself-local\nVersion: 0.3.3\n"
        "Requires-Python: >=3.11\nLicense-File: LICENSE\nLicense-File: NOTICE\n"
        "Classifier: Programming Language :: Python :: 3\n"
        "\n<!-- mcp-name: ai.specself/specself-local -->\n"
    ).encode()
    with pytest.raises(guard.ReleaseError, match="classifiers missing"):
        guard.check_metadata(metadata)


def test_real_offline_build_and_sdist_rebuild_have_only_allowed_files(tmp_path):
    """Exercise setuptools against synthetic code without needing the runtime worker."""
    guard, root = synthetic_source(tmp_path)
    project = (root / "pyproject.toml").read_text()
    project += '''readme = "README.md"
license = "MIT"
license-files = ["LICENSE", "NOTICE"]
[project.optional-dependencies]
dev = ["build>=1.0", "pytest>=8.0"]
[project.scripts]
specself = "specself.cli:main"
[tool.setuptools]
package-dir = {"specself" = "server"}
packages = ["specself", "specself._vendor"]
include-package-data = false
[tool.setuptools.package-data]
"specself._vendor" = ["provenance.json", "LICENSE", "templates/principle.md", "templates/vision.md", "templates/journal-entry.md"]
'''
    (root / "pyproject.toml").write_text(project)
    # A real setuptools build from this directory alone would include this module.
    (root / "server/test_local.py").write_text("SYNTHETIC_" + "SECRET_MARKER")
    (root / "MANIFEST.in").write_bytes((Path(__file__).resolve().parents[1] / "MANIFEST.in").read_bytes())
    stage = tmp_path / "stage"
    source = guard.stage_source(root, stage)
    artifacts = tmp_path / "artifacts"
    guard.check_tooling()
    guard.run([sys.executable, "-I", "-m", "build", "--no-isolation", "--sdist", "--wheel", "--outdir", str(artifacts), str(stage)], tmp_path)
    wheel = artifacts / "specself_local-0.3.3-py3-none-any.whl"
    sdist = artifacts / "specself_local-0.3.3.tar.gz"
    wheel_files = guard.inspect_archive(wheel, guard.WHEEL_FILES)
    assert "specself/test_local.py" not in wheel_files
    guard.verify_wheel(wheel_files, source)
    damaged = dict(wheel_files)
    record = "specself_local-0.3.3.dist-info/RECORD"
    damaged[record] = damaged[record].replace(b"sha256=", b"sha256=invalid", 1)
    with pytest.raises(guard.ReleaseError, match="RECORD digest"):
        guard.verify_wheel(damaged, source)
    archive_files = guard.inspect_archive(sdist, {"specself_local-0.3.3/" + p for p in guard.SDIST_FILES})
    stripped = {name.split("/", 1)[1]: data for name, data in archive_files.items()}
    assert stripped["specself_local.egg-info/requires.txt"] == b"\n[dev]\nbuild>=1.0\npytest>=8.0\n"
    rebuild = tmp_path / "from-sdist"
    guard.write_files(rebuild, stripped)
    rebuilt = tmp_path / "rebuilt"
    guard.run([sys.executable, "-I", "-m", "build", "--no-isolation", "--wheel", "--outdir", str(rebuilt), str(rebuild)], tmp_path)
    rebuilt_files = guard.inspect_archive(rebuilt / wheel.name, guard.WHEEL_FILES)
    guard.verify_wheel(rebuilt_files, source)
    assert rebuilt_files == wheel_files


@pytest.mark.parametrize("pkg_version", ["23.0", "26.0", "26.2", "27.1"])
def test_tooling_check_accepts_current_packaging_versions(monkeypatch, pkg_version):
    guard = checker()
    versions = {"build": "1.5.1", "setuptools": "83.0.0", "packaging": pkg_version, "pyproject-hooks": "1.2.0"}
    monkeypatch.setattr(guard.importlib.metadata, "version", lambda name: versions[name])
    guard.check_tooling()


def test_tooling_check_rejects_too_old_packaging(monkeypatch):
    guard = checker()
    versions = {"build": "1.5.1", "setuptools": "83.0.0", "packaging": "22.0", "pyproject-hooks": "1.2.0"}
    monkeypatch.setattr(guard.importlib.metadata, "version", lambda name: versions[name])
    with pytest.raises(guard.ReleaseError, match="packaging>=23.0"):
        guard.check_tooling()


def test_tar_timestamp_metadata_is_not_an_unscanned_content_channel(tmp_path):
    guard = checker()
    archive = tmp_path / "candidate.tar.gz"
    with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as output:
        entry = tarfile.TarInfo("README.md")
        entry.pax_headers = {"mtime": "Synthetic private note"}
        output.addfile(entry, io.BytesIO())
    with pytest.raises(guard.ReleaseError, match="timestamp metadata"):
        guard.inspect_archive(archive, {"README.md"})


def test_candidate_is_rejected_if_source_changes_during_checks(tmp_path):
    guard, root = synthetic_source(tmp_path)
    source = guard.stage_source(root, tmp_path / "stage")
    (root / "README.md").write_text("A newer synthetic README")
    with pytest.raises(guard.ReleaseError, match="source changed during release"):
        guard.verify_current_source(root, source)
