"""Explicit local CLI. Initialization creates only empty structure and templates."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import ctypes
import json
import ntpath
import os
from pathlib import Path
import sys

try:
    from . import confined
    from .corpus import CorpusReader, ExposurePolicy
    from ._vendor.kit_validate import DOMAIN_ENUM
except ImportError:  # Support the old script entry point with explicit arguments.
    import confined
    from corpus import CorpusReader, ExposurePolicy
    from _vendor.kit_validate import DOMAIN_ENUM

TEMPLATES = ("principle.md", "vision.md", "journal-entry.md")


class InitError(ValueError):
    """Content-free initialization failure."""


class _WindowsInit(confined._Windows):
    """Exclusive creation returns the same handle we inspect and retain.

    NtCreateFile FILE_CREATE creates directories atomically with an open handle;
    mkdir followed by an unrelated open cannot prove ownership under substitution.
    All handles share neither writing nor deletion, blocking reparse mutation too.
    Failure cleanup uses the creation handles, never a name-based recursive delete.
    """

    def __init__(self, handles):
        super().__init__(handles)
        from ctypes import wintypes as w

        class UnicodeString(ctypes.Structure):
            _fields_ = [("length", w.USHORT), ("maximum", w.USHORT),
                        ("buffer", w.LPWSTR)]

        class ObjectAttributes(ctypes.Structure):
            _fields_ = [("length", w.ULONG), ("root", w.HANDLE),
                        ("name", ctypes.POINTER(UnicodeString)), ("attributes", w.ULONG),
                        ("security", ctypes.c_void_p), ("quality", ctypes.c_void_p)]

        class IOStatus(ctypes.Structure):
            _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]

        self.UnicodeString, self.ObjectAttributes, self.IOStatus = UnicodeString, ObjectAttributes, IOStatus
        self.ntcreate = ctypes.WinDLL("ntdll").NtCreateFile
        self.ntcreate.argtypes = [ctypes.POINTER(w.HANDLE), w.DWORD,
                                 ctypes.POINTER(ObjectAttributes), ctypes.POINTER(IOStatus),
                                 ctypes.c_void_p, w.DWORD, w.DWORD, w.DWORD, w.DWORD,
                                 ctypes.c_void_p, w.DWORD]
        self.ntcreate.restype = w.LONG
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.write_file = kernel.WriteFile
        self.write_file.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD,
                                    ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        self.write_file.restype = w.BOOL
        self.set_info = kernel.SetFileInformationByHandle
        self.set_info.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        self.set_info.restype = w.BOOL
        self.created = []
        self.closed = set()

    def _close_created(self, handle):
        if handle not in self.closed:
            self.close(handle)
            self.closed.add(handle)

    def create_entry(self, path, directory):
        from ctypes import wintypes as w
        self.check_dirs()
        # Every ancestor was inspected and is still held without delete sharing.
        name_text = "\\??\\" + path
        buffer = ctypes.create_unicode_buffer(name_text)
        length = len(name_text.encode("utf-16-le"))
        if length > 65532:
            raise InitError()
        name = self.UnicodeString(length, length + 2, ctypes.cast(buffer, w.LPWSTR))
        attributes = self.ObjectAttributes(ctypes.sizeof(self.ObjectAttributes), None,
                                            ctypes.pointer(name), 0x40, None, None)
        handle, status = w.HANDLE(), self.IOStatus()
        # DELETE permits cleanup through this exact handle, never through a path.
        access = 0x10000 | 0x100000 | 0x80 | (1 if directory else 0x40000000)
        result = self.ntcreate(ctypes.byref(handle), access, ctypes.byref(attributes),
                               ctypes.byref(status), None, 0x80, 1,
                               2, 0x00200000 | 0x20 | (1 if directory else 0x40), None, 0)
        if result < 0:
            if result & 0xFFFFFFFF == 0xC0000035:
                raise FileExistsError()
            raise InitError()
        value = handle.value
        self.handles.callback(self._close_created, value)
        self.created.append((value, path, directory))
        state = self._inspect(value, path, directory)
        if directory:
            self.dirs[path] = (value, state.identity)
        return value

    def write(self, handle, data):
        offset = 0
        while offset < len(data):
            chunk = data[offset:offset + 65536]
            buffer = ctypes.create_string_buffer(chunk)
            written = ctypes.c_ulong()
            if (not self.write_file(handle, buffer, len(chunk), ctypes.byref(written), None)
                    or not 0 < written.value <= len(chunk)):
                raise InitError()
            offset += written.value

    def rollback(self):
        # The handles identify exactly our entries even during a failed operation.
        # A nonempty directory (including a concurrently added foreign file) stays.
        for handle, path, directory in reversed(self.created):
            try:
                self._inspect(handle, path, directory)
                delete = ctypes.c_ubyte(1)
                self.set_info(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete))
            except Exception:
                pass
            finally:
                self._close_created(handle)


def _init_root(root):
    if not isinstance(root, str) or not root or "\x00" in root or len(root) > 30000:
        raise InitError()
    root = root.replace("/", "\\")
    drive, tail = ntpath.splitdrive(root)
    if root.startswith("\\\\") or (drive and not tail.startswith("\\")):
        raise InitError()
    for part in tail.split("\\"):
        if part and part != "." and (part == ".." or part.endswith((".", " "))
                     or ":" in part or part.split(".")[0].lower() in confined._RESERVED):
            raise InitError()
    absolute = ntpath.abspath(root)
    parent, name = ntpath.split(absolute.rstrip("\\"))
    if not parent or not name or name.endswith(":"):
        raise InitError()
    return parent, ntpath.join(parent, name)


def init_corpus(root):
    # Creation on other platforms is deliberately denied until its write/rollback
    # confinement is verified there. The read-only reader has a POSIX backend.
    if confined._platform() != "windows":
        raise InitError()
    parent, root = _init_root(root)
    templates = confined.read_selected(
        Path(__file__).parent / "_vendor" / "templates", list(TEMPLATES))
    with ExitStack() as handles:
        creator = _WindowsInit(handles)
        creator.prepare(parent)
        root = ntpath.join(creator.root, ntpath.basename(root))
        try:
            try:
                creator.create_entry(root, True)
            except FileExistsError:
                _, root = creator._open_root_dir(root)
            if os.listdir(root):
                raise InitError()
            expected = {root: {"principles", "journal", "templates"}}
            principles = ntpath.join(root, "principles")
            creator.create_entry(principles, True)
            expected[principles] = set(DOMAIN_ENUM)
            for domain in sorted(DOMAIN_ENUM):
                path = ntpath.join(principles, domain)
                creator.create_entry(path, True)
                expected[path] = set()
            journal = ntpath.join(root, "journal")
            creator.create_entry(journal, True)
            expected[journal] = set()
            template_dir = ntpath.join(root, "templates")
            creator.create_entry(template_dir, True)
            expected[template_dir] = set(TEMPLATES)
            for name in TEMPLATES:
                path = ntpath.join(template_dir, name)
                handle = creator.create_entry(path, False)
                creator.write(handle, templates[name])
                creator._inspect(handle, path, False)
            creator.check_dirs()
            if any(set(os.listdir(path)) != names for path, names in expected.items()):
                raise InitError()
        except Exception:
            creator.rollback()
            raise InitError() from None


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default error can echo arbitrary caller-supplied paths.
        self.exit(2, "specself: invalid arguments. Use init ROOT, doctor ROOT --allow RELPATH, "
                  "or mcp ROOT [--allow RELPATH]. Ambient/cloud sources are unsupported.\n")


def _parser():
    parser = _Parser(prog="specself", description="Explicitly selected local Markdown; no cloud or ambient defaults.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create empty structure and unchanged templates (Windows x64, local NTFS).").add_argument("root")
    for command in ("doctor", "mcp"):
        child = commands.add_parser(command)
        child.add_argument("root")
        child.add_argument("--allow", action="append", default=[], metavar="RELPATH")
        child.add_argument("--journal-since", metavar="YYYY-MM-DD")
    return parser


def _invalid_snapshot():
    return {"scope": "selected-files", "valid": False, "files_checked": 0,
            "errors": ["Selected snapshot could not be validated safely."], "warnings": []}


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "doctor" and not args.allow:
        parser.error("Explicit selection required")
    if args.command == "init":
        try:
            init_corpus(args.root)
        except Exception:
            print("specself: initialization refused or failed safely.", file=sys.stderr)
            return 1
        print(json.dumps({"created": True, "corpus_files": 0}))
        return 0
    try:
        reader = CorpusReader(args.root, ExposurePolicy(args.allow, args.journal_since))
        if args.command == "doctor":
            report = reader.validate_snapshot()
            print(json.dumps(report, ensure_ascii=True, allow_nan=False))
            return 0 if report["valid"] else 1
        if __package__:
            from . import tools_corpus
            from .stdio_server import serve
        else:
            import tools_corpus
            from stdio_server import serve
        tools_corpus.set_reader(reader)
        try:
            return serve()
        finally:
            tools_corpus.set_reader(None)
    except Exception:
        if args.command == "doctor":
            print(json.dumps(_invalid_snapshot()))
        else:
            print("specself: local session could not run safely.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
