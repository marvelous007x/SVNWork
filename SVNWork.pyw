"""SVN Work. Requires Python 3.10+, Tk, SVN and Git for ignore rules."""
from configparser import ConfigParser
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from datetime import datetime
from functools import cache
import gettext
import json
import locale
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tkinter as tk
import winreg
from tkinter import font, messagebox, ttk
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from urllib.parse import unquote
from xml.etree import ElementTree as ET


APP_NAME = "SVN Work"
RULES_NAME = ".svnignore"
LANGUAGE = "en"
_ = gettext.translation("SVNWork", localedir=Path(__file__).resolve().parent / "locale",
                        languages=[LANGUAGE], fallback=True).gettext


def decode(data):
    for codec in ("utf-8-sig", "mbcs" if os.name == "nt" else locale.getpreferredencoding(False)):
        try:
            return data.decode(codec)
        except UnicodeDecodeError:
            pass
    return data.decode(errors="replace")


def svn_error_text(data):
    return re.sub(r"(?m)^svn:", "SVN:", decode(data)).strip()


def svn(root, *args, on_output=None):
    binary = shutil.which("svn") or str(Path(os.getenv("ProgramFiles", "C:/Program Files"))
                                        / "TortoiseSVN/bin/svn.exe")
    command = [binary, "--non-interactive", *args]
    options = dict(cwd=root, stdin=subprocess.DEVNULL, env=dict(os.environ, LANGUAGE=LANGUAGE),
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if on_output is not None:
        with tempfile.TemporaryFile() as errors:
            output = bytearray()
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, **options) as process:
                for line in process.stdout:
                    output.extend(line)
                    on_output(decode(line).rstrip("\r\n"))
                returncode = process.wait()
            errors.seek(0)
            error = svn_error_text(errors.read())
        if returncode:
            raise RuntimeError(error or _("The SVN command failed."))
        if error:
            on_output(error)
        return bytes(output)
    result = subprocess.run(command, capture_output=True, **options)
    if result.returncode:
        raise RuntimeError(svn_error_text(result.stderr) or _("The SVN command failed."))
    return result.stdout


def target(path):
    return "./" + path + ("@" if "@" in path else "")


def tortoise_proc():
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"Software\TortoiseSVN") as key:
            proc = winreg.QueryValueEx(key, "ProcPath")[0]
    except OSError:
        proc = None
    if not proc or not Path(proc).is_file():
        proc = shutil.which("TortoiseProc.exe")
    return proc


def run_tortoise_paths(action, root, paths, window):
    proc = tortoise_proc()
    if not proc:
        raise FileNotFoundError(_("TortoiseProc.exe was not found. Check your TortoiseSVN installation."))
    with tempfile.TemporaryDirectory() as tmp:
        path_file = Path(tmp) / "targets"
        contents = "\n".join((root / path).as_posix() for path in sorted(paths))
        path_file.write_text(contents + "\n", encoding="utf-16-le", newline="\n")
        command = f'"{proc}" /command:{action} /pathfile:"{path_file}" /hwnd:{window}'
        return subprocess.run(command, executable=proc, cwd=Path(proc).parent).returncode


def open_tortoise_diff(path, unversioned):
    proc = tortoise_proc()
    if not proc:
        raise FileNotFoundError(_("TortoiseProc.exe was not found. Check your TortoiseSVN installation."))
    command = f'"{proc}" /command:diff /path:"{path}"'
    if unversioned:
        # An external viewer can outlive TortoiseProc. Keep a reusable empty baseline.
        empty = Path(tempfile.gettempdir()) / "SVNWork" / "empty-base"
        empty.parent.mkdir(exist_ok=True)
        empty.touch(exist_ok=True)
        command += f' /path2:"{empty}"'
    subprocess.Popen(command, executable=proc, cwd=Path(proc).parent)


@contextmanager
def windows_shell():
    ole = ctypes.OleDLL("ole32")
    ole.CoInitialize(None)
    try:
        yield ctypes.WinDLL("shell32")
    finally:
        ole.CoUninitialize()


def open_with(window, path):
    class OpenAsInfo(ctypes.Structure):
        _fields_ = [("file", wintypes.LPCWSTR), ("file_class", wintypes.LPCWSTR), ("flags", wintypes.DWORD)]

    with windows_shell() as shell:
        show = shell.SHOpenWithDialog
        show.argtypes = (wintypes.HWND, ctypes.POINTER(OpenAsInfo))
        show.restype = ctypes.HRESULT
        try:
            show(window, ctypes.byref(OpenAsInfo(str(path), None, 0x0004)))  # OAIF_EXEC
        except OSError as exc:
            if (exc.winerror or 0) & 0xFFFFFFFF != 0x800704C7:  # ERROR_CANCELLED
                raise


def explore_to(path):
    with windows_shell() as shell:
        make_id = shell.ILCreateFromPathW
        make_id.argtypes = (wintypes.LPCWSTR,)
        make_id.restype = ctypes.c_void_p
        item = make_id(str(path))
        if not item:
            raise FileNotFoundError(str(path))
        select = shell.SHOpenFolderAndSelectItems
        select.argtypes = (ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.DWORD)
        select.restype = ctypes.HRESULT
        free = ctypes.WinDLL("ole32").CoTaskMemFree
        free.argtypes = (ctypes.c_void_p,)
        free.restype = None
        try:
            select(item, 0, None, 0)
        finally:
            free(item)


def recycle(window, paths):
    class FileOperation(ctypes.Structure):
        _fields_ = [("window", wintypes.HWND), ("function", wintypes.UINT), ("source", wintypes.LPCWSTR),
                    ("destination", wintypes.LPCWSTR), ("flags", wintypes.WORD), ("aborted", wintypes.BOOL),
                    ("mappings", ctypes.c_void_p), ("progress_title", wintypes.LPCWSTR)]

    with windows_shell() as shell:
        operate = shell.SHFileOperationW
        operate.argtypes = (ctypes.POINTER(FileOperation),)
        operate.restype = ctypes.c_int
        # FO_DELETE with FOF_ALLOWUNDO and FOF_NO_CONNECTED_ELEMENTS.
        source = ctypes.create_unicode_buffer("\0".join(map(str, paths)) + "\0")
        operation = FileOperation(window, 3, ctypes.cast(source, wintypes.LPCWSTR), None, 0x2040)
        result = operate(ctypes.byref(operation))
        if result and not operation.aborted:
            raise OSError(_("Windows could not delete the selected paths (error {code}).").format(code=result))


def project(directory):
    directory = Path(directory).resolve()
    for parent in (directory, *directory.parents):
        if (parent / ".svn" / "wc.db").is_file():
            directory = parent
            break
    entry = ET.fromstring(svn(directory, "info", "--xml", ".")).find("entry")
    root = Path(entry.findtext("wc-info/wcroot-abspath"))
    return root, root / ".svn" / RULES_NAME


def commit_destination(root, scope):
    directory = Path(scope)
    if not (root / directory).is_dir():
        directory = directory.parent
    local_directory = str(root / directory)
    try:
        info = svn(root, "info", "--xml", "--", target(directory.as_posix()))
        url = ET.fromstring(info).findtext("entry/url")
    except (OSError, RuntimeError, ET.ParseError):
        return local_directory
    return url or local_directory


def rules_text(file):
    try:
        return file.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        if file.parent.name.casefold() == ".svn":
            working_copy = file.parent.parent
            for legacy in (file.with_name(".SVNignore"), working_copy / file.name, working_copy / ".SVNignore"):
                try:
                    return legacy.read_text(encoding="utf-8-sig")
                except FileNotFoundError:
                    pass
    return ""


class GitIgnore:
    def __init__(self, git_repo, options, rules, tree, writer, process, errors):
        self.git_repo = git_repo
        self.options = options
        self.rules = rules
        self.tree = tree
        self.writer = writer
        self.process = process
        self.errors = errors
        self.created = {tree}

    def directory_candidates(self, root, scope):
        if not (root / scope).is_dir():
            return ()
        listing = subprocess.run([*self.git_repo, "--work-tree", str(root), "--literal-pathspecs",
                                  "ls-files", "--others", "--ignored", "--directory", "-z",
                                  "--exclude=.svn/", "--exclude=_svn/", "--exclude-from", str(self.rules),
                                  "--", scope], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, **self.options)
        if listing.returncode:
            raise RuntimeError(f"Ignored directory discovery failed (Git exit code {listing.returncode}): "
                               f"{decode(listing.stderr).strip()}")
        subject = Path(scope)
        return [path for raw in listing.stdout.split(b"\0") if raw.endswith(b"/")
                if (path := Path(decode(raw[:-1]))) != subject and path.is_relative_to(subject)
                and all(part.casefold() not in {".svn", "_svn"} for part in path.parts)]

    def _send(self, names):
        self.process.stdin.write(b"\0".join(names) + b"\0")
        self.process.stdin.flush()

    def matches(self, items):
        paths = []
        for path, directory in items:
            if path == ".":
                continue
            # Git uses the directory on disk to distinguish dir/ from dir/*.
            item = self.tree / path
            folder = item if directory else item.parent
            if folder not in self.created:
                folder.mkdir(parents=True, exist_ok=True)
                self.created.add(folder)
            paths.append(path)
        if not paths:
            return set()

        names = [path.encode("utf-8") for path in paths]
        # Drain stdout while writing so neither pipe can fill and block the other.
        write = self.writer.submit(self._send, names)
        parts = []
        remaining = 4 * len(names)
        while remaining > 0:
            part = self.process.stdout.read1(65536)
            if not part:
                self.errors.seek(0)
                raise RuntimeError(decode(self.errors.read()).strip() or _("Git ignore matching stopped."))
            parts.append(part)
            remaining -= part.count(0)
        write.result()
        fields = b"".join(parts).split(b"\0")
        if remaining or fields[-1] or fields[3::4] != names:
            raise RuntimeError(_("Git returned an unexpected ignore result."))
        return {path for path, pattern in zip(paths, fields[2::4])
                if pattern and not pattern.startswith(b"!")}


@contextmanager
def git_ignore_matcher(text):
    git = shutil.which("git.exe")
    if not git:
        for location in (Path(os.getenv("ProgramFiles", "C:/Program Files")),
                         Path(os.getenv("LOCALAPPDATA", "")) / "Programs"):
            candidate = location / "Git/cmd/git.exe"
            if candidate.is_file():
                git = str(candidate)
                break
    if not git:
        raise FileNotFoundError(_("Install Git for Windows to use .svnignore rules."))

    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_FLUSH="1")
    options = dict(env=env, creationflags=subprocess.CREATE_NO_WINDOW)
    with tempfile.TemporaryDirectory(prefix="SVNWork-ignore-") as scratch, tempfile.TemporaryFile() as errors:
        base = Path(scratch)
        repo = base / "repo"
        tree = base / "tree"
        tree.mkdir()
        rules = base / ".gitignore"
        rules.write_text(text, encoding="utf-8", newline="\n")
        # Keep Git's metadata outside the tree so only .svnignore supplies patterns.
        init = subprocess.run([git, "init", "--quiet", "--template=", str(repo)],
                              cwd=base, stdin=subprocess.DEVNULL, capture_output=True, **options)
        if init.returncode:
            raise RuntimeError(decode(init.stderr).strip() or _("Could not initialize Git ignore matching."))
        git_repo = [git, "--git-dir", str(repo / ".git")]
        command = [*git_repo, "--work-tree", str(tree),
                   "-c", f"core.excludesFile={rules}", "check-ignore", "--no-index",
                   "--stdin", "-z", "--verbose", "--non-matching"]
        with ThreadPoolExecutor(max_workers=1) as writer, subprocess.Popen(
                command, cwd=tree, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=errors, **options) as process:
            try:
                yield GitIgnore(git_repo, options, rules, tree, writer, process, errors)
            finally:
                writer.shutdown()
                # Let Git for Windows release the work tree before temporary-directory cleanup.
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass


def save_rules(file, text):
    replace_text(file, text)


def replace_text(file, text):
    with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as out:
        temp = Path(out.name)
    try:
        temp.write_text(text, encoding="utf-8")
        temp.replace(file)
    finally:
        temp.unlink(missing_ok=True)


def read_preferences(file):
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class Change:
    path: str
    state: str
    directory: bool
    default: bool
    enabled: bool
    property_status: str = ""
    lock_owner: str = ""
    copied: bool = False

    def same_selection_state(self, other):
        # Default selection, property text and lock owner may change independently.
        return other is not None and (
            self.path, self.state, self.directory, self.enabled, self.copied
        ) == (
            other.path, other.state, other.directory, other.enabled, other.copied
        )


LABELS = {"modified": _("Modified"), "added": _("Added"), "deleted": _("Deleted"),
          "replaced": _("Replaced"), "unversioned": _("Unversioned"), "conflicted": _("Conflicted"),
          "missing": _("Missing"), "obstructed": _("Obstructed"), "incomplete": _("Incomplete"),
          "props": _("Properties modified")}
PROPERTY_LABELS = {"normal": _("Normal"), "modified": LABELS["modified"],
                   "conflicted": LABELS["conflicted"]}
REMOVALS = {"deleted", "missing"}


def svn_global_ignores():
    patterns = ("*.o *.lo *.la *.al .libs *.so *.so.[0-9]* *.a *.pyc *.pyo __pycache__ "
                "*.rej *~ #*# .#* .*.swp .DS_Store [Tt]humbs.db")
    registry = r"Software\Tigris.org\Subversion\Config\miscellany"
    for hive, environment in ((winreg.HKEY_LOCAL_MACHINE, "PROGRAMDATA"), (winreg.HKEY_CURRENT_USER, "APPDATA")):
        try:
            with winreg.OpenKey(hive, registry) as key:
                patterns = winreg.QueryValueEx(key, "global-ignores")[0]
        except FileNotFoundError:
            pass
        if directory := os.environ.get(environment):
            config = ConfigParser(strict=False, interpolation=None)
            config.read(Path(directory) / "Subversion" / "config", encoding="utf-8-sig")
            patterns = config.get("miscellany", "global-ignores", fallback=patterns)
    return patterns.split()


def nested_working_copy_check(root):
    @cache
    def in_nested_copy(path):
        parent = path.parent
        if path == parent:
            return False
        return in_nested_copy(parent) or any(
            (root / path / name / "wc.db").is_file() for name in (".svn", "_svn"))

    return in_nested_copy


def app_data_directory():
    local_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return local_data / APP_NAME


def record_scan_failure(root, scope, reason):
    record = {
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "event": "scan_failed",
        "working_copy": str(root),
        "scope": str(root / scope),
        "reason": reason,
    }
    directory = app_data_directory()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "scan.log").open("a", encoding="utf-8") as log:
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
    except (OSError, UnicodeError):
        return _("Scan stopped. Could not write scan.log.")
    return _("Scan stopped. Open log folder.")


def changes(root, rules, *, scope=".", on_scan_failure=None):
    subject = Path(scope)
    in_nested_copy = nested_working_copy_check(root)
    if in_nested_copy(subject):
        return {}
    try:
        if not rules:
            return scan_changes(root, lambda items: set(), in_nested_copy, scope=scope)
        with git_ignore_matcher(rules) as matcher:
            if (root / subject).is_dir() and subject.as_posix() in matcher.matches([(subject.as_posix(), True)]):
                return {}
            directories = matcher.directory_candidates(root, scope)
            # Git can list a parent whose contents are all ignored. Confirm the directory itself matches.
            excluded = {Path(path) for path in matcher.matches(
                (path.as_posix(), True) for path in directories if not in_nested_copy(path))}
            return scan_changes(root, matcher.matches, in_nested_copy, scope=scope, excluded=excluded)
    except (OSError, RuntimeError, UnicodeError, ET.ParseError) as exc:
        notice = record_scan_failure(root, scope, str(exc))
        if on_scan_failure is not None:
            on_scan_failure(notice)
        raise


def status_for_paths(root, paths, *options):
    xml = ET.Element("status")
    batch = []
    size = 0
    for path in sorted(paths):
        argument = target(path.as_posix())
        length = len(subprocess.list2cmdline([argument]).encode("utf-16-le")) + 2
        if batch and size + length > 56000:
            xml.extend(ET.fromstring(svn(root, "status", "--xml", "--ignore-externals", *options, "--", *batch)))
            batch = []
            size = 0
        batch.append(argument)
        size += length
    if batch:
        xml.extend(ET.fromstring(svn(root, "status", "--xml", "--ignore-externals", *options, "--", *batch)))
    return xml


def status_without_ignored_directories(root, subject, excluded, verbose, in_nested_copy):
    # SVN reports the immediate children before we choose which branches to descend into.
    split_paths = {parent for path in excluded for parent in path.parents if parent.is_relative_to(subject)}
    xml = ET.Element("status")
    shallow = {subject}
    deep = set()
    while shallow:
        current = shallow
        shallow = set()
        level = status_for_paths(root, current, "--verbose", "--depth", "immediates")
        for group in level.findall("target"):
            directory = Path(group.get("path"))
            for entry in group.findall("entry"):
                path = Path(entry.get("path"))
                if path == directory:
                    if path != subject:
                        group.remove(entry)
                    continue
                if path in excluded or in_nested_copy(path):
                    group.remove(entry)
                    continue
                wc = entry.find("wc-status")
                item = wc.get("item")
                if item in {"unversioned", "ignored", "external"} or wc.get("file-external") == "true":
                    continue
                if path in split_paths:
                    shallow.add(path)
                elif (root / path).is_dir() or item in REMOVALS | {"obstructed", "incomplete"}:
                    deep.add(path)
        xml.extend(level)
    xml.extend(status_for_paths(root, deep, *verbose))
    return xml


@dataclass(frozen=True, slots=True)
class StatusCandidate:
    path: Path
    relative_name: str
    state: str
    property_status: str
    directory: bool
    status: ET.Element
    in_ignored_changelist: bool


def read_change_candidates(root, subject, excluded, in_nested_copy):
    options = ("--xml", "--ignore-externals")

    def status_entries(xml):
        entries = xml.findall("target/entry") + xml.findall("changelist/entry")
        return [entry for entry in entries if ((wc := entry.find("wc-status")).get("item") != "normal"
                or wc.get("props") in {"modified", "conflicted"} or wc.get("tree-conflicted") == "true")
                and not in_nested_copy(Path(entry.get("path")))]

    def removal_paths(entries):
        return {Path(entry.get("path")).as_posix() for entry in entries
                if entry.find("wc-status").get("item") in REMOVALS}

    def removal_directories(paths):
        if not paths:
            return set()
        with tempfile.TemporaryDirectory() as tmp:
            arguments = target_arguments(paths, Path(tmp) / "info-targets")
            info = ET.fromstring(svn(root, "info", "--xml", "--depth", "empty", *arguments))
            return {Path(entry.get("path")).as_posix() for entry in info.findall("entry")
                    if entry.get("kind") == "dir"}

    # An explicit child target can be inside a scheduled deletion. At the root, detect
    # removed directories first because SVN can omit their children in non-verbose output.
    verbose = () if subject == Path(".") else ("--verbose",)
    if excluded:
        xml = status_without_ignored_directories(root, subject, excluded, verbose, in_nested_copy)
    else:
        xml = ET.fromstring(svn(root, "status", *verbose, *options, "--", target(subject.as_posix())))
    entries = status_entries(xml)
    removed = removal_paths(entries)
    removed_dirs = removal_directories(removed)
    if not verbose and removed_dirs:
        top_removed = {Path(path) for path in removed_dirs if not any(
            parent.as_posix() in removed_dirs for parent in Path(path).parents)}
        details = ET.Element("status")
        unpruned = set()
        for directory in sorted(top_removed):
            children = {path for path in excluded if path.is_relative_to(directory)}
            if children:
                details.extend(status_without_ignored_directories(
                    root, directory, children, ("--verbose",), in_nested_copy))
            else:
                unpruned.add(directory)
        details.extend(status_for_paths(root, unpruned, "--verbose"))
        details_entries = status_entries(details)
        xml.extend(details)
        entries.extend(details_entries)
        all_removed = removed | removal_paths(details_entries)
        removed_dirs |= removal_directories(all_removed - removed)
        removed = all_removed

    unchecked = {e.get("path") for cl in xml.findall("changelist")
                 if cl.get("name") == "ignore-on-commit" for e in cl.findall("entry")}
    if subject != Path("."):
        ancestors = [target(parent.as_posix()) for parent in subject.parents]
        status = ET.fromstring(svn(root, "status", "--xml", "--ignore-externals", "--depth", "empty",
                                   "--", *ancestors))
        entries.extend(entry for entry in status.findall("target/entry")
                       if entry.find("wc-status").get("item") in {"unversioned", "added"}
                       and not in_nested_copy(Path(entry.get("path"))))

    candidates = []
    for entry in entries:
        raw = entry.get("path")
        entry_path = Path(raw)
        if entry_path == Path(RULES_NAME) or any(part.casefold() in {".svn", "_svn"} for part in entry_path.parts):
            continue
        path = entry_path.as_posix()
        wc = entry.find("wc-status")
        state = wc.get("item")
        property_status = wc.get("props", "none")
        if wc.get("tree-conflicted") == "true" or property_status == "conflicted":
            state = "conflicted"
        elif state == "normal" and property_status == "modified":
            state = "props"
        if state not in LABELS or wc.get("file-external") == "true":
            continue
        directory = path in removed_dirs if path in removed else (root / path).is_dir()
        candidates.append(StatusCandidate(entry_path, path, state, property_status, directory, wc, raw in unchecked))

    return candidates


def directory_ignore_patterns(root, base, defaults):
    properties = ET.fromstring(svn(root, "proplist", "--xml", "--verbose", "--show-inherited-props",
                                    "--", target(base.as_posix())))
    return defaults + [
        pattern for prop in properties.findall(".//property") + properties.findall(".//inherited_property")
        if prop.get("name") == "svn:global-ignores"
        for pattern in (prop.text or "").splitlines()
    ]


@cache
def svn_glob_matcher():
    binaries = (shutil.which("svn"), tortoise_proc(),
                str(Path(os.getenv("ProgramFiles", "C:/Program Files")) / "TortoiseSVN/bin/svn.exe"))
    for binary in binaries:
        if binary:
            for name in ("libapr_tsvn.dll", "libapr-1.dll"):
                try:
                    match = ctypes.CDLL(str(Path(binary).parent / name)).apr_fnmatch
                except (OSError, AttributeError):
                    continue
                match.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
                match.restype = ctypes.c_int
                return match
    raise FileNotFoundError(_("The SVN ignore matching library was not found. Check your TortoiseSVN installation."))


def unversioned_changes(root, folder, subject, patterns, ignored, select_on_open):
    match = svn_glob_matcher() if patterns else None
    patterns = [pattern.encode("utf-8") for pattern in patterns]
    pending = [folder]
    while pending:
        candidates = []
        for _ in range(min(len(pending), 1024)):
            item = pending.pop()
            if item.name.casefold() in {".svn", "_svn"}:
                continue
            try:
                info = item.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            reparse = info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            directory = item.is_dir() if reparse else stat.S_ISDIR(info.st_mode)
            if directory and (reparse or (item / ".svn").is_dir() or (item / "_svn").is_dir()):
                continue
            name = item.name.encode("utf-8")
            # SVN uses APR glob matching on the UTF-8 basename.
            if any(match(pattern, name, 0) == 0 for pattern in patterns):
                continue
            path = item.relative_to(root)
            candidates.append((item, path, path.as_posix(), directory))

        ignored_paths = ignored((name, directory) for _, _, name, directory in candidates)
        for item, path, name, directory in candidates:
            if name in ignored_paths:
                continue
            yield Change(name, "unversioned", directory, select_on_open and path == subject, True, "none")
            if directory:
                if subject.is_relative_to(path) and subject != path:
                    pending.append(root / path / subject.relative_to(path).parts[0])
                else:
                    pending.extend(item.iterdir())


def scan_changes(root, ignored, in_nested_copy, *, scope=".", excluded=()):
    subject = Path(scope)
    candidates = read_change_candidates(root, subject, excluded, in_nested_copy)
    rows = {}
    blocked_dirs = set()
    deleted_dirs = set()
    svn_ignores = {}
    defaults = None
    select_on_open = True
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\TortoiseSVN") as key:
            select_on_open = bool(winreg.QueryValueEx(key, "SelectFilesForCommit")[0])
    except OSError:
        pass

    ignored_paths = ignored((candidate.relative_name, candidate.directory) for candidate in candidates)
    for candidate in sorted(candidates, key=lambda candidate: len(candidate.path.parts)):
        path = candidate.relative_name
        state = candidate.state
        directory = candidate.directory
        if path in rows:
            continue
        parents = {p.as_posix() for p in candidate.path.parents}
        if parents & blocked_dirs or (state not in REMOVALS and parents & deleted_dirs):
            continue
        if directory and state in REMOVALS:
            deleted_dirs.add(path)
        if path in ignored_paths:
            if directory:
                blocked_dirs.add(path)
            continue
        if directory and state == "unversioned":
            base = candidate.path.parent
            if base not in svn_ignores:
                if defaults is None:
                    defaults = svn_global_ignores()
                svn_ignores[base] = directory_ignore_patterns(root, base, defaults)
            rows.update((row.path, row) for row in unversioned_changes(
                root, root / candidate.path, subject, svn_ignores[base], ignored, select_on_open))
            blocked_dirs.add(path)
            continue
        enabled = state in {"modified", "added", "deleted", "missing", "replaced", "unversioned", "props"}
        wc = candidate.status
        copied = wc.get("copied") == "true"
        default = select_on_open and enabled and (state not in {"unversioned", "missing"}
                                                  or candidate.path == subject or copied)
        rows[path] = Change(path, state, directory, default and not candidate.in_ignored_changelist, enabled,
                            candidate.property_status, wc.findtext("lock/owner", default=""), copied)
    if subject == Path("."):
        return rows
    scoped = {path for path in rows if Path(path).is_relative_to(subject)}
    required = {parent for path in scoped if rows[path].enabled for parent in pending_parents(rows, path)}
    return {path: row for path, row in rows.items() if path in scoped or path in required}


def target_arguments(paths, targets_file):
    arguments = ["--", *(target(p) for p in sorted(paths))]
    if len(subprocess.list2cmdline(arguments).encode("utf-16-le")) <= 56000:
        return arguments
    text = "\n".join(arguments[1:]) + "\n"
    encoding = "mbcs" if os.name == "nt" else locale.getpreferredencoding(False)
    encoded = text.encode(encoding)
    if encoded.decode(encoding) != text:
        raise ValueError(_("Some paths cannot be written in the system encoding. Select fewer files and try again."))
    targets_file.write_bytes(encoded)
    return ["--targets", str(targets_file)]


def validate_selection(root, rules, selected, *, scope=".", on_scan_failure=None):
    current = changes(root, rules, scope=scope, on_scan_failure=on_scan_failure)
    for row in selected:
        if not row.enabled or not row.same_selection_state(current.get(row.path)):
            raise ValueError(_("The status or ignore rules for {path} changed. Refresh and try again.")
                             .format(path=row.path))
    return current


def pending_parents(rows, path):
    state = rows[path].state
    for parent in Path(path).parents:
        if (row := rows.get(parent.as_posix())) and row.directory and (
                row.state in {"added", "unversioned", "replaced"}
                or (row.state in REMOVALS and state in REMOVALS)):
            yield row.path


def commit_targets(root, selected, rules, scope, *, on_scan_failure=None):
    paths = {r.path for r in selected}
    current = validate_selection(root, rules, selected, scope=scope, on_scan_failure=on_scan_failure)
    ancestors = [target(p.as_posix()) for p in Path(scope).parents if p != Path(".")]
    if ancestors:
        statuses = ET.fromstring(svn(root, "status", "--xml", "--ignore-externals",
                                     "--depth", "empty", "--", *ancestors))
        for entry in statuses.findall("target/entry"):
            wc = entry.find("wc-status")
            ancestor = Path(entry.get("path")).as_posix()
            if (wc.get("item") in REMOVALS | {"replaced", "conflicted", "obstructed"}
                    or (wc.get("item") == "added" and ancestor not in paths)
                    or (wc.get("copied") == "true" and ancestor not in paths)
                    or wc.get("tree-conflicted") == "true"):
                raise ValueError(_("An ancestor directory has pending tree changes: {path}. "
                                   "Open the commit window from that directory.")
                                 .format(path=ancestor))
    for row in selected:
        for parent in pending_parents(current, row.path):
            if parent not in paths:
                raise ValueError(_("Also select the parent directory {path}.").format(path=parent))
    if rules:
        trees = [row.path for row in selected
                 if (row.state == "replaced" or (row.directory and
                     (row.state in REMOVALS or (row.state == "added" and row.copied))))
                 and not any(parent in paths for parent in pending_parents(current, row.path)
                             if current[parent].state in REMOVALS)]
        validate_tree_ignores(root, rules, trees)
    return paths


def validate_tree_ignores(root, rules, trees):
    if not rules or not trees:
        return
    with tempfile.TemporaryDirectory() as tmp, git_ignore_matcher(rules) as matcher:
        arguments = target_arguments(trees, Path(tmp) / "tree-targets")
        xml = ET.fromstring(svn(root, "info", "--xml", "--depth", "infinity", *arguments))
        entries = xml.findall("entry")
        copied_dirs = {Path(entry.get("path")) for entry in entries
                       if entry.get("kind") == "dir" and entry.findtext("wc-info/copy-from-url")}
        items = []
        for entry in entries:
            path = Path(entry.get("path")).as_posix()
            directory = entry.get("kind") == "dir"
            if directory and entry.findtext("wc-info/depth") != "infinity":
                raise ValueError(_("Cannot verify ignored paths in the sparse directory {path}. "
                                   "Update the complete directory before committing the tree change.")
                                 .format(path=path))
            items.append((path, directory))
            if path not in trees:
                continue
            schedule = entry.findtext("wc-info/schedule")
            sources = []
            if schedule in {"delete", "replace", "normal"} and copied_dirs.isdisjoint(Path(path).parents):
                sources.append(entry.findtext("url") + "@HEAD")
            if copy_url := entry.findtext("wc-info/copy-from-url"):
                sources.append(copy_url + "@" + entry.findtext("wc-info/copy-from-rev"))
            for source in sources:
                # Sparse, switched and replaced working trees may omit repository descendants.
                old = ET.fromstring(svn(root, "info", "--xml", "--depth", "infinity", "--", source))
                old_entries = old.findall("entry")
                if not old_entries:
                    raise ValueError(_("Could not verify the replaced repository tree: {path}").format(path=path))
                items.append((path, old_entries[0].get("kind") == "dir"))
                prefix = old_entries[0].findtext("url").rstrip("/") + "/"
                for child in old_entries[1:]:
                    child_url = child.findtext("url")
                    if not child_url.startswith(prefix):
                        raise ValueError(_("Could not verify the replaced repository tree: {path}").format(path=path))
                    name = path + "/" + unquote(child_url[len(prefix):])
                    items.append((name, child.get("kind") == "dir"))
        ignored_paths = matcher.matches(items)
        if ignored_paths:
            path = next(path for path, _ in items if path in ignored_paths)
            raise ValueError(_("The tree change includes an ignored path: {path}.").format(path=path))


def commit(root, file, selected, message, *, scope=".", progress=None):
    if not selected or not message.strip():
        raise ValueError(_("Select changes and enter a commit message."))
    with tempfile.TemporaryDirectory() as tmp:
        rules = rules_text(file)
        on_scan_failure = None if progress is None else progress.scan_notice.messages.put
        paths = commit_targets(root, selected, rules, scope, on_scan_failure=on_scan_failure)
        arguments = target_arguments(paths, Path(tmp) / "commit-targets")
        log = Path(tmp) / "message"
        log.write_text(message, encoding="utf-8")
        if progress is not None and not progress.start_commit.set_running_or_notify_cancel():
            return None
        new = [row.path for row in selected if row.state == "unversioned"]
        if new:
            svn(root, "add", "--depth", "empty", *target_arguments(new, Path(tmp) / "add-targets"))
            staged = [replace(row, state="added", default=True) if row.state == "unversioned"
                      else row for row in selected]
            validate_selection(root, rules, staged, scope=scope, on_scan_failure=on_scan_failure)
        missing = {row.path for row in selected if row.state == "missing"}
        if missing:
            removals = [path for path in missing if not any(p.as_posix() in missing for p in Path(path).parents)]
            svn(root, "delete", "--force", "--keep-local", *target_arguments(removals, Path(tmp) / "remove-targets"))
        if rules_text(file) != rules:
            raise ValueError(_("The ignore rules changed while preparing the commit. Refresh and review your selection."))
        output = {} if progress is None else {"on_output": progress.lines.put}
        result = svn(root, "commit", "--depth", "empty", "--file", str(log),
                     "--encoding", "UTF-8", *arguments, **output)
        if not result.strip():
            raise ValueError(_("SVN created no new revision. Refresh and review your changes."))
        return decode(result)


class ScanNotice(ttk.Label):
    def __init__(self, parent):
        link_font = font.nametofont("TkDefaultFont", root=parent).copy()
        link_font.configure(underline=True)
        super().__init__(parent, foreground="#005EA6", cursor="hand2", font=link_font, takefocus=True)
        self.link_font = link_font
        self.messages = SimpleQueue()
        for sequence in ("<Button-1>", "<Return>", "<space>"):
            self.bind(sequence, self.open_folder)

    def clear(self):
        self.pack_forget()

    def poll(self):
        while True:
            try:
                notice = self.messages.get_nowait()
            except Empty:
                return
            self.configure(text=notice)
            self.pack(side="left", padx=8)

    def open_folder(self, _):
        try:
            os.startfile(app_data_directory())
        except OSError as exc:
            messagebox.showerror(_("Could not open log folder"), str(exc), parent=self.winfo_toplevel())
        return "break"


class CommitProgress:
    def __init__(self, parent, root, destination):
        self.root = root
        self.lines = SimpleQueue()
        self.start_commit = Future()
        self.running = True
        self.counts = {}
        self.dialog = tk.Toplevel(parent)
        self.dialog.title(_("Committing…"))
        self.dialog.geometry("1020x500")
        self.dialog.minsize(620, 330)
        self.dialog.protocol("WM_DELETE_WINDOW", self.dismiss)
        body = ttk.Frame(self.dialog, padding=12)
        body.pack(fill="both", expand=True)
        table = ttk.Frame(body)
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(table, columns=("action", "path", "mime"), show="headings")
        for column, heading, width in (("action", _("Action"), 155), ("path", _("Path"), 690),
                                       ("mime", _("Mime type"), 105)):
            self.tree.heading(column, text=heading, anchor="w")
            self.tree.column(column, width=width, stretch=column == "path", anchor="w")
        self.tree.tag_configure("modified", foreground="#0032A0")
        self.tree.tag_configure("added", foreground="#640064")
        self.tree.tag_configure("deleted", foreground="#640000")
        self.tree.tag_configure("replaced", foreground="#640000")
        self.tree.tag_configure("error", foreground="#AA0000")
        self.tree.tag_configure("completed", font=("Segoe UI", 9, "bold"))
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(fill="both", expand=True)
        footer = ttk.Frame(body)
        footer.pack(fill="x", pady=(12, 0))
        self.status = tk.StringVar(master=self.dialog, value=_("Preparing commit…"))
        ttk.Label(footer, textvariable=self.status).pack(side="left")
        self.scan_notice = ScanNotice(footer)
        self.cancel = ttk.Button(footer, text=_("Cancel"), command=self.dismiss)
        self.cancel.pack(side="right")
        self.ok = ttk.Button(footer, text=_("OK"), command=self.dismiss, state="disabled", default="active")
        self.ok.pack(side="right", padx=(0, 8))
        self.dialog.bind("<Escape>", lambda _: self.dismiss())
        self.dialog.bind("<Return>", lambda _: self.dismiss() if not self.running else None)
        self.append(_("Command"), _("Commit to {destination}").format(destination=destination))
        self.dialog.focus_set()
        self.poll()

    def append(self, action, path="", tag=""):
        row = self.tree.insert("", "end", values=(action, path, ""), tags=(tag,) if tag else ())
        self.tree.see(row)

    def poll(self):
        self.scan_notice.poll()
        for line_index in range(150 if self.running else self.lines.qsize()):
            try:
                line = self.lines.get_nowait()
            except Empty:
                break
            change = re.match(r"^(Sending|Adding|Deleting|Replacing)\s+(?:\(bin\)\s+)?(.+)$", line)
            if change:
                action = {"Sending": "modified", "Adding": "added", "Deleting": "deleted",
                          "Replacing": "replaced"}[change[1]]
                self.counts[action] = self.counts.get(action, 0) + 1
                self.append(LABELS[action], str(self.root / change[2]), action)
            elif line.startswith("Transmitting file data"):
                self.append(_("Sending content"))
            elif line.startswith("Committing transaction"):
                self.append(_("Committing transaction…"))
            elif (revision := re.fullmatch(r"Committed revision (\d+)\.", line)):
                self.append(_("Completed"), _("At revision {revision}").format(revision=revision[1]), "completed")
            elif line:
                self.append("", line)
        if self.running:
            if self.start_commit.running():
                self.cancel.state(["disabled"])
                self.status.set(_("Committing…"))
            self.poll_after = self.dialog.after(60, self.poll)

    def finish(self, result, on_close, error=None):
        self.running = False
        self.dialog.after_cancel(self.poll_after)
        self.poll()
        self.on_close = on_close
        if error is not None:
            self.dialog.title(_("Commit Failed!"))
            for line in str(error).splitlines():
                self.append(_("Error"), line, "error")
        elif result is None:
            self.dialog.title(_("Commit Canceled"))
            self.append(_("Canceled"))
        else:
            self.dialog.title(_("Commit Finished!"))
        self.status.set("   ".join(f"{LABELS[action]}: {count}" for action, count in self.counts.items()))
        self.cancel.state(["disabled"])
        self.ok.state(["!disabled"])
        self.ok.focus_set()

    def dismiss(self):
        if self.running:
            if self.start_commit.cancel():
                self.status.set(_("Canceling…"))
                self.cancel.state(["disabled"])
            return
        self.dialog.destroy()
        self.on_close()


def checkbox_image(app, *, checked=False, disabled=False):
    scale = app.winfo_fpixels("1i") / 96
    points = [round(pixel * scale) for pixel in range(14)]
    left_pad = round(4 * scale)
    image = tk.PhotoImage(master=app, width=points[-1] + 2 * left_pad, height=points[-1])

    def fill(color, left, top, right, bottom):
        rgb = "#" + "".join(f"{channel >> 8:02x}" for channel in app.winfo_rgb(color))
        image.put(rgb, to=(left_pad + points[left], points[top], left_pad + points[right], points[bottom]))

    fill("SystemGrayText" if disabled else "#333333", 0, 0, 13, 13)
    fill("SystemWindow", 1, 1, 12, 12)
    if checked:
        # Coverage of the antialiased check mark in the 13 px reference.
        mark = ((9, (29, 183, 71)),
                (8, (29, 183, 148, 9)),
                (7, (29, 183, 148, 9)),
                (1, (71, 183, 29, 0, 0, 29, 183, 148, 9)),
                (1, (9, 148, 183, 29, 29, 183, 148, 9)),
                (2, (9, 148, 183, 183, 148, 9)),
                (3, (9, 148, 148, 9)))
        background = tuple(channel >> 8 for channel in app.winfo_rgb("SystemWindow"))
        foreground = tuple(channel >> 8 for channel in app.winfo_rgb("SystemWindowText"))
        for y, (left, coverages) in enumerate(mark, start=3):
            for x, coverage in enumerate(coverages, start=left):
                if coverage:
                    weight = coverage / 255
                    rgb = "#" + "".join(f"{round(bg + (fg - bg) * weight):02x}"
                                        for bg, fg in zip(background, foreground))
                    fill(rgb, x, y, x + 1, y + 1)
    return image


CHANGE_COLUMNS = (
    ("path", _("Path"), 570, 90, lambda row: row.path),
    ("extension", _("Extension"), 90, 65, lambda row: "" if row.directory else Path(row.path).suffix),
    ("state", _("Status"), 150, 60, lambda row: LABELS[row.state]),
    ("property", _("Property status"), 120, 78, lambda row: PROPERTY_LABELS.get(row.property_status, "")),
    ("lock", _("Lock"), 90, 45, lambda row: row.lock_owner),
)


class Window:
    def __init__(self, app, root, file, *, scope="."):
        self.app, self.root, self.file = app, root, file
        self.scope = scope
        destination = commit_destination(root, scope)
        self.preferences = app_data_directory() / "settings.json"
        preferences = read_preferences(self.preferences)
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.busy = False
        self.rows = {}
        self.checked = set()
        self.visible_count = 0
        app.title(_("{project} - Commit - {app}").format(project=root / scope, app=APP_NAME))
        app.minsize(620, 435)
        self.window_size = [1080, 620]
        size = preferences.get("size")
        if isinstance(size, list) and len(size) == 2 and all(type(value) is int for value in size):
            self.window_size = [max(low, min(high, value))
                                for low, high, value in zip(app.minsize(), app.maxsize(), size)]
        app.geometry("{}x{}".format(*self.window_size))
        app.bind("<Configure>", self.track_window_size)
        app.configure(background="SystemButtonFace")
        for name in ("TkDefaultFont", "TkHeadingFont", "TkTextFont"):
            font.nametofont(name, root=app).configure(family="Segoe UI", size=9)
        bold = ("Segoe UI", 9, "bold")
        style = ttk.Style(app)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        self.checkboxes = (checkbox_image(app), checkbox_image(app, checked=True))
        self.disabled_checkbox = checkbox_image(app, disabled=True)
        row_height = max(font.nametofont("TkDefaultFont", root=app).metrics("linespace"),
                         self.checkboxes[0].height()) + round(app.winfo_fpixels("3p"))
        style.configure("Commit.Treeview", rowheight=row_height, indent=0,
                        background="SystemWindow", fieldbackground="SystemWindow",
                        foreground="SystemWindowText")
        style.map("Commit.Treeview", background=[("selected", "#CCE8FF")],
                  foreground=[("selected", "SystemWindowText")])
        style.layout("Commit.Treeview.Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
            ("Treeitem.image", {"side": "left", "sticky": ""}),
            ("Treeitem.text", {"sticky": "nswe"})]})])
        body = ttk.Frame(app, padding=(12, 10, 12, 8))
        body.pack(fill="both", expand=True)

        location = ttk.Frame(body)
        location.pack(fill="x", pady=(0, 8))
        ttk.Label(location, text=_("Commit to:")).pack(anchor="w", pady=(0, 4))
        self.destination = tk.StringVar(value=destination)
        tk.Entry(location, textvariable=self.destination, state="readonly", font=bold,
                 foreground="SystemWindowText", readonlybackground="SystemButtonFace",
                 relief="flat", highlightthickness=0, borderwidth=0).pack(fill="x")

        self.panes = ttk.Panedwindow(body, orient="vertical")
        self.panes.pack(fill="both", expand=True)
        sash = preferences.get("message_split")
        self.message_split = sash if type(sash) in (float, int) and 0 <= sash <= 1 else None
        self.sash_drag = False
        self.panes.bind("<ButtonPress-1>", self.start_sash_drag)
        self.panes.bind("<ButtonRelease-1>", self.finish_sash_drag)
        if self.message_split is not None:
            self.panes.bind("<Map>", self.restore_sash)
        message = ttk.LabelFrame(self.panes, text=_("Message:"), padding=(12, 6, 12, 8))
        self.panes.add(message, weight=1)
        self.log = tk.Text(message, height=6, wrap="word", undo=True, font=("Consolas", 9),
                           foreground="SystemWindowText", background="SystemWindow",
                           relief="sunken", borderwidth=1, padx=5, pady=4)
        log_scroll = ttk.Scrollbar(message, command=self.log.yview)
        self.log.configure(yscrollcommand=log_scroll.set)
        log_scroll.pack(side="right", fill="y")
        self.log.pack(fill="both", expand=True)

        files = ttk.LabelFrame(self.panes, text=_("Changes made (double-click on file for diff):"),
                               padding=(12, 6, 12, 8))
        self.panes.add(files, weight=3)
        bar = ttk.Frame(files)
        bar.pack(fill="x", pady=(0, 5))
        ttk.Label(bar, text=_("Check:")).pack(side="left", padx=(0, 12))
        self.group_links = {}
        for label, group in ((_("All"), "all"), (_("None"), "none"), (_("Non-versioned"), "unversioned"),
                             (_("Versioned"), "tracked"), (_("Added"), "added"), (_("Deleted"), "deleted"),
                             (_("Modified"), "modified"), (_("Files"), "files"),
                             (_("Directories"), "directories")):
            link = tk.Label(bar, text=label, fg="SystemWindowText", disabledforeground="#808080",
                            bg="SystemButtonFace", anchor="w", padx=0, pady=0)
            link.pack(side="left", padx=(0, 8))
            self.group_links[group] = link
            for sequence in ("<Button-1>", "<Return>", "<space>"):
                link.bind(sequence, lambda _, g=group: self.select_group(g))
        self.group_paths = {group: set() for group in self.group_links}

        self.init_change_list(files, preferences)

        details = ttk.Frame(files)
        details.pack(fill="x", pady=(5, 0))
        self.show_new = tk.BooleanVar(value=preferences.get("show_unversioned") is not False)
        self.visibility = ttk.Checkbutton(details, text=_("Show unversioned files"), variable=self.show_new,
                                          command=self.render_rows)
        self.visibility.pack(side="left")
        self.status = tk.StringVar()
        ttk.Label(details, textvariable=self.status).pack(side="right")
        self.scan_notice = ScanNotice(details)
        footer = ttk.Frame(body)
        footer.pack(fill="x", pady=(9, 0))
        ttk.Button(footer, text=_(".svnignore rules…"), command=self.edit).pack(side="left")
        ttk.Button(footer, text=_("Refresh"), command=self.refresh).pack(side="left", padx=(6, 0))
        ttk.Button(footer, text=_("Cancel"), command=self.close).pack(side="right")
        self.ok = ttk.Button(footer, text=_("Commit"), command=self.submit, default="active")
        self.ok.pack(side="right", padx=(0, 6))
        self.log.bind("<<Modified>>", self.message_changed)
        app.bind("<F5>", lambda _: self.refresh())
        app.bind("<Escape>", lambda event: self.close() if event.widget.winfo_toplevel() == app else None)
        app.protocol("WM_DELETE_WINDOW", self.close)
        self.initial_preferences = self.window_preferences()
        if preferences.get("maximized") is True:
            self.initial_preferences["maximized"] = True
            app.after_idle(lambda: app.state("zoomed"))
        self.update_submit()
        self.update_groups()
        self.log.focus_set()
        self.refresh()

    def init_change_list(self, files, preferences):
        table = ttk.Frame(files)
        table.pack(fill="both", expand=True)
        checkbox_width = 2 + self.checkboxes[0].width()
        columns = tuple(key for key, *_ in CHANGE_COLUMNS)
        order = preferences.get("column_order")
        restored_order = []
        if isinstance(order, list):
            for column in order:
                if column in columns and column not in restored_order:
                    restored_order.append(column)
        restored_order.extend(column for column in columns if column not in restored_order)
        widths = preferences.get("column_widths")
        if not isinstance(widths, dict):
            widths = {}
        self.tree = ttk.Treeview(table, style="Commit.Treeview", show="tree headings", selectmode="extended",
                                 columns=(*columns, "space"), displaycolumns=(*restored_order, "space"), height=8)
        self.tree.column("#0", width=checkbox_width, minwidth=checkbox_width, stretch=False)
        for key, label, width, minimum, _value in CHANGE_COLUMNS:
            if key == "path":
                width -= checkbox_width
            saved_width = widths.get(key)
            if type(saved_width) is int:
                width = max(minimum, min(8192, saved_width))
            self.tree.heading(key, text=label, anchor="w")
            self.tree.column(key, width=width, minwidth=minimum, stretch=False, anchor="w")
        self.tree.heading("space", anchor="w")
        self.tree.column("space", width=0, minwidth=0, stretch=True, anchor="w")
        for state, color in (("modified", "#0032A0"), ("props", "#0032A0"), ("added", "#640064"),
                             ("deleted", "#640000"), ("missing", "#640000"), ("replaced", "#640000"),
                             ("conflicted", "#FF0000"), ("obstructed", "#FF0000")):
            self.tree.tag_configure(state, foreground=color)
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        horizontal.pack(side="bottom", fill="x")
        self.tree.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        self.tree.pack(fill="both", expand=True)
        self.heading_drag = None
        self.column_marker = tk.Frame(self.tree, width=2, background="SystemHighlight")
        self.tree.bind("<Button-1>", self.click)
        self.tree.bind("<B1-Motion>", self.drag_heading)
        self.tree.bind("<ButtonRelease-1>", self.drop_heading)
        self.tree.bind("<space>", self.toggle_focused)
        self.tree.bind("<Control-a>", lambda _: self.tree.selection_set(self.tree.get_children()))
        self.tree.bind("<Double-1>", self.open_row)
        self.tree.bind("<Button-3>", self.context)
        self.row_menu = None

    def message_changed(self, _):
        if self.log.edit_modified():
            self.log.edit_modified(False)
            self.update_submit()

    def update_submit(self):
        ready = self.checked and not self.busy and self.log.get("1.0", "end-1c").strip()
        self.ok.state(["!disabled" if ready else "disabled"])

    def track_window_size(self, event):
        if event.widget == self.app and self.app.state() == "normal":
            minimum_width, minimum_height = self.app.minsize()
            if event.width >= minimum_width and event.height >= minimum_height:
                self.window_size = [event.width, event.height]

    def restore_sash(self, _):
        self.panes.unbind("<Map>")
        self.panes.after_idle(lambda: self.panes.sashpos(0, round(self.message_split * self.panes.winfo_height())))

    def start_sash_drag(self, event):
        self.sash_drag = str(self.panes.identify(event.x, event.y)) == "0"

    def finish_sash_drag(self, _):
        if self.sash_drag:
            self.sash_drag = False
            self.message_split = self.panes.sashpos(0) / self.panes.winfo_height()

    def window_preferences(self):
        columns = list(self.tree["displaycolumns"][:-1])
        return {"size": self.window_size.copy(), "maximized": self.app.state() == "zoomed",
                "column_order": columns, "column_widths": {c: self.tree.column(c, "width") for c in columns},
                "show_unversioned": self.show_new.get(), "message_split": self.message_split}

    def save_preferences(self):
        updates = {key: value for key, value in self.window_preferences().items()
                   if self.initial_preferences[key] != value}
        if updates:
            try:
                preferences = read_preferences(self.preferences)
                preferences.update(updates)
                self.preferences.parent.mkdir(parents=True, exist_ok=True)
                replace_text(self.preferences, json.dumps(preferences, indent=2) + "\n")
            except OSError as exc:
                messagebox.showwarning(_("Could not save settings"), str(exc), parent=self.app)

    def close(self):
        if not self.busy:
            self.save_preferences()
            self.worker.shutdown(wait=False)
            self.app.destroy()

    def run(self, label, job, done, failed=None, *, on_error=None, poll_progress=None):
        if self.busy:
            return
        self.busy = True
        self.visibility.state(["disabled"])
        self.update_groups()
        self.update_submit()
        self.status.set(label)
        future = self.worker.submit(job)

        def poll():
            finished = future.done()
            if poll_progress is not None:
                poll_progress()
            if not finished:
                self.app.after(75, poll)
                return
            self.busy = False
            self.visibility.state(["!disabled"])
            self.update_groups()
            self.update_submit()
            try:
                result = future.result()
            except Exception as exc:
                self.status.set(_("Operation failed"))
                if on_error:
                    on_error(exc)
                else:
                    messagebox.showerror(APP_NAME, str(exc), parent=self.app)
                    if failed:
                        failed()
                return
            done(result)
        self.app.after(75, poll)

    def refresh(self, *, select_deleted=()):
        if self.busy:
            return
        self.scan_notice.clear()

        def load():
            return changes(self.root, rules_text(self.file), scope=self.scope,
                           on_scan_failure=self.scan_notice.messages.put)

        def failed(exc):
            self.rows.clear()
            self.checked.clear()
            self.render_rows()
            self.status.set(_("Reading changes failed"))
            messagebox.showerror(APP_NAME, str(exc), parent=self.app)

        def display(rows):
            previous = self.rows
            self.rows = rows
            checked = set()
            for path, row in rows.items():
                if not row.enabled:
                    continue
                if path in select_deleted and row.state == "deleted":
                    checked.add(path)
                elif path in previous:
                    if path in self.checked and row.same_selection_state(previous[path]):
                        checked.add(path)
                elif row.default:
                    checked.add(path)
            self.checked = checked
            self.render_rows()
            self.set_checked(self.checked)
        self.run(_("Reading changes…"), load, display, on_error=failed, poll_progress=self.scan_notice.poll)

    def render_rows(self):
        selected = self.tree.selection()
        focused = self.tree.focus()
        self.tree.delete(*self.tree.get_children())
        for paths in self.group_paths.values():
            paths.clear()
        for p, row in sorted(self.rows.items()):
            if row.state == "unversioned" and not self.show_new.get():
                self.checked.discard(p)
                continue
            self.tree.insert("", "end", iid=p, image=self.row_checkbox(row), tags=(row.state,),
                             values=tuple(value(row) for *_, value in CHANGE_COLUMNS))
            if not row.enabled:
                continue
            version = "unversioned" if row.state == "unversioned" else "tracked"
            kind = "directories" if row.directory else "files"
            for group in ("all", version, kind):
                self.group_paths[group].add(p)
            if row.state in {"added", "deleted", "missing", "modified", "props", "replaced"}:
                group = ("modified" if row.state in {"props", "replaced"} else
                         "deleted" if row.state == "missing" else row.state)
                self.group_paths[group].add(p)
        self.tree.selection_set(tuple(p for p in selected if self.tree.exists(p)))
        if focused and self.tree.exists(focused):
            self.tree.focus(focused)
        self.visible_count = len(self.tree.get_children())
        self.update_count()

    def row_checkbox(self, row):
        return self.checkboxes[row.path in self.checked] if row.enabled else self.disabled_checkbox

    def update_groups(self):
        for group, link in self.group_links.items():
            available = self.group_paths[group]
            if group == "none":
                available = self.checked or self.group_paths["all"]
            enabled = bool(available) and not self.busy
            state = "normal" if enabled else "disabled"
            if str(link.cget("state")) != state:
                link.configure(state=state, font=("Segoe UI", 9, "bold") if enabled else "TkDefaultFont",
                               cursor="hand2" if enabled else "", takefocus=enabled)

    def update_count(self):
        self.status.set(_("{checked} files selected, {total} files total").format(checked=len(self.checked),
                                                                               total=self.visible_count))
        self.update_groups()
        self.update_submit()

    def select_group(self, group):
        if str(self.group_links[group].cget("state")) == "disabled":
            return
        paths = self.group_paths[group]
        self.set_checked(paths if group in {"all", "none"} else self.checked | paths)

    def set_checked(self, paths):
        previous = self.checked
        self.checked = paths | {parent for path in paths for parent in pending_parents(self.rows, path)}
        removed = {p for p in self.checked if self.rows[p].directory and self.rows[p].state in REMOVALS}
        self.checked.update(p for p, row in self.rows.items() if row.enabled and row.state in REMOVALS
                            and any(parent.as_posix() in removed for parent in Path(p).parents))
        for p in previous ^ self.checked:
            self.tree.item(p, image=self.row_checkbox(self.rows[p]))
        self.update_count()

    def toggle(self, p, *, descendants=False):
        if self.busy or not p or not self.tree.exists(p) or not self.rows[p].enabled:
            return
        selected = self.tree.selection()
        targets = {path for path in selected if self.rows[path].enabled} if p in selected else {p}
        if p in self.checked:
            removed_parents = {parent for path in targets if self.rows[path].state in REMOVALS
                               for parent in pending_parents(self.rows, path)
                               if self.rows[parent].state in REMOVALS}
            paths = self.checked - targets - removed_parents
            dropped_dirs = removed_parents | {
                path for path in targets if self.rows[path].directory
                and (self.rows[path].state not in {"modified", "props"} or descendants)
            }
            if dropped_dirs:
                paths = {path for path in paths
                         if not any(parent.as_posix() in dropped_dirs for parent in Path(path).parents)}
        else:
            paths = self.checked | targets
            if descendants:
                directories = {path for path in targets if self.rows[path].directory}
                paths.update(path for path, child in self.rows.items()
                             if child.enabled and self.tree.exists(path)
                             and any(parent.as_posix() in directories for parent in Path(path).parents))
        self.set_checked(paths)

    def click(self, event):
        region = self.tree.identify_region(event.x, event.y)
        column = self.tree.identify_column(event.x)
        if region == "heading":
            if column and column != "#0":
                key = self.tree.column(column, "id")
                if key != "space":
                    self.heading_drag = (key, event.x)
            return "break"
        if region == "separator" and column == "#0":
            return "break"
        if self.tree.identify_element(event.x, event.y) == "image":
            p = self.tree.identify_row(event.y)
            self.tree.focus(p)
            self.tree.focus_set()
            self.toggle(p, descendants=bool(event.state & 1))
            return "break"

    def toggle_focused(self, _event):
        p = self.tree.focus()
        selected = self.tree.selection()
        if selected and (p not in selected or not self.rows[p].enabled):
            p = next((path for path in selected if self.rows[path].enabled), "")
        self.toggle(p)
        return "break"

    def heading_slot(self, x):
        columns = self.tree["displaycolumns"]
        widths = [self.tree.column(column, "width") for column in ("#0", *columns)]
        left = 1 + widths[0] - round(sum(widths) * self.tree.xview()[0])
        for index, width in enumerate(widths[1:-1]):
            if x < left + width / 2:
                return index, left
            left += width
        return len(columns) - 1, left

    def drag_heading(self, event):
        if self.heading_drag is None:
            return
        _, start = self.heading_drag
        if abs(event.x - start) >= 5:
            _, marker = self.heading_slot(event.x)
            marker = max(1, min(marker, self.tree.winfo_width() - 3))
            self.column_marker.place(x=marker, y=0, relheight=1)
        else:
            self.column_marker.place_forget()
        return "break"

    def drop_heading(self, event):
        if self.heading_drag is None:
            return
        key, start = self.heading_drag
        self.heading_drag = None
        self.column_marker.place_forget()
        if abs(event.x - start) >= 5:
            columns = list(self.tree["displaycolumns"])
            index, _ = self.heading_slot(event.x)
            previous = columns.index(key)
            columns.pop(previous)
            columns.insert(index - (index > previous), key)
            self.tree["displaycolumns"] = columns
        return "break"

    def edit(self, extra=""):
        if self.busy:
            return
        try:
            old = rules_text(self.file)
        except (OSError, UnicodeError) as exc:
            messagebox.showerror(_("Could not read .svnignore"), str(exc), parent=self.app)
            return
        editor = tk.Toplevel(self.app)
        editor.title(_("Project ignore rules (.svnignore)"))
        editor.transient(self.app)
        editor.grab_set()
        ttk.Label(editor, text=_("Rules are saved as .svnignore in the working copy's SVN metadata folder.\n"
                                 "They apply to versioned and unversioned files.\n"
                                 "Patterns use Git syntax. Use /2/ for the root's 2 folder, or 2/ for any 2 folder."),
                  padding=8).pack(anchor="w")
        text = tk.Text(editor, width=68, height=17, undo=True, wrap="none")
        text.pack(fill="both", expand=True, padx=8)
        text.insert("1.0", old + ("\n" if old and not old.endswith("\n") and extra else "") + extra)

        def save():
            try:
                if rules_text(self.file) != old:
                    raise ValueError(_("The rules changed in another window. Reopen the editor and try again."))
                save_rules(self.file, text.get("1.0", "end-1c"))
            except Exception as exc:
                messagebox.showerror(_("Ignore rules"), str(exc), parent=editor)
                return
            editor.destroy()
            if not extra:
                self.refresh()
        ttk.Button(editor, text=_("Save"), command=save).pack(anchor="e", padx=8, pady=8)

    def context(self, event):
        p = self.tree.identify_row(event.y)
        if not p or self.busy:
            return
        self.tree.focus(p)
        self.tree.focus_set()
        selected = self.tree.selection()
        if p not in selected:
            self.tree.selection_set(p)
            selected = (p,)
        if self.row_menu is not None:
            self.row_menu.destroy()
        menu = self.row_menu = tk.Menu(self.app, tearoff=False)
        rows = [self.rows[name] for name in selected]
        revertable = [row.path for row in rows if row.state != "unversioned"]
        if revertable:
            menu.add_command(label=_("Revert…"), command=lambda: self.revert_paths(revertable))
        if len(rows) == 1:
            path = self.root / p
            if path.exists():
                if rows[0].state not in REMOVALS:
                    menu.add_command(label=_("Open"), command=lambda: self.open_path(path))
                    menu.add_command(label=_("Open with…"), command=lambda: self.open_path(path, choose=True))
                menu.add_command(label=_("Explore to"), command=lambda: self.open_path(path, explore=True))
        if "." not in selected and all(row.state not in {"added", "deleted"} for row in rows):
            menu.add_command(label=_("Delete"), command=lambda: self.delete_paths(rows))
        if menu.index("end") is not None:
            menu.add_separator()
        self.add_clipboard_menu(menu, selected, self.tree.identify_column(event.x))

        if "." not in selected:
            rules = []
            for row in rows:
                literal = re.sub(r"([\\*?\[\] ])", r"\\\1", row.path)
                rules.append("/" + literal + ("/" if row.directory else "") + "\n")
            menu.add_separator()
            menu.add_command(label=_("Ignore this path…"), command=lambda: self.edit("".join(rules)))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def add_clipboard_menu(self, menu, selected, position):
        clipboard = tk.Menu(menu, tearoff=False)
        subject = Path(self.scope)
        paths = [self.root / p for p in selected]
        relative = []
        for p, path in zip(selected, paths):
            candidate = Path(p)
            name = candidate.relative_to(subject).as_posix() if candidate.is_relative_to(subject) else p
            relative.append(path.as_posix() if name == "." else name)
        columns = [key for key in self.tree["displaycolumns"] if key != "space"]
        headings = "\t".join(self.tree.heading(key, "text") for key in columns)
        values = ["\t".join(self.tree.set(p, key) for key in columns) for p in selected]
        for label, lines in ((_("full paths"), map(str, paths)), (_("relative paths"), relative),
                             (_("file/foldernames"), (path.name for path in paths)),
                             (_("all information"), [headings, *values])):
            clipboard.add_command(label=label, command=lambda text="\n".join(lines): self.copy_to_clipboard(text))
        column = "path" if position == "#0" else self.tree.column(position, "id") if position else None
        if column in columns:
            label = _("column '{name}'").format(name=self.tree.heading(column, "text"))
            contents = "\n".join(self.tree.set(p, column) for p in selected)
            clipboard.add_command(label=label, command=lambda: self.copy_to_clipboard(contents))
        menu.add_cascade(label=_("Copy to clipboard"), menu=clipboard)

    def copy_to_clipboard(self, text):
        self.app.clipboard_clear()
        self.app.clipboard_append(text)

    def open_path(self, path, *, choose=False, explore=False):
        try:
            if explore:
                explore_to(path)
                return
            if not choose:
                try:
                    os.startfile(path)
                    return
                except OSError:
                    pass
            open_with(self.app.winfo_id(), path)
        except OSError as exc:
            messagebox.showerror(_("Could not open path"), str(exc), parent=self.app)

    def revert_paths(self, paths):
        window = self.app.winfo_id()
        self.run(_("Reverting…"), lambda: run_tortoise_paths("revert", self.root, paths, window),
                 lambda _result: self.refresh())

    def delete_paths(self, rows):
        if self.busy:
            return
        window = self.app.winfo_id()
        directories = {Path(row.path) for row in rows if row.directory}
        targets = [row for row in rows if directories.isdisjoint(Path(row.path).parents)]
        unversioned = [row.path for row in targets if row.state == "unversioned"]
        versioned = {row.path for row in targets if row.state != "unversioned"}

        def statuses(paths):
            if not paths:
                return {}
            arguments = [target(p) for p in paths]
            batches = [arguments]
            if len(subprocess.list2cmdline(arguments).encode("utf-16-le")) > 56000:
                batches = [[argument] for argument in arguments]
            found = {}
            for batch in batches:
                xml = ET.fromstring(svn(self.root, "status", "--xml", "--depth", "empty", "--ignore-externals",
                                       "--", *batch))
                found.update((Path(entry.get("path")).as_posix(), entry.find("wc-status").get("item"))
                             for entry in xml.findall("target/entry"))
            return found

        def verify_unversioned():
            found = statuses(unversioned)
            for p in unversioned:
                if found.get(p) != "unversioned":
                    raise ValueError(_("The status of {path} changed. Review the refreshed list.").format(path=p))

        def prepare():
            verify_unversioned()
            if not versioned:
                return True

            result = run_tortoise_paths("remove", self.root, versioned, window)
            if unversioned:
                if result:
                    # TortoiseSVN may schedule a missing item for deletion even on a failure exit.
                    removed = statuses(versioned)
                    if any(removed.get(p) != "deleted" for p in versioned):
                        return False
                verify_unversioned()
            return True

        def done(proceed):
            if proceed and unversioned:
                try:
                    recycle(window, [self.root / p for p in unversioned])
                except OSError as exc:
                    messagebox.showerror(_("Could not delete path"), str(exc), parent=self.app)
            self.refresh(select_deleted=versioned)

        self.run(_("Deleting…"), prepare, done, self.refresh)

    def open_row(self, event):
        p = self.tree.identify_row(event.y)
        if self.busy or not p:
            return
        if self.tree.identify_element(event.x, event.y) == "image":
            # Tk dispatches the second press to the double-click binding.
            return self.click(event)
        row = self.rows[p]
        if row.directory and row.state == "unversioned":
            return

        try:
            open_tortoise_diff(self.root / p, row.state == "unversioned")
        except OSError as exc:
            messagebox.showerror(_("Could not open TortoiseSVN diff"), str(exc), parent=self.app)

    def submit(self):
        rows = [self.rows[p] for p in sorted(self.checked)]
        msg = self.log.get("1.0", "end-1c").strip()
        if self.busy:
            return
        if not rows or not msg:
            messagebox.showinfo(APP_NAME, _("Select changes and enter a commit message."), parent=self.app)
            return

        self.save_preferences()
        self.app.withdraw()
        progress = CommitProgress(self.app, self.root, self.destination.get())
        self.run(_("Committing…"),
                 lambda: commit(self.root, self.file, rows, msg, scope=self.scope, progress=progress),
                 lambda result: progress.finish(result, self.app.destroy),
                 on_error=lambda exc: progress.finish(None, self.app.destroy, error=exc))
        self.worker.shutdown(wait=False)


def main():
    if len(sys.argv) < 2:
        return
    app = tk.Tk()
    app.withdraw()
    try:
        subject = Path(sys.argv[1]).resolve()
        root, file = project(subject)
        Window(app, root, file, scope=subject.relative_to(root).as_posix())
    except Exception as exc:
        messagebox.showerror(_("Could not open working copy"), str(exc))
        return
    app.deiconify()
    app.mainloop()


if __name__ == "__main__":
    main()
