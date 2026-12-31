"""Synthetic filesystem tests; never inspect a user's corpus."""

import errno
from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import threading
from unittest import mock

import pytest

from server import confined


@pytest.fixture
def corpus(tmp_path):
    root = tmp_path / "corpus"
    (root / "principles" / "work").mkdir(parents=True)
    (root / "vision.md").write_bytes(b"synthetic vision\n")
    (root / "principles" / "work" / "focus.md").write_bytes(b"synthetic focus\n")
    return root


def test_selected_bytes_only(corpus):
    (corpus / "unselected.md").write_bytes(b"not selected")
    assert confined.read_selected(corpus, ["vision.md"]) == {"vision.md": b"synthetic vision\n"}
    assert confined.read_selected(corpus, []) == {}
    assert confined.read_selected(corpus, ["principles/work/focus.md"]) == {
        "principles/work/focus.md": b"synthetic focus\n"
    }


@pytest.mark.parametrize("selector", [
    "../vision.md", "principles/../vision.md", "/vision.md", "C:/vision.md",
    "//server/share/file.md", "vision.md:stream", "vision.md.", "vision.md ",
    "VISION.md", "v\u0131sion.md", "a\\vision.md", "a//b.md", "./vision.md",
    "con.md", "aux", "nul.md", "com1.md", "lpt9.md", "conin$.md", "",
    "a/./b.md", "a\x00.md", "a/", 1, None,
])
def test_rejects_noncanonical_selectors(corpus, selector):
    with pytest.raises(confined.ConfinedError):
        confined.read_selected(corpus, [selector])


def test_invalid_arguments(corpus):
    for paths in ("vision.md", None, ["vision.md"] * 101, ["vision.md", "vision.md"]):
        with pytest.raises(confined.ConfinedError):
            confined.read_selected(corpus, paths)
    for value in (-1, True, 1.5, "4", None):
        with pytest.raises(confined.ConfinedError):
            confined.read_selected(corpus, [], max_file_bytes=value)
        with pytest.raises(confined.ConfinedError):
            confined.read_selected(corpus, [], max_total_bytes=value)


def test_caps_and_exact_boundary(corpus):
    (corpus / "vision.md").write_bytes(b"abcd")
    (corpus / "second.md").write_bytes(b"efgh")
    assert confined.read_selected(corpus, ["vision.md", "second.md"], 4, 8) == {
        "vision.md": b"abcd", "second.md": b"efgh"
    }
    for per_file, total in ((3, 8), (4, 7), (0, 8), (4, 0)):
        with pytest.raises(confined.ConfinedError):
            confined.read_selected(corpus, ["vision.md", "second.md"], per_file, total)
    (corpus / "empty.md").write_bytes(b"")
    assert confined.read_selected(corpus, ["empty.md"], 0, 0) == {"empty.md": b""}


def test_oversize_files_rejected_before_any_content_read(corpus):
    backend = confined._Windows if os.name == "nt" else confined._Posix
    with mock.patch.object(backend, "read", side_effect=AssertionError("content read")):
        with pytest.raises(confined.ConfinedError):
            confined.read_selected(corpus, ["vision.md"], max_file_bytes=2)
        with pytest.raises(confined.ConfinedError):
            confined.read_selected(corpus, ["vision.md", "principles/work/focus.md"],
                                   max_total_bytes=20)


def test_short_reads_are_completed_and_reads_are_bounded(corpus):
    backend = confined._Windows if os.name == "nt" else confined._Posix
    original = backend.read
    counts = []

    def short_read(reader, handle, count):
        counts.append(count)
        return original(reader, handle, min(3, count))

    with mock.patch.object(backend, "read", short_read):
        assert confined.read_selected(corpus, ["vision.md"], 17, 17) == {
            "vision.md": b"synthetic vision\n"
        }
    assert counts and max(counts) <= 18


def test_failure_during_read_releases_all_handles(corpus):
    backend = confined._Windows if os.name == "nt" else confined._Posix
    with mock.patch.object(backend, "read", side_effect=OSError("synthetic private details")):
        with pytest.raises(confined.ConfinedError) as error:
            confined.read_selected(corpus, ["vision.md", "principles/work/focus.md"])
        assert "private" not in str(error.value)
    (corpus / "vision.md").write_bytes(b"after failure")
    corpus.rename(corpus.with_name("moved"))


def test_default_caps(corpus):
    (corpus / "vision.md").write_bytes(b"x" * 65537)
    with pytest.raises(confined.ConfinedError):
        confined.read_selected(corpus, ["vision.md"])
    paths = [f"file{i}.md" for i in range(33)]
    for path in paths:
        (corpus / path).write_bytes(b"x" * 65536)
    with pytest.raises(confined.ConfinedError):
        confined.read_selected(corpus, paths)


def test_missing_directory_and_errors_are_generic(corpus):
    for paths in (["missing-secret-name.md"], ["principles"], ["vision.md", "missing.md"]):
        with pytest.raises(confined.ConfinedError) as error:
            confined.read_selected(corpus, paths)
        assert len(str(error.value)) < 100
        assert str(corpus) not in str(error.value)
        assert "secret" not in str(error.value)
        assert "synthetic" not in str(error.value)
        assert error.value.__suppress_context__


def test_real_hardlink_rejected(corpus, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_bytes(b"synthetic outside")
    os.link(outside, corpus / "linked.md")
    with pytest.raises(confined.ConfinedError):
        confined.read_selected(corpus, ["linked.md"])
    os.link(corpus / "vision.md", tmp_path / "another.md")
    with pytest.raises(confined.ConfinedError):
        confined.read_selected(corpus, ["vision.md"])


def test_all_handles_close_after_success_and_failure(corpus):
    for paths in (["vision.md"], ["vision.md", "missing.md"]):
        try:
            confined.read_selected(corpus, paths)
        except confined.ConfinedError:
            pass
        moved = corpus.with_name("moved")
        corpus.rename(moved)
        moved.rename(corpus)
        file = corpus / "vision.md"
        file.rename(corpus / "renamed.md")
        (corpus / "renamed.md").rename(file)


def test_empty_selection_opens_no_files(corpus):
    backend = confined._Windows if os.name == "nt" else confined._Posix
    with mock.patch.object(backend, "open_file", side_effect=AssertionError("file opened")):
        assert confined.read_selected(corpus, []) == {}


@pytest.mark.skipif(os.name != "nt", reason="real Windows handles")
class TestWindows:
    @staticmethod
    def junction(link, target):
        # PowerShell's literal-path APIs keep paths out of shell interpolation.
        result = subprocess.run([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "New-Item -ItemType Junction -Path $env:CONFINED_LINK "
            "-Target $env:CONFINED_TARGET -ErrorAction Stop | Out-Null",
        ], env={**os.environ, "CONFINED_LINK": str(link), "CONFINED_TARGET": str(target)},
            capture_output=True, timeout=30)
        assert result.returncode == 0, "could not create synthetic NTFS junction"

    def test_real_junction_at_root_parent_and_selected_parent(self, corpus, tmp_path):
        link = tmp_path / "junction"
        self.junction(link, corpus)
        try:
            for root, paths in ((link, ["vision.md"]),
                                (link / "principles", ["work/focus.md"]),
                                (link, [])):
                with pytest.raises(confined.ConfinedError):
                    confined.read_selected(root, paths)
        finally:
            os.rmdir(link)
        link = corpus / "redirect"
        self.junction(link, corpus / "principles")
        try:
            with pytest.raises(confined.ConfinedError):
                confined.read_selected(corpus, ["redirect/work/focus.md"])
        finally:
            os.rmdir(link)

    def test_held_ancestry_and_files_deny_concurrent_replacement_and_writes(self, corpus, tmp_path):
        original = confined._Windows.read
        attempted = False
        outcomes = []

        def intercepted(reader, handle, count):
            nonlocal attempted
            if not attempted:
                attempted = True

                def mutate():
                    for source in (tmp_path, corpus, corpus / "principles",
                                   corpus / "principles/work", corpus / "vision.md",
                                   corpus / "principles/work/focus.md"):
                        try:
                            source.rename(source.with_name(source.name + "-moved"))
                        except OSError as error:
                            outcomes.append(error.winerror)
                        else:
                            outcomes.append("rename succeeded")
                            source.with_name(source.name + "-moved").rename(source)
                    try:
                        with (corpus / "vision.md").open("r+b") as stream:
                            stream.write(b"changed")
                    except OSError as error:
                        # Python's CRT-backed file open may expose EACCES without
                        # preserving the underlying Windows error code.
                        outcomes.append(error.winerror or error.errno)
                    else:
                        outcomes.append("write succeeded")

                thread = threading.Thread(target=mutate)
                thread.start()
                thread.join(10)
                assert not thread.is_alive()
            return original(reader, handle, count)

        with mock.patch.object(confined._Windows, "read", intercepted):
            result = confined.read_selected(corpus, ["vision.md", "principles/work/focus.md"])
        assert attempted
        # MoveFileEx may report ACCESS_DENIED (5) for a pinned directory;
        # file replacement and write opens report SHARING_VIOLATION (32).
        assert len(outcomes) == 7 and all(code in (5, 32) for code in outcomes[:6])
        assert outcomes[6] in (5, 32, errno.EACCES)
        assert result["vision.md"] == b"synthetic vision\n"

    def test_preexisting_quiescent_editor_writer_succeeds_under_snapshot_hashing(self, corpus):
        with (corpus / "vision.md").open("r+b"):
            result = confined.read_selected(corpus, ["vision.md"])
        assert result == {"vision.md": b"synthetic vision\n"}

    def test_preexisting_mutating_editor_writer_fails_closed(self, corpus):
        original = confined._Windows.read
        mutated = False
        with (corpus / "vision.md").open("r+b") as editor:
            def intercepted(reader, handle, count):
                nonlocal mutated
                data = original(reader, handle, count)
                if not mutated:
                    mutated = True
                    editor.seek(0)
                    editor.write(b"CHANGED!! vision\n")
                    editor.flush()
                return data

            with mock.patch.object(confined._Windows, "read", intercepted):
                with pytest.raises(confined.ConfinedError) as caught:
                    confined.read_selected(corpus, ["vision.md"])
        assert mutated
        assert caught.value.reason == "concurrent_mutation"

    def test_preexisting_exclusive_lock_fails_closed_with_sharing_violation(self, corpus):
        import ctypes
        from ctypes import wintypes as w
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p,
                           w.DWORD, w.DWORD, w.HANDLE]
        create.restype = w.HANDLE
        close = kernel.CloseHandle
        close.argtypes, close.restype = [w.HANDLE], w.BOOL
        handle = create(str(corpus / "vision.md"), 0x80000000 | 0x40000000, 0, None, 3, 0, None)
        assert handle != ctypes.c_void_p(-1).value
        try:
            with pytest.raises(confined.ConfinedError) as caught:
                confined.read_selected(corpus, ["vision.md"])
            assert caught.value.reason == "sharing_violation"
            assert caught.value.hint
        finally:
            close(handle)

    def test_held_directory_denies_real_reparse_mutation(self, tmp_path):
        import ctypes
        from ctypes import wintypes as w
        import struct

        root = tmp_path / "empty"
        root.mkdir()
        target = tmp_path / "target"
        target.mkdir()
        (target / "outside.md").write_bytes(b"outside synthetic")
        original = confined._Windows.check_dirs
        outcomes = {}

        def intercepted(reader):
            if not outcomes:
                def mutate():
                    handle = reader.create(str(root), 0x40000000, 7, None, 3,
                                           0x02000000 | 0x00200000, None)
                    if handle == ctypes.c_void_p(-1).value:
                        outcomes["denied"] = ctypes.get_last_error()
                        return
                    outcomes["writer_opened"] = True
                    try:
                        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                        control = kernel.DeviceIoControl
                        control.argtypes = [w.HANDLE, w.DWORD, ctypes.c_void_p, w.DWORD,
                                            ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD),
                                            ctypes.c_void_p]
                        control.restype = w.BOOL
                        substitute = ("\\??\\" + str(target)).encode("utf-16-le")
                        printed = str(target).encode("utf-16-le")
                        names = substitute + b"\0\0" + printed + b"\0\0"
                        data = struct.pack("<IHHHHHH", 0xA0000003, 8 + len(names), 0,
                                           0, len(substitute), len(substitute) + 2, len(printed)) + names
                        buffer = ctypes.create_string_buffer(data)
                        returned = w.DWORD()
                        outcomes["set"] = bool(control(handle, 0x900A4, buffer, len(data),
                                                       None, 0, ctypes.byref(returned), None))
                        if outcomes["set"]:
                            # Restore before verification to exercise the exact
                            # transient-reparse race; this is only a synthetic dir.
                            deletion = ctypes.create_string_buffer(struct.pack("<IHH", 0xA0000003, 0, 0))
                            outcomes["restored"] = bool(control(handle, 0x900AC, deletion, 8,
                                                                None, 0, ctypes.byref(returned), None))
                    finally:
                        reader.close(handle)

                thread = threading.Thread(target=mutate)
                thread.start()
                thread.join(10)
                assert not thread.is_alive()
            return original(reader)

        try:
            with mock.patch.object(confined._Windows, "check_dirs", intercepted):
                assert confined.read_selected(root, []) == {}
            assert outcomes == {"denied": 32}, outcomes
        finally:
            if outcomes.get("set") and not outcomes.get("restored"):
                os.rmdir(root)  # remove this synthetic junction, never its target

    def test_held_directory_allows_child_directory_and_file_creation(self, tmp_path):
        root = tmp_path / "empty"
        root.mkdir()
        original = confined._Windows.check_dirs
        created = False

        def intercepted(reader):
            nonlocal created
            if not created:
                created = True
                (root / "child").mkdir()
                with (root / "child/example.md").open("xb") as stream:
                    stream.write(b"synthetic child")
            return original(reader)

        with mock.patch.object(confined._Windows, "check_dirs", intercepted):
            assert confined.read_selected(root, []) == {}
        assert (root / "child/example.md").read_bytes() == b"synthetic child"

    @pytest.mark.parametrize("access", [0x40000000, 0x10000], ids=["write", "delete"])
    @pytest.mark.parametrize("timing", ["competing", "preexisting"])
    def test_isolated_directory_pin_without_child_handles(self, tmp_path, access, timing):
        import ctypes

        root = tmp_path / "empty"
        root.mkdir()
        with ExitStack() as handles:
            native = confined._Windows(handles)

            def attempt():
                handle = native.create(str(root), access, 7, None, 3,
                                       0x02000000 | 0x00200000, None)
                error = ctypes.get_last_error()
                if handle == ctypes.c_void_p(-1).value:
                    return None, error
                handles.callback(native.close, handle)
                return handle, None

            if timing == "preexisting":
                handle, error = attempt()
                assert handle is not None, error
                with pytest.raises(confined.ConfinedError):
                    confined.read_selected(root, [])
            else:
                original = confined._Windows.check_dirs
                outcomes = []

                def intercepted(reader):
                    if not outcomes:
                        outcomes.append(attempt())
                    return original(reader)

                with mock.patch.object(confined._Windows, "check_dirs", intercepted):
                    assert confined.read_selected(root, []) == {}
                assert outcomes == [(None, 32)]

    @staticmethod
    def case_sensitivity(directory, enabled):
        import ctypes
        from ctypes import wintypes as w

        with ExitStack() as handles:
            native = confined._Windows(handles)
            handle = native.create(str(directory), 0x100, 7, None, 3, 0x02000000, None)
            assert handle != ctypes.c_void_p(-1).value
            handles.callback(native.close, handle)
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            set_info = kernel.SetFileInformationByHandle
            set_info.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
            set_info.restype = w.BOOL
            flag = w.DWORD(int(enabled))  # FILE_CS_FLAG_CASE_SENSITIVE_DIR
            if not set_info(handle, 23, ctypes.byref(flag), ctypes.sizeof(flag)):
                pytest.skip(f"host cannot set NTFS case sensitivity (error {ctypes.get_last_error()})")

    def test_final_path_requires_exact_component_spelling(self, tmp_path):
        root = tmp_path / "case-test"
        root.mkdir()
        (root / "vision.md").write_bytes(b"selected lowercase")
        assert confined.read_selected(root, ["vision.md"]) == {"vision.md": b"selected lowercase"}
        with ExitStack() as handles:
            reader = confined._Windows(handles)
            reader.prepare(str(root))
            handle, _ = reader.open_file("vision.md")
            with pytest.raises(confined.ConfinedError):
                reader.state(handle, str(root / "VISION.md"))

    @pytest.mark.parametrize("actual,selected", [
        ("VISION.md", "vision.md"),
        ("Principles/core/focus.md", "principles/core/focus.md"),
        ("principles/Core/focus.md", "principles/core/focus.md"),
    ])
    def test_actual_selected_names_must_be_lowercase(self, tmp_path, actual, selected):
        root = tmp_path / "corpus"
        destination = root / actual
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"noncanonical synthetic")
        with mock.patch.object(confined._Windows, "read", side_effect=AssertionError("content read")):
            with pytest.raises(confined.ConfinedError):
                confined.read_selected(root, [selected])

    def test_root_user_case_is_canonicalized_from_held_handles(self, tmp_path):
        root = tmp_path / "MixedRoot"
        root.mkdir()
        (root / "vision.md").write_bytes(b"selected synthetic")
        requested = str(root).swapcase()
        assert confined.read_selected(requested, ["vision.md"]) == {"vision.md": b"selected synthetic"}
        assert confined.read_selected(requested, []) == {}
        (root / "vision.md").unlink()
        (root / "VISION.md").write_bytes(b"noncanonical synthetic")
        with pytest.raises(confined.ConfinedError):
            confined.read_selected(requested, ["vision.md"])

    @pytest.mark.parametrize("placement", ["root", "ancestor", "selected_parent"])
    def test_case_sensitive_directory_is_rejected(self, tmp_path, placement):
        parent = tmp_path / "parent"
        parent.mkdir()
        if placement == "ancestor":
            self.case_sensitivity(parent, True)
        root = parent / "corpus"
        root.mkdir()
        if placement == "ancestor":
            self.case_sensitivity(root, False)
        if placement == "root":
            self.case_sensitivity(root, True)
        selected_parent = root / "principles"
        selected_parent.mkdir()
        if placement == "selected_parent":
            self.case_sensitivity(selected_parent, True)
        (selected_parent / "focus.md").write_bytes(b"synthetic")
        with pytest.raises(confined.ConfinedError):
            confined.read_selected(root, ["principles/focus.md"])
        if placement != "selected_parent":
            with pytest.raises(confined.ConfinedError):
                confined.read_selected(root, [])

    def test_case_sensitive_sibling_roots_are_rejected(self, tmp_path):
        parent = tmp_path / "sensitive"
        parent.mkdir()
        self.case_sensitivity(parent, True)
        roots = [parent / "corpus", parent / "CORPUS"]
        for index, root in enumerate(roots):
            root.mkdir()
            self.case_sensitivity(root, False)
            (root / "vision.md").write_bytes(f"synthetic {index}".encode())
        assert (roots[0] / "vision.md").read_bytes() != (roots[1] / "vision.md").read_bytes()
        for root in roots:
            with pytest.raises(confined.ConfinedError):
                confined.read_selected(root, ["vision.md"])

    def test_unknown_directory_case_sensitivity_fails_closed(self, corpus):
        original = confined._Windows.__init__

        def intercepted(reader, handles):
            original(reader, handles)
            real_extra = reader.extra

            def unknown(handle, information_class, result, size):
                return 0 if information_class == 23 else real_extra(handle, information_class, result, size)

            reader.extra = unknown

        with mock.patch.object(confined._Windows, "__init__", intercepted):
            with pytest.raises(confined.ConfinedError):
                confined.read_selected(corpus, [])

    def test_preexisting_delete_handle_denies_snapshot(self, corpus):
        import ctypes
        from ctypes import wintypes as w
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p,
                           w.DWORD, w.DWORD, w.HANDLE]
        create.restype = w.HANDLE
        close = kernel.CloseHandle
        close.argtypes, close.restype = [w.HANDLE], w.BOOL
        handle = create(str(corpus / "vision.md"), 0x10000, 7, None, 3, 0, None)
        assert handle != ctypes.c_void_p(-1).value
        try:
            with pytest.raises(confined.ConfinedError):
                confined.read_selected(corpus, ["vision.md"])
        finally:
            close(handle)

    def test_mid_open_hardlink_substitution(self, corpus, tmp_path):
        outside = tmp_path / "outside.md"
        outside.write_bytes(b"outside synthetic")
        original = confined._Windows.open_file

        def intercepted(reader, selector):
            (corpus / selector).unlink()
            os.link(outside, corpus / selector)
            return original(reader, selector)

        with mock.patch.object(confined._Windows, "open_file", intercepted):
            with mock.patch.object(confined._Windows, "read", side_effect=AssertionError("content read")):
                with pytest.raises(confined.ConfinedError):
                    confined.read_selected(corpus, ["vision.md"])

    @pytest.mark.parametrize("fault,expected_reason", [
        ("remote", "remote_volume"),
        ("filesystem", "unsupported_filesystem"),
        ("final_path", "generic"),
    ])
    def test_unsupported_volume_or_unverifiable_path_fails_closed(self, corpus, fault, expected_reason):
        original = confined._Windows.__init__

        def intercepted(reader, handles):
            original(reader, handles)
            if fault == "remote":
                reader.drive_type = lambda path: 4  # DRIVE_REMOTE
            elif fault == "filesystem":
                def other_fs(handle, label, label_len, serial, max_component, flags, name, name_len):
                    name.value = "FAT32"
                    return 1
                reader.volume_info = other_fs
            else:
                def other_path(handle, buffer, length, flags):
                    buffer.value = "\\" + "\\?\\C:\\unrelated"
                    return len(buffer.value)
                reader.final = other_path

        with mock.patch.object(confined._Windows, "__init__", intercepted):
            with pytest.raises(confined.ConfinedError) as caught:
                confined.read_selected(corpus, ["vision.md"])
            assert caught.value.reason == expected_reason

    def test_refs_volume_supported_with_file_id_info_and_reparse_checks(self, corpus):
        import ctypes

        original = confined._Windows.__init__

        def intercepted(reader, handles):
            original(reader, handles)

            def refs_fs(handle, label, label_len, serial, max_component, flags, name, name_len):
                name.value = "ReFS"
                return 1

            real_extra = reader.extra

            def refs_extra(handle, info_class, result, size):
                if info_class == 23:
                    ctypes.set_last_error(50)  # ERROR_NOT_SUPPORTED on ReFS
                    return 0
                return real_extra(handle, info_class, result, size)

            reader.volume_info = refs_fs
            reader.extra = refs_extra

        with mock.patch.object(confined._Windows, "__init__", intercepted):
            assert confined.read_selected(corpus, ["vision.md"]) == {"vision.md": b"synthetic vision\n"}

    def test_refs_without_file_id_info_fails_closed(self, corpus):
        original = confined._Windows.__init__

        def intercepted(reader, handles):
            original(reader, handles)

            def refs_fs(handle, label, label_len, serial, max_component, flags, name, name_len):
                name.value = "ReFS"
                return 1

            real_extra = reader.extra

            def no_file_id(handle, info_class, result, size):
                if info_class == 18:
                    return 0
                return real_extra(handle, info_class, result, size)

            reader.volume_info = refs_fs
            reader.extra = no_file_id

        with mock.patch.object(confined._Windows, "__init__", intercepted):
            with pytest.raises(confined.ConfinedError) as caught:
                confined.read_selected(corpus, ["vision.md"])
            assert caught.value.reason == "unsupported_filesystem"

    @pytest.mark.parametrize("attr", [0x400, 0x1000, 0x40000, 0x400000])
    def test_reparse_and_onedrive_cloud_attributes_rejected_with_hint(self, corpus, attr):
        original = confined._Windows.__init__

        def intercepted(reader, handles):
            original(reader, handles)
            real_info = reader.info

            def flagged(handle, ptr):
                ok = real_info(handle, ptr)
                if ok and not (ptr._obj.attributes & 0x10):
                    ptr._obj.attributes |= attr
                return ok

            reader.info = flagged

        with mock.patch.object(confined._Windows, "__init__", intercepted):
            with pytest.raises(confined.ConfinedError) as caught:
                confined.read_selected(corpus, ["vision.md"])
            assert caught.value.reason == "reparse_point"
            assert "OneDrive" in (caught.value.hint or "")

    def test_mid_open_parent_to_junction_substitution(self, corpus, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "focus.md").write_bytes(b"outside synthetic")
        original = confined._Windows.open_dir
        parent = corpus / "principles/work"
        moved = corpus / "principles/saved"

        def intercepted(reader, path):
            if Path(path) == parent:
                parent.rename(moved)
                self.junction(parent, outside)
            return original(reader, path)

        try:
            with mock.patch.object(confined._Windows, "open_dir", intercepted):
                with pytest.raises(confined.ConfinedError):
                    confined.read_selected(corpus, ["principles/work/focus.md"])
        finally:
            if moved.exists():
                os.rmdir(parent)
                moved.rename(parent)

    @pytest.mark.parametrize("root", [
        "\\" + "\\server\\share",
        "\\" + "\\?\\C:\\root",
        "\\" + "\\.\\C:\\root",
        "C:relative",
    ])
    def test_unc_and_device_roots_rejected(self, root):
        with pytest.raises(confined.ConfinedError):
            confined.read_selected(root, [])


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptors")
class TestPosix:
    def test_symlinks_in_all_ancestry_and_final_file(self, corpus, tmp_path):
        link = tmp_path / "link"
        link.symlink_to(corpus, target_is_directory=True)
        for root, paths in ((link, ["vision.md"]), (link / "principles", ["work/focus.md"])):
            with pytest.raises(confined.ConfinedError) as caught:
                confined.read_selected(root, paths)
            assert caught.value.reason == "reparse_point"
        (corpus / "link.md").symlink_to(corpus / "vision.md")
        with pytest.raises(confined.ConfinedError) as caught:
            confined.read_selected(corpus, ["link.md"])
        assert caught.value.reason == "reparse_point"

    def test_fifo_and_socket_are_not_read(self, corpus):
        import socket
        import tempfile
        os.mkfifo(corpus / "pipe.md")
        with pytest.raises(confined.ConfinedError):
            confined.read_selected(corpus, ["pipe.md"])
        # macOS limits AF_UNIX sockaddr_un.sun_path to 104 bytes; use a short resolved dir.
        base = Path("/private/tmp") if Path("/private/tmp").is_dir() else Path("/tmp").resolve()
        with tempfile.TemporaryDirectory(dir=base, prefix="ss-") as short_dir:
            short_root = Path(short_dir).resolve()
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(short_root / "s.md"))
                with pytest.raises(confined.ConfinedError):
                    confined.read_selected(short_root, ["s.md"])

    @pytest.mark.parametrize("mutation", ["same_size", "grow", "replace", "rename_parent", "late"])
    def test_concurrent_mutation_is_rejected(self, corpus, mutation):
        original = confined._Posix.read
        attempted = False

        def intercepted(reader, fd, count):
            nonlocal attempted
            data = original(reader, fd, count)
            if not attempted:
                attempted = True

                def mutate():
                    file = corpus / "vision.md"
                    if mutation == "rename_parent":
                        corpus.rename(corpus.with_name("moved"))
                    elif mutation == "replace":
                        file.unlink()
                        file.write_bytes(b"replacement")
                    else:
                        target = corpus / "principles/work/focus.md" if mutation == "late" else file
                        target.write_bytes(b"x" * (target.stat().st_size + (mutation == "grow")))

                thread = threading.Thread(target=mutate)
                thread.start()
                thread.join(10)
                assert not thread.is_alive()
            return data

        with mock.patch.object(confined._Posix, "read", intercepted):
            with pytest.raises(confined.ConfinedError):
                confined.read_selected(corpus, ["vision.md", "principles/work/focus.md"])


def test_unsupported_platform_fails_closed(corpus):
    with mock.patch.object(confined, "_platform", return_value="unsupported"):
        with pytest.raises(confined.ConfinedError):
            confined.read_selected(corpus, ["vision.md"])


def test_system_info_struct_layout():
    import ctypes

    assert confined._SystemInfo.wProcessorArchitecture.offset == 0
    assert confined._SystemInfo.wProcessorArchitecture.size == 2
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(confined._SystemInfo) == 48


def _fake_kernel32(arch_code):
    class _FakeFn:
        argtypes = None
        restype = None

        def __call__(self, ptr):
            ptr._obj.wProcessorArchitecture = arch_code

    class _FakeKernel32:
        GetNativeSystemInfo = _FakeFn()

    return _FakeKernel32()


@pytest.mark.parametrize("arch_code,expected_arch", [(9, "amd64"), (12, "arm64")])
@pytest.mark.parametrize("env_value", [None, "", "x86", "bogus"])
def test_windows_arm64_and_x64_platform_detection_ignores_env(
    monkeypatch, arch_code, expected_arch, env_value
):
    monkeypatch.setattr(confined.os, "name", "nt")
    monkeypatch.setattr(confined.sys, "platform", "win32")
    monkeypatch.setattr(confined.ctypes, "sizeof", lambda _: 8)
    monkeypatch.setattr(
        confined.ctypes, "WinDLL", lambda name, **kwargs: _fake_kernel32(arch_code), raising=False
    )
    if env_value is None:
        monkeypatch.delenv("PROCESSOR_ARCHITECTURE", raising=False)
        monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    else:
        monkeypatch.setenv("PROCESSOR_ARCHITECTURE", env_value)
        monkeypatch.setenv("PROCESSOR_ARCHITEW6432", env_value)
    assert confined._windows_native_arch() == expected_arch
    assert confined._platform() == "windows"


@pytest.mark.parametrize("arch_code", [0, 5, 6, 0xFFFF])
def test_windows_unsupported_arch_fails_closed_even_if_env_spoofed(monkeypatch, arch_code):
    monkeypatch.setattr(confined.os, "name", "nt")
    monkeypatch.setattr(confined.sys, "platform", "win32")
    monkeypatch.setattr(confined.ctypes, "sizeof", lambda _: 8)
    monkeypatch.setattr(
        confined.ctypes, "WinDLL", lambda name, **kwargs: _fake_kernel32(arch_code), raising=False
    )
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")
    monkeypatch.setenv("PROCESSOR_ARCHITEW6432", "AMD64")
    assert confined._windows_native_arch() is None
    assert confined._platform() == "unsupported"


def test_windows_32bit_wow64_mismatch_fails_closed(monkeypatch):
    monkeypatch.setattr(confined.os, "name", "nt")
    monkeypatch.setattr(confined.sys, "platform", "win32")
    monkeypatch.setattr(confined.ctypes, "sizeof", lambda _: 4)
    monkeypatch.setattr(
        confined.ctypes, "WinDLL", lambda name, **kwargs: _fake_kernel32(9), raising=False
    )
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")
    assert confined._platform() == "unsupported"


def test_windows_native_arch_kernel_error_fails_closed(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("synthetic kernel32 failure")

    monkeypatch.setattr(confined.os, "name", "nt")
    monkeypatch.setattr(confined.sys, "platform", "win32")
    monkeypatch.setattr(confined.ctypes, "sizeof", lambda _: 8)
    monkeypatch.setattr(confined.ctypes, "WinDLL", boom, raising=False)
    assert confined._windows_native_arch() is None
    assert confined._platform() == "unsupported"


@pytest.mark.skipif(os.name != "nt", reason="real Windows kernel GetNativeSystemInfo")
@pytest.mark.parametrize("env_value", [None, "x86", "bogus"])
def test_real_windows_confined_reads_ignore_processor_architecture_env(corpus, tmp_path, monkeypatch, env_value):
    if env_value is None:
        monkeypatch.delenv("PROCESSOR_ARCHITECTURE", raising=False)
        monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    else:
        monkeypatch.setenv("PROCESSOR_ARCHITECTURE", env_value)
        monkeypatch.setenv("PROCESSOR_ARCHITEW6432", env_value)
    assert confined._windows_native_arch() in {"amd64", "arm64"}
    assert confined._platform() == "windows"
    assert confined.read_selected(corpus, ["vision.md"]) == {"vision.md": b"synthetic vision\n"}
    policy = tmp_path / "policy.json"
    policy.write_bytes(b'{"version": 1, "allow": ["vision.md"]}')
    assert confined.read_confined_file(policy) == b'{"version": 1, "allow": ["vision.md"]}'


@pytest.mark.skipif(os.name != "posix", reason="real POSIX stripped environment")
def test_real_posix_confined_reads_under_empty_env(corpus, monkeypatch):
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    assert confined._platform() == "posix"
    assert confined.read_selected(corpus, ["vision.md"]) == {"vision.md": b"synthetic vision\n"}


def test_read_confined_file_mixed_case_and_hardlink_rejected(tmp_path):
    policy = tmp_path / "SpecSelf-Policy.json"
    policy.write_bytes(b'{"version": 1, "allow": []}')
    assert confined.read_confined_file(policy) == b'{"version": 1, "allow": []}'
    linked = tmp_path / "Linked-Policy.json"
    os.link(policy, linked)
    with pytest.raises(confined.ConfinedError) as caught:
        confined.read_confined_file(linked)
    assert caught.value.reason == "hardlink"
