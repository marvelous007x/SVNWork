import locale
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from xml.etree import ElementTree as ET

from .common import LANGUAGE, RULES_NAME, _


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
