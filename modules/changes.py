from functools import cache
from pathlib import Path
import stat
import tempfile
import winreg
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from .common import Change, LABELS, REMOVALS, RULES_NAME, pending_parents, record_scan_failure
from .ignore import directory_ignore_patterns, git_ignore_matcher, svn_global_ignores, svn_glob_matcher
from .svn import status_for_paths, svn, target, target_arguments


def nested_working_copy_check(root):
    @cache
    def in_nested_copy(path):
        parent = path.parent
        if path == parent:
            return False
        return in_nested_copy(parent) or any(
            (root / path / name / "wc.db").is_file() for name in (".svn", "_svn"))

    return in_nested_copy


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
