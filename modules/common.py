from datetime import datetime
import gettext
import json
import os
from pathlib import Path
import tempfile
from dataclasses import dataclass


APP_NAME = "SVN Work"
RULES_NAME = ".svnignore"
LANGUAGE = "en"
_ = gettext.translation("SVNWork", localedir=Path(__file__).resolve().parent.parent / "locale",
                        languages=[LANGUAGE], fallback=True).gettext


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


def pending_parents(rows, path):
    state = rows[path].state
    for parent in Path(path).parents:
        if (row := rows.get(parent.as_posix())) and row.directory and (
                row.state in {"added", "unversioned", "replaced"}
                or (row.state in REMOVALS and state in REMOVALS)):
            yield row.path
