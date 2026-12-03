"""SVN Work. Requires Python 3.10+, Tk, pathspec and svn."""
import gettext
import json
import locale
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tkinter as tk
import winreg
from tkinter import font, messagebox, ttk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from xml.etree import ElementTree as ET


APP_NAME = "SVN Work"
LANGUAGE = "en"
_ = gettext.translation("svnwork", localedir=Path(__file__).resolve().parent / "locale",
                        languages=[LANGUAGE], fallback=True).gettext


def decode(data):
    for codec in ("utf-8-sig", "mbcs" if os.name == "nt" else locale.getpreferredencoding(False)):
        try:
            return data.decode(codec)
        except UnicodeDecodeError:
            pass
    return data.decode(errors="replace")


def svn(root, *args):
    binary = shutil.which("svn") or str(Path(os.getenv("ProgramFiles", "C:/Program Files"))
                                        / "TortoiseSVN/bin/svn.exe")
    result = subprocess.run([binary, "--non-interactive", *args], cwd=root,
                            capture_output=True, stdin=subprocess.DEVNULL,
                            env=dict(os.environ, LANGUAGE=LANGUAGE),
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError(decode(result.stderr).strip() or _("The SVN command failed."))
    return result.stdout


def target(path):
    return "./" + path + ("@" if "@" in path else "")


def open_tortoise_diff(path, unversioned):
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"Software\TortoiseSVN") as key:
            proc = winreg.QueryValueEx(key, "ProcPath")[0]
    except OSError:
        proc = None
    if not proc or not Path(proc).is_file():
        proc = shutil.which("TortoiseProc.exe")
    if not proc:
        raise FileNotFoundError(_("TortoiseProc.exe was not found. Check your TortoiseSVN installation."))
    command = f'"{proc}" /command:diff /path:"{path}"'
    if unversioned:
        # An external viewer can outlive TortoiseProc. Keep a reusable empty baseline.
        empty = Path(tempfile.gettempdir()) / "SvnWork" / "empty-base"
        empty.parent.mkdir(exist_ok=True)
        empty.touch(exist_ok=True)
        command += f' /path2:"{empty}"'
    subprocess.Popen(command, executable=proc, cwd=Path(proc).parent)


def project(directory):
    directory = Path(directory).resolve()
    for parent in (directory, *directory.parents):
        if (parent / ".svn" / "wc.db").is_file():
            directory = parent
            break
    entry = ET.fromstring(svn(directory, "info", "--xml", ".")).find("entry")
    root = Path(entry.findtext("wc-info/wcroot-abspath"))
    return root, root / ".svn" / ".svnignore"


def rules_text(file):
    try:
        return file.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        if file.parent.name == ".svn":
            legacy = file.parent.parent / file.name
            try:
                return legacy.read_text(encoding="utf-8-sig")
            except FileNotFoundError:
                pass
    return ""


def compile_rules(text):
    from pathspec import GitIgnoreSpec
    return GitIgnoreSpec.from_lines(text.splitlines())


def save_rules(file, text):
    compile_rules(text)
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
    property_status: str = field(default="", compare=False)
    lock_owner: str = field(default="", compare=False)


LABELS = {"modified": _("Modified"), "added": _("Added"), "deleted": _("Deleted"),
          "replaced": _("Replaced"), "unversioned": _("Unversioned"), "conflicted": _("Conflicted"),
          "missing": _("Missing"), "obstructed": _("Obstructed"), "incomplete": _("Incomplete"),
          "props": _("Properties modified"), "structural": _("Directory tree change")}
PROPERTY_LABELS = {"normal": _("Normal"), "modified": LABELS["modified"],
                   "conflicted": LABELS["conflicted"]}


def changes(root, rules, *, scope="."):
    subject = Path(scope)
    xml = ET.fromstring(svn(root, "status", "--xml", "--ignore-externals", "--", target(scope)))
    entries = xml.findall("target/entry") + xml.findall("changelist/entry")
    unchecked = {e.get("path") for cl in xml.findall("changelist")
                 if cl.get("name") == "ignore-on-commit" for e in cl.findall("entry")}
    rows = {}
    blocked_dirs = set()
    ignored_dirs = {".": False}

    def ignored_parent(folder):
        if folder not in ignored_dirs:
            ignored_dirs[folder] = (ignored_parent(Path(folder).parent.as_posix())
                                    or rules.match_file(folder + "/"))
        return ignored_dirs[folder]

    for entry in sorted(entries, key=lambda e: len(Path(e.get("path")).parts)):
        raw = entry.get("path")
        entry_path = Path(raw)
        if not entry_path.is_relative_to(subject) or entry_path == Path(".svnignore"):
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
        if any(p.as_posix() in blocked_dirs for p in Path(path).parents):
            continue
        directory = (root / path).is_dir()
        if state == "deleted" and not directory:
            info = ET.fromstring(svn(root, "info", "--xml", "--", target(path)))
            directory = info.find("entry").get("kind") == "dir"
        if directory and (state in {"deleted", "replaced", "conflicted"}
                          or wc.get("copied") == "true"):
            blocked_dirs.add(path)
            state = "structural"
        if ignored_parent(Path(path).parent.as_posix()) or rules.match_file(
                path + ("/" if directory else "")):
            continue
        enabled = state in {"modified", "added", "deleted", "unversioned", "props"}
        rows[path] = Change(path, state, directory, enabled and state != "unversioned"
                            and raw not in unchecked, enabled, property_status,
                            wc.findtext("lock/owner", default=""))
    return rows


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


def validate_selection(root, rules, selected, *, scope="."):
    current = changes(root, compile_rules(rules), scope=scope)
    for row in selected:
        if row != current.get(row.path) or not row.enabled:
            raise ValueError(_("The status or ignore rules for {path} changed. Refresh and try again.")
                             .format(path=row.path))
    return current


def commit(root, file, selected, message, *, scope="."):
    paths = {r.path for r in selected}
    if not paths or not message.strip():
        raise ValueError(_("Select changes and enter a commit message."))
    if any(r.directory and r.state == "unversioned" for r in selected):
        raise ValueError(_("Double-click an unversioned directory to add it, then select the files to commit."))
    with tempfile.TemporaryDirectory() as tmp:
        arguments = target_arguments(paths, Path(tmp) / "commit-targets")
        log = Path(tmp) / "message"
        log.write_text(message, encoding="utf-8")
        rules = rules_text(file)
        current = validate_selection(root, rules, selected, scope=scope)
        ancestors = [target(p.as_posix()) for p in Path(scope).parents if p != Path(".")]
        if ancestors:
            statuses = ET.fromstring(svn(root, "status", "--xml", "--ignore-externals",
                                         "--depth", "empty", "--", *ancestors))
            for entry in statuses.findall("target/entry"):
                wc = entry.find("wc-status")
                if (wc.get("item") in {"added", "deleted", "replaced", "conflicted"}
                        or wc.get("copied") == "true" or wc.get("tree-conflicted") == "true"):
                    raise ValueError(_("An ancestor directory has pending tree changes: {path}. "
                                       "Open the commit window from that directory.")
                                     .format(path=Path(entry.get("path")).as_posix()))
        for row in selected:
            for parent in Path(row.path).parents:
                p = parent.as_posix()
                if p in current and current[p].state == "added" and p not in paths:
                    raise ValueError(_("Also select the added parent directory {path}.").format(path=p))
        new = [row.path for row in selected if row.state == "unversioned"]
        if new:
            svn(root, "add", "--depth", "empty", *target_arguments(new, Path(tmp) / "add-targets"))
            staged = [replace(row, state="added", default=True) if row.state == "unversioned"
                      else row for row in selected]
            validate_selection(root, rules, staged, scope=scope)
        if rules_text(file) != rules:
            raise ValueError(_("The ignore rules changed while preparing the commit. Refresh and review your selection."))
        result = svn(root, "commit", "--depth", "empty", "--file", str(log),
                     "--encoding", "UTF-8", *arguments)
        if not result.strip():
            raise ValueError(_("SVN created no new revision. Refresh and review your changes."))
        return decode(result)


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


class Window:
    def __init__(self, app, root, file, *, scope="."):
        self.app, self.root, self.file = app, root, file
        self.scope = scope
        local_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        self.preferences = local_data / "SVN Work" / "settings.json"
        preferences = read_preferences(self.preferences)
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.busy = False
        self.rows = {}
        self.checked = set()
        self.visible_count = 0
        self.repository_url = None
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
        self.destination = tk.StringVar(value=str(root))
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

        table = ttk.Frame(files)
        table.pack(fill="both", expand=True)
        columns = ("path", "extension", "state", "property", "lock")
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
        self.tree = ttk.Treeview(table, style="Commit.Treeview", show="tree headings", selectmode="browse",
                                 columns=(*columns, "space"), displaycolumns=(*restored_order, "space"), height=8)
        checkbox_width = 2 + self.checkboxes[0].width()
        self.tree.column("#0", width=checkbox_width, minwidth=checkbox_width, stretch=False)
        for key, label, width, minimum in (("path", _("Path"), 570 - checkbox_width, 90),
                                           ("extension", _("Extension"), 90, 65),
                                           ("state", _("Status"), 150, 60),
                                           ("property", _("Property status"), 120, 78),
                                           ("lock", _("Lock"), 90, 45), ("space", "", 0, 0)):
            saved_width = widths.get(key)
            if key in columns and type(saved_width) is int:
                width = max(minimum, min(8192, saved_width))
            self.tree.heading(key, text=label, anchor="w")
            self.tree.column(key, width=width, minwidth=minimum, stretch=key == "space", anchor="w")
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
        self.tree.bind("<space>", lambda _: self.toggle(self.tree.focus()))
        self.tree.bind("<Double-1>", self.open_row)
        self.tree.bind("<Button-3>", self.context)

        details = ttk.Frame(files)
        details.pack(fill="x", pady=(5, 0))
        self.show_new = tk.BooleanVar(value=preferences.get("show_unversioned") is not False)
        self.visibility = ttk.Checkbutton(details, text=_("Show unversioned files"), variable=self.show_new,
                                          command=self.render_rows)
        self.visibility.pack(side="left")
        self.status = tk.StringVar()
        ttk.Label(details, textvariable=self.status).pack(side="right")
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

    def close(self):
        if not self.busy:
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
            self.worker.shutdown(wait=False)
            self.app.destroy()

    def run(self, label, job, done, failed=None):
        if self.busy:
            return
        self.busy = True
        self.visibility.state(["disabled"])
        self.update_groups()
        self.update_submit()
        self.status.set(label)
        future = self.worker.submit(job)

        def poll():
            if not future.done():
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
                messagebox.showerror(APP_NAME, str(exc), parent=self.app)
                if failed:
                    failed()
                return
            done(result)
        self.app.after(75, poll)

    def refresh(self):
        def load():
            url = self.repository_url
            if url is None:
                subject = self.root / self.scope
                destination = self.scope if subject.is_dir() else Path(self.scope).parent.as_posix()
                try:
                    info = svn(self.root, "info", "--xml", "--", target(destination))
                except RuntimeError:
                    info = svn(self.root, "info", "--xml", ".")
                entry = ET.fromstring(info).find("entry")
                url = entry.findtext("url")
            return url, changes(self.root, compile_rules(rules_text(self.file)), scope=self.scope)

        def display(result):
            self.repository_url, rows = result
            self.destination.set(self.repository_url or str(self.root))
            previous = self.rows
            self.rows = rows
            checked = set()
            for path, row in rows.items():
                if not self.selectable(row):
                    continue
                if path in previous:
                    if path in self.checked and previous[path] == row:
                        checked.add(path)
                elif row.default:
                    checked.add(path)
            self.checked = checked
            self.render_rows()
        self.run(_("Reading changes…"), load, display)

    @staticmethod
    def selectable(row):
        return row.enabled and not (row.directory and row.state == "unversioned")

    def render_rows(self):
        self.tree.delete(*self.tree.get_children())
        for paths in self.group_paths.values():
            paths.clear()
        for p, row in sorted(self.rows.items()):
            if row.state == "unversioned" and not self.show_new.get():
                self.checked.discard(p)
                continue
            extension = "" if row.directory else Path(p).suffix
            self.tree.insert("", "end", iid=p, image=self.row_checkbox(row), tags=(row.state,),
                             values=(p, extension, LABELS[row.state], PROPERTY_LABELS.get(row.property_status, ""),
                                     row.lock_owner))
            if not self.selectable(row) or (row.state != "unversioned" and not row.default):
                continue
            version = "unversioned" if row.state == "unversioned" else "tracked"
            kind = "directories" if row.directory else "files"
            for group in ("all", version, kind):
                self.group_paths[group].add(p)
            if row.state in {"added", "deleted", "modified", "props"}:
                group = "modified" if row.state == "props" else row.state
                self.group_paths[group].add(p)
        self.visible_count = len(self.tree.get_children())
        self.update_count()

    def row_checkbox(self, row):
        return self.checkboxes[row.path in self.checked] if self.selectable(row) else self.disabled_checkbox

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
        previous = self.checked
        self.checked = paths.copy() if group in {"all", "none"} else previous | paths
        for p in previous ^ self.checked:
            self.tree.item(p, image=self.row_checkbox(self.rows[p]))
        self.update_count()

    def toggle(self, p):
        if not self.busy and p and self.tree.exists(p) and self.selectable(self.rows[p]):
            self.checked.symmetric_difference_update({p})
            self.tree.item(p, image=self.row_checkbox(self.rows[p]))
            self.update_count()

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
            self.toggle(self.tree.identify_row(event.y))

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
        ttk.Label(editor, text=_("Rules are saved in .svn/.svnignore in the working copy.\n"
                                 "They apply to versioned and unversioned files.\n"
                                 "Use one pattern per line, such as /A/a.json, *.log, or !keep.log."),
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
            self.refresh()
        ttk.Button(editor, text=_("Save"), command=save).pack(anchor="e", padx=8, pady=8)

    def context(self, event):
        p = self.tree.identify_row(event.y)
        if p and p != "." and not self.busy:
            literal = re.sub(r"([\\*?\[\] ])", r"\\\1", p)
            menu = tk.Menu(self.app, tearoff=False)
            rule = "/" + literal + ("/" if self.rows[p].directory else "") + "\n"
            menu.add_command(label=_("Ignore this path…"), command=lambda: self.edit(rule))
            menu.tk_popup(event.x_root, event.y_root)

    def open_row(self, event):
        p = self.tree.identify_row(event.y)
        if self.busy or not p or self.tree.identify_element(event.x, event.y) == "image":
            return
        row = self.rows[p]
        if row.directory and row.state == "unversioned":
            if messagebox.askyesno(_("Add directory"),
                                   _("Add {path} to the working copy so you can select files inside it?")
                                   .format(path=p), parent=self.app):
                self.run(_("Adding directory…"), lambda: svn(self.root, "add", "--depth", "empty", "--", target(p)),
                         lambda _: self.refresh())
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

        def done(result):
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            messagebox.showinfo(_("Commit complete"), result.strip(), parent=self.app)
            self.refresh()

        def retry():
            self.log.configure(state="normal")
            self.refresh()

        self.log.configure(state="disabled")
        self.run(_("Committing…"), lambda: commit(self.root, self.file, rows, msg, scope=self.scope), done, retry)


def main():
    if len(sys.argv) < 2:
        return
    app = tk.Tk()
    app.withdraw()
    try:
        compile_rules("")
        subject = Path(sys.argv[1]).resolve()
        root, file = project(subject)
        Window(app, root, file, scope=subject.relative_to(root).as_posix())
    except ModuleNotFoundError:
        messagebox.showerror(_("Missing pathspec"), _("Run python -m pip install pathspec first."))
        return
    except Exception as exc:
        messagebox.showerror(_("Could not open working copy"), str(exc))
        return
    app.deiconify()
    app.mainloop()


if __name__ == "__main__":
    main()
