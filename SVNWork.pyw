"""SVN Work. Requires Python 3.10+, Tk, SVN and Git for ignore rules."""
import sys
from pathlib import Path
import tkinter as tk
from tkinter import messagebox

from modules.common import _
from modules.svn import project
from modules.ui import Window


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
