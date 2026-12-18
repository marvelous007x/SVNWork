from pathlib import Path
import tempfile
from dataclasses import replace
from urllib.parse import unquote
from xml.etree import ElementTree as ET

from .changes import changes
from .common import REMOVALS, _, pending_parents, rules_text
from .ignore import git_ignore_matcher
from .svn import decode, svn, target, target_arguments


def validate_selection(root, rules, selected, *, scope=".", on_scan_failure=None):
    current = changes(root, rules, scope=scope, on_scan_failure=on_scan_failure)
    for row in selected:
        if not row.enabled or not row.same_selection_state(current.get(row.path)):
            raise ValueError(_("The status or ignore rules for {path} changed. Refresh and try again.")
                             .format(path=row.path))
    return current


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
