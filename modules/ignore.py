from configparser import ConfigParser
from contextlib import contextmanager
import ctypes
from functools import cache
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import winreg
from concurrent.futures import ThreadPoolExecutor
from xml.etree import ElementTree as ET

from .common import _
from .shell import tortoise_proc
from .svn import decode, svn, target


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
