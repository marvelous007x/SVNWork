"""Single-window SVN commit client. Requires Python 3.10+, Tk, pathspec and svn."""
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
from tkinter import filedialog, messagebox, ttk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from xml.etree import ElementTree as ET


APP_NAME = "SVN Work"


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
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError(decode(result.stderr).strip() or "SVN 命令失败")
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
        raise FileNotFoundError("未找到 TortoiseProc.exe，请检查 TortoiseSVN 安装。")
    command = f'"{proc}" /command:diff /path:"{path}"'
    if unversioned:
        # An external viewer can outlive TortoiseProc. Keep a reusable empty baseline.
        empty = Path(tempfile.gettempdir()) / "SvnCommit" / "empty-base"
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
    return root, root / ".svnignore"


def rules_text(file):
    try:
        return file.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""


def compile_rules(text):
    from pathspec import GitIgnoreSpec
    return GitIgnoreSpec.from_lines(text.splitlines())


def save_rules(file, text):
    compile_rules(text)
    file.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as out:
        temp = Path(out.name)
    try:
        temp.write_text(text, encoding="utf-8")
        temp.replace(file)
    finally:
        temp.unlink(missing_ok=True)


@dataclass(frozen=True)
class Change:
    path: str
    state: str
    directory: bool
    default: bool
    enabled: bool


LABELS = {"modified": "修改", "added": "添加", "deleted": "删除", "replaced": "替换",
          "unversioned": "未跟踪", "conflicted": "冲突", "missing": "缺失",
          "obstructed": "受阻", "incomplete": "不完整", "props": "属性修改",
          "structural": "目录结构变更"}


def changes(root, rules):
    xml = ET.fromstring(svn(root, "status", "--xml", "--ignore-externals", "."))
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
        if Path(raw) == Path(".svnignore"):
            continue
        path = Path(raw).as_posix()
        wc = entry.find("wc-status")
        state = wc.get("item")
        if wc.get("tree-conflicted") == "true" or wc.get("props") == "conflicted":
            state = "conflicted"
        elif state == "normal" and wc.get("props") == "modified":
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
                            and raw not in unchecked, enabled)
    return rows


def target_arguments(paths, targets_file):
    arguments = ["--", *(target(p) for p in sorted(paths))]
    if len(subprocess.list2cmdline(arguments).encode("utf-16-le")) <= 56000:
        return arguments
    text = "\n".join(arguments[1:]) + "\n"
    encoding = "mbcs" if os.name == "nt" else locale.getpreferredencoding(False)
    encoded = text.encode(encoding)
    if encoded.decode(encoding) != text:
        raise ValueError("文件清单包含当前系统代码页无法表示的路径，请减少本次勾选的文件数。")
    targets_file.write_bytes(encoded)
    return ["--targets", str(targets_file)]


def validate_selection(root, rules, selected):
    current = changes(root, compile_rules(rules))
    for row in selected:
        if row != current.get(row.path) or not row.enabled:
            raise ValueError(f"{row.path} 的状态或规则已变化，请刷新后重试。")
    return current


def commit(root, file, selected, message):
    paths = {r.path for r in selected}
    if not paths or not message.strip():
        raise ValueError("请勾选变更并填写提交说明。")
    if any(r.directory and r.state == "unversioned" for r in selected):
        raise ValueError("请先双击未跟踪目录，将目录本身加入工作副本，然后勾选所需文件。")
    with tempfile.TemporaryDirectory() as tmp:
        arguments = target_arguments(paths, Path(tmp) / "commit-targets")
        log = Path(tmp) / "message"
        log.write_text(message, encoding="utf-8")
        rules = rules_text(file)
        current = validate_selection(root, rules, selected)
        for row in selected:
            for parent in Path(row.path).parents:
                p = parent.as_posix()
                if p in current and current[p].state == "added" and p not in paths:
                    raise ValueError(f"请同时勾选新增父目录 {p}。")
        new = [row.path for row in selected if row.state == "unversioned"]
        if new:
            svn(root, "add", "--depth", "empty", *target_arguments(new, Path(tmp) / "add-targets"))
            staged = [replace(row, state="added", default=True) if row.state == "unversioned"
                      else row for row in selected]
            validate_selection(root, rules, staged)
        if rules_text(file) != rules:
            raise ValueError("准备提交期间忽略规则已变化，请刷新后重新确认。")
        result = svn(root, "commit", "--depth", "empty", "--file", str(log),
                     "--encoding", "UTF-8", *arguments)
        if not result.strip():
            raise ValueError("SVN 未生成新修订，请刷新并重新检查变更。")
        return decode(result)


class Window:
    def __init__(self, app, root, file):
        self.app, self.root, self.file = app, root, file
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.busy = False
        self.rows = {}
        self.checked = set()
        self.visible_count = 0
        self.repository_url = None
        app.title(f"{root.name or root} - 提交 - {APP_NAME}")
        app.geometry("810x600")
        app.minsize(570, 435)
        style = ttk.Style(app)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        body = ttk.Frame(app, padding=(10, 10, 10, 8))
        body.pack(fill="both", expand=True)

        location = ttk.Frame(body)
        location.pack(fill="x", pady=(0, 6))
        ttk.Label(location, text="提交到").pack(side="left", padx=(0, 8))
        self.destination = tk.StringVar(value=str(root))
        ttk.Entry(location, textvariable=self.destination, state="readonly").pack(fill="x", expand=True)

        panes = ttk.Panedwindow(body, orient="vertical")
        panes.pack(fill="both", expand=True)
        message = ttk.LabelFrame(panes, text="提交说明", padding=6)
        panes.add(message, weight=1)
        self.log = tk.Text(message, height=7, wrap="word", undo=True, font="TkTextFont",
                           relief="sunken", borderwidth=1, padx=5, pady=4)
        log_scroll = ttk.Scrollbar(message, command=self.log.yview)
        self.log.configure(yscrollcommand=log_scroll.set)
        log_scroll.pack(side="right", fill="y")
        self.log.pack(fill="both", expand=True)

        files = ttk.LabelFrame(panes, text="变更列表（双击查看差异）", padding=6)
        panes.add(files, weight=3)
        bar = ttk.Frame(files)
        bar.pack(fill="x", pady=(0, 5))
        ttk.Label(bar, text="选择").pack(side="left", padx=(0, 5))
        for label, group in (("全部", "all"), ("无", "none"), ("已版本控制", "tracked"),
                             ("未版本控制", "unversioned")):
            link = tk.Label(bar, text=label, fg="#005a9e", cursor="hand2",
                            font="TkDefaultFont", takefocus=True, padx=5)
            link.pack(side="left")
            for sequence in ("<Button-1>", "<Return>", "<space>"):
                link.bind(sequence, lambda _, g=group: self.select_group(g))
        ttk.Button(bar, text="刷新", command=self.refresh).pack(side="right")

        table = ttk.Frame(files)
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(table, show="headings", columns=("check", "path", "state", "ext"),
                                 selectmode="browse", height=8)
        for key, label, width in (("check", "", 38), ("path", "路径", 410),
                                  ("state", "状态", 105), ("ext", "扩展名", 85)):
            self.tree.heading(key, text=label, anchor="w")
            self.tree.column(key, width=width, minwidth=32, stretch=key == "path",
                             anchor="center" if key == "check" else "w")
        for state, color in (("modified", "#193ca0"), ("props", "#193ca0"),
                             ("added", "#741479"), ("deleted", "#971919"),
                             ("conflicted", "#a32d00"), ("unversioned", "#555555")):
            self.tree.tag_configure(state, foreground=color)
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<Button-1>", self.click)
        self.tree.bind("<space>", lambda _: self.toggle(self.tree.focus()))
        self.tree.bind("<Double-1>", self.open_row)
        self.tree.bind("<Button-3>", self.context)

        details = ttk.Frame(files)
        details.pack(fill="x", pady=(5, 0))
        self.show_new = tk.BooleanVar(value=True)
        self.visibility = ttk.Checkbutton(details, text="显示未版本控制的文件", variable=self.show_new,
                                          command=self.render_rows)
        self.visibility.pack(side="left")
        self.status = tk.StringVar()
        ttk.Label(details, textvariable=self.status).pack(side="right")
        footer = ttk.Frame(body)
        footer.pack(fill="x", pady=(9, 0))
        ttk.Button(footer, text=".svnignore 规则…", command=self.edit).pack(side="left")
        ttk.Button(footer, text="取消", command=self.close).pack(side="right")
        self.ok = ttk.Button(footer, text="提交", command=self.submit, default="active")
        self.ok.pack(side="right", padx=(0, 6))
        self.log.bind("<<Modified>>", self.message_changed)
        self.log.bind("<Control-Return>", self.submit_shortcut)
        app.bind("<F5>", lambda _: self.refresh())
        app.bind("<Escape>", lambda event: self.close() if event.widget.winfo_toplevel() == app else None)
        app.protocol("WM_DELETE_WINDOW", self.close)
        self.update_submit()
        self.log.focus_set()
        self.refresh()

    def message_changed(self, _):
        if self.log.edit_modified():
            self.log.edit_modified(False)
            self.update_submit()

    def update_submit(self):
        ready = self.checked and not self.busy and self.log.get("1.0", "end-1c").strip()
        self.ok.state(["!disabled" if ready else "disabled"])

    def submit_shortcut(self, _):
        if self.ok.instate(["!disabled"]):
            self.submit()
        return "break"

    def close(self):
        if not self.busy:
            self.worker.shutdown(wait=False)
            self.app.destroy()

    def run(self, label, job, done, failed=None):
        if self.busy:
            return
        self.busy = True
        self.visibility.state(["disabled"])
        self.update_submit()
        self.status.set(label)
        future = self.worker.submit(job)

        def poll():
            if not future.done():
                self.app.after(75, poll)
                return
            self.busy = False
            self.visibility.state(["!disabled"])
            self.update_submit()
            try:
                result = future.result()
            except Exception as exc:
                self.status.set("操作失败")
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
                entry = ET.fromstring(svn(self.root, "info", "--xml", ".")).find("entry")
                url = entry.findtext("url")
            return url, changes(self.root, compile_rules(rules_text(self.file)))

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
        self.run("正在读取变更…", load, display)

    @staticmethod
    def selectable(row):
        return row.enabled and not (row.directory and row.state == "unversioned")

    def render_rows(self):
        self.tree.delete(*self.tree.get_children())
        for p, row in sorted(self.rows.items()):
            if row.state == "unversioned" and not self.show_new.get():
                self.checked.discard(p)
                continue
            ext = "" if row.directory else Path(p).suffix
            self.tree.insert("", "end", iid=p, tags=(row.state,), values=("", p, LABELS[row.state], ext))
        self.visible_count = len(self.tree.get_children())
        self.draw()

    def draw(self):
        visible = self.tree.get_children()
        for p in visible:
            check = ("☑" if p in self.checked else "☐") if self.selectable(self.rows[p]) else "—"
            self.tree.set(p, "check", check)
        self.update_count()

    def update_count(self):
        self.status.set(f"已选 {len(self.checked)} 项，共 {self.visible_count} 项")
        self.update_submit()

    def select_group(self, group):
        if self.busy:
            return
        self.checked.clear()
        for p in self.tree.get_children():
            row = self.rows[p]
            tracked = row.state != "unversioned"
            if self.selectable(row) and (group == "all" or group == ("tracked" if tracked else "unversioned")):
                self.checked.add(p)
        self.draw()

    def toggle(self, p):
        if not self.busy and p and self.tree.exists(p) and self.selectable(self.rows[p]):
            self.checked.symmetric_difference_update({p})
            self.tree.set(p, "check", "☑" if p in self.checked else "☐")
            self.update_count()

    def click(self, event):
        if self.tree.identify_column(event.x) == "#1":
            self.toggle(self.tree.identify_row(event.y))

    def edit(self, extra=""):
        if self.busy:
            return
        try:
            old = rules_text(self.file)
        except (OSError, UnicodeError) as exc:
            messagebox.showerror("读取 .svnignore 失败", str(exc), parent=self.app)
            return
        editor = tk.Toplevel(self.app)
        editor.title("项目忽略规则 · .svnignore")
        editor.transient(self.app)
        editor.grab_set()
        ttk.Label(editor, text="规则保存到根目录的 .svnignore，对已跟踪和未跟踪文件均生效。\n每行一条，例如 /A/a.json、*.log、!keep.log。",
                  padding=8).pack(anchor="w")
        text = tk.Text(editor, width=68, height=17, undo=True, wrap="none")
        text.pack(fill="both", expand=True, padx=8)
        text.insert("1.0", old + ("\n" if old and not old.endswith("\n") and extra else "") + extra)

        def save():
            try:
                if rules_text(self.file) != old:
                    raise ValueError("规则已被其他窗口修改，请重新打开。")
                save_rules(self.file, text.get("1.0", "end-1c"))
            except Exception as exc:
                messagebox.showerror("忽略规则", str(exc), parent=editor)
                return
            editor.destroy()
            self.refresh()
        ttk.Button(editor, text="保存", command=save).pack(anchor="e", padx=8, pady=8)

    def context(self, event):
        p = self.tree.identify_row(event.y)
        if p and p != "." and not self.busy:
            literal = re.sub(r"([\\*?\[\] ])", r"\\\1", p)
            menu = tk.Menu(self.app, tearoff=False)
            rule = "/" + literal + ("/" if self.rows[p].directory else "") + "\n"
            menu.add_command(label="忽略此项目路径…", command=lambda: self.edit(rule))
            menu.tk_popup(event.x_root, event.y_root)

    def open_row(self, event):
        p = self.tree.identify_row(event.y)
        if self.busy or not p or self.tree.identify_column(event.x) == "#1":
            return
        row = self.rows[p]
        if row.directory and row.state == "unversioned":
            if messagebox.askyesno("准备新目录", f"将 {p} 目录本身加入工作副本，以便选择子文件？"):
                self.run("正在添加目录…", lambda: svn(self.root, "add", "--depth", "empty", "--", target(p)),
                         lambda _: self.refresh())
            return

        try:
            open_tortoise_diff(self.root / p, row.state == "unversioned")
        except OSError as exc:
            messagebox.showerror("打开 TortoiseSVN 差异失败", str(exc), parent=self.app)

    def submit(self):
        rows = [self.rows[p] for p in sorted(self.checked)]
        msg = self.log.get("1.0", "end-1c").strip()
        if self.busy:
            return
        if not rows or not msg:
            messagebox.showinfo(APP_NAME, "请勾选变更并填写提交说明。")
            return

        def done(result):
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            messagebox.showinfo("提交完成", result.strip(), parent=self.app)
            self.refresh()

        def retry():
            self.log.configure(state="normal")
            self.refresh()

        self.log.configure(state="disabled")
        self.run("正在提交…", lambda: commit(self.root, self.file, rows, msg), done, retry)


def main():
    app = tk.Tk()
    app.withdraw()
    folder = sys.argv[1] if len(sys.argv) > 1 else filedialog.askdirectory(title="选择 SVN 工作副本")
    if not folder:
        return
    try:
        compile_rules("")
        root, file = project(folder)
        Window(app, root, file)
    except ModuleNotFoundError:
        messagebox.showerror("缺少 pathspec", "请先运行 python -m pip install pathspec")
        return
    except Exception as exc:
        messagebox.showerror("打开工作副本失败", str(exc))
        return
    app.deiconify()
    app.mainloop()


if __name__ == "__main__":
    main()
