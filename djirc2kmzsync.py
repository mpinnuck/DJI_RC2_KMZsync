#---------------------------------------------------------------
#
# DJI RC2 KMZ Sync build commands
# .venv\Scripts\Activate.ps1
# .venv\Scripts\python.exe -m pip install pyinstaller pillow
# Windows build
# .venv\Scripts\python.exe -m PyInstaller --noconfirm --clean DJI_RC2_KMZsync_w.spec
# MAC Build
# .venvm/bin/python -m PyInstaller --noconfirm --clean --distpath distm DJI_RC2_KMZsync_m.spec
# sudo ditto "./distm/DJI_RC2_KMZsync.app" "/Applications/DJI_RC2_KMZsync.app"
#

import os
import tempfile
import tkinter as tk
from tkinter import messagebox

from backends.backend_factory import BackendFactory
from config.config_manager import ConfigManager
from viewmodel.sync_viewmodel import SyncViewModel
from view.main_view import MainView

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

_LOCK_FILE = os.path.join(tempfile.gettempdir(), "djirc2kmzsync.lock")


def _acquire_single_instance_lock():
    """Hold an exclusive lock for the process lifetime.

    The RC-2 allows a single MTP session, so a second running instance makes
    both instances hang. Returns the open lock file, or None if another
    instance already holds it.
    """
    if fcntl is None:
        return open(os.devnull)
    lock = open(_LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return None
    return lock


def _ensure_mtp_root(config: ConfigManager) -> None:
    """The RC-2 is only reachable over MTP; never run with an unset/other mode."""
    if BackendFactory.path_scheme(config.rc2_folder) != "mtp":
        config.rc2_folder = SyncViewModel.DEFAULT_MTP_RC2_ROOT
        config.save()


def main():
    instance_lock = _acquire_single_instance_lock()
    if instance_lock is None:
        warning_root = tk.Tk()
        warning_root.withdraw()
        messagebox.showwarning(
            "DJI RC-2 KMZ Sync",
            "Another copy of this app is already running.\n"
            "Only one can use the RC-2 at a time.",
        )
        warning_root.destroy()
        return

    config    = ConfigManager()
    _ensure_mtp_root(config)
    viewmodel = SyncViewModel(config)

    root = tk.Tk()
    MainView(root, viewmodel)
    root.mainloop()


if __name__ == "__main__":
    main()
