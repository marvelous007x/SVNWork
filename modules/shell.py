from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from pathlib import Path
import shutil
import subprocess
import tempfile
import winreg

from .common import _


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
