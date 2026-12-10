import os
import queue
import re
import threading
import time
import traceback
import io
import logging
import tkinter as tk
from datetime import datetime
from tkinter import ttk, filedialog, messagebox

_APP_VERSION = "v5.1"


try:
    from PIL import Image, ImageTk
except ImportError:
    Image = None
    ImageTk = None

from model.rc2_mission import RC2Mission
from model.kmz_file import KMZFile
from viewmodel.sync_viewmodel import SyncViewModel


# ---------------------------------------------------------------------------
# Colour palette & fonts
# ---------------------------------------------------------------------------
_BG         = "#f4f6f9"
_PANEL_BG   = "#ffffff"
_BORDER     = "#d8dee9"
_ACCENT     = "#d97706"         # amber  — RC-2 side
_ACCENT2    = "#2563eb"         # blue   — PC side
_TEXT       = "#1f2937"
_TEXT_DIM   = "#667085"
_SEL_BG     = "#dbeafe"
_SEL_FG     = "#0f172a"
_SUCCESS    = "#15803d"
_ERROR      = "#dc2626"
_LOG_BG     = "#f8fafc"
_LOG_BORDER = "#cbd5e1"
_MODE_BG    = "#fff7ed"
_MODE_FG    = "#9a3412"
_DUMMY_SLOT_BG = "#eeeeee"

_FONT_BODY  = ("Segoe UI", 10)
_FONT_BOLD  = ("Segoe UI", 10, "bold")
_FONT_TITLE = ("Segoe UI", 11, "bold")
_FONT_SMALL = ("Segoe UI", 8)
_INSPECT_TIMEOUT_SECONDS = 45
_GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-"
    r"[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{12}$"
)


class MainView:
    def __init__(self, root: tk.Tk, viewmodel: SyncViewModel):
        self._root      = root
        self._vm        = viewmodel
        self._missions_by_guid: dict[str, RC2Mission] = {}
        self._last_rc2_missions: list[RC2Mission] = []
        self._last_preview_data: dict[str, bytes | None] = {}
        self._previous_refresh_guids: set[str] = set()
        self._new_guids_in_latest_refresh: set[str] = set()
        self._new_guid_highlight_expires_at = 0.0
        self._rc2_guid_baseline_initialized = False
        self._mission_preview_images: dict[str, tk.PhotoImage] = {}
        self._selected_preview_image: tk.PhotoImage | None = None
        self._selected_preview_guid: str | None = None
        self._preview_placeholder: tk.PhotoImage | None = None
        self._preview_large_placeholder: tk.PhotoImage | None = None
        self._preview_popup: tk.Toplevel | None = None
        self._preview_popup_label: tk.Label | None = None
        self._preview_popup_image: tk.PhotoImage | None = None
        self._preview_popup_resize_after_id: str | None = None
        self._inspect_popup: tk.Toplevel | None = None
        self._refresh_queue: queue.Queue = queue.Queue()
        self._copy_queue: queue.Queue = queue.Queue()
        self._inspect_queue: queue.Queue = queue.Queue()
        self._delete_queue: queue.Queue = queue.Queue()
        self._mapping_rows: list[dict[str, str]] = []
        self._pc_files_by_item: dict[str, KMZFile] = {}
        self._refresh_serial = 0
        self._refresh_active = False
        self._refresh_pc_loaded = False
        self._refresh_rc_loaded = False
        self._refresh_error_seen = False
        self._rc2_retry_after_id: str | None = None
        self._rc2_retry_in_progress = False
        self._rc2_retry_attempt = 0
        self._rc2_retry_delay_ms = self._vm.get_rc2_refresh_retry_interval_seconds() * 1000
        self._rc2_connected = False
        self._rc2_last_probe_connected: bool | None = None
        self._rc2_probe_miss_streak = 0
        self._rc2_probe_grace_until = 0.0
        self._rc2_monitor_stop = threading.Event()
        self._rc2_monitor_thread: threading.Thread | None = None
        self._rc2_scan_lock = threading.Lock()
        self._busy = False
        self._busy_popup: tk.Toplevel | None = None
        self._busy_popup_message_var: tk.StringVar | None = None
        self._busy_popup_progress: ttk.Progressbar | None = None
        self._copy_in_progress = False
        self._copy_target_guid = ""
        self._copy_progress_after_id: str | None = None
        self._copy_progress_started_at = 0.0
        self._copy_progress_operation = ""
        self._inspect_in_progress = False
        self._inspect_request_id = 0
        self._inspect_watchdog_after_id: str | None = None
        self._inspect_started_at = 0.0
        self._delete_in_progress = False
        self._force_mapping_rerender_on_next_refresh_done = False
        self._refresh_pending = False
        self._refresh_session_pending = False
        self._preview_bg_in_progress = False
        self._preview_retry_after_id: str | None = None
        self._preview_retry_attempt = 0
        self._preview_retry_pending_guids: set[str] = set()
        self._preview_retry_delay_ms = max(2000, self._vm.get_rc2_refresh_retry_interval_seconds() * 1000)
        self._preview_pause_for_copy = False
        self._preview_settle_until = 0.0
        self._last_error_log_key: str | None = None
        self._last_error_log_time = 0.0
        self._log_overwrite_marks: dict[str, tuple[str, str]] = {}
        self._backend_log_handler: logging.Handler | None = None
        self._backend_logger: logging.Logger | None = None
        self._backend_logger_prev_propagate: bool | None = None
        self._setup_root()
        self._apply_styles()
        self._rc2_filter_var = tk.StringVar(value="")
        self._build_ui()
        self._install_backend_log_bridge()
        self._install_button_click_logging()
        self._start_rc2_connection_monitor()
        # Ensure uncaught Tk callback exceptions are surfaced in the UI log.
        self._root.report_callback_exception = self._handle_callback_exception
        self._refresh()

    # ------------------------------------------------------------------
    # Root window
    # ------------------------------------------------------------------
    def _setup_root(self) -> None:
        self._root.title("DJI RC-2  KMZ Mission Sync")
        width, height = 1400, 940
        self._root.minsize(920, 760)
        self._root.configure(bg=_BG)
        self._root.resizable(True, True)

        # Center the initial window on the active display.
        self._root.update_idletasks()
        screen_w = self._root.winfo_screenwidth()
        screen_h = self._root.winfo_screenheight()
        x = max((screen_w - width) // 2, 0)
        y = max((screen_h - height) // 2, 0)
        self._root.geometry(f"{width}x{height}+{x}+{y}")
        self._root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_close(self) -> None:
        self._cancel_rc2_background_retry(reset_attempts=False)
        self._cancel_preview_background_retry(reset_attempts=False)
        self._stop_copy_progress()
        self._rc2_monitor_stop.set()
        self._flush_path_entries()
        if self._preview_popup is not None and self._preview_popup.winfo_exists():
            self._preview_popup.destroy()
        if self._inspect_popup is not None and self._inspect_popup.winfo_exists():
            self._inspect_popup.destroy()
        if self._inspect_watchdog_after_id is not None:
            try:
                self._root.after_cancel(self._inspect_watchdog_after_id)
            except Exception:
                pass
            self._inspect_watchdog_after_id = None
        self._remove_backend_log_bridge()
        self._hide_busy_popup()
        try:
            self._vm.shutdown()
        except Exception:
            pass
        self._root.destroy()

    def _install_backend_log_bridge(self) -> None:
        if self._backend_log_handler is not None:
            return

        logger = logging.getLogger("backends.mtp.mac_mtp_backend")

        class _TkLogHandler(logging.Handler):
            def __init__(self, outer: "MainView") -> None:
                super().__init__(level=logging.WARNING)
                self._outer = outer

            def emit(self, record: logging.LogRecord) -> None:
                try:
                    level_name = (record.levelname or "INFO").upper()
                    panel_level = "WARN" if level_name == "WARNING" else level_name
                    message = record.getMessage()

                    def _append() -> None:
                        self._outer._log(message, level=panel_level)

                    self._outer._root.after(0, _append)
                except Exception:
                    pass

        handler = _TkLogHandler(self)
        self._backend_logger_prev_propagate = logger.propagate
        logger.propagate = False
        logger.addHandler(handler)
        self._backend_logger = logger
        self._backend_log_handler = handler

    def _remove_backend_log_bridge(self) -> None:
        if self._backend_logger is None or self._backend_log_handler is None:
            return
        try:
            self._backend_logger.removeHandler(self._backend_log_handler)
        except Exception:
            pass
        if self._backend_logger_prev_propagate is not None:
            self._backend_logger.propagate = self._backend_logger_prev_propagate
        self._backend_log_handler = None
        self._backend_logger = None
        self._backend_logger_prev_propagate = None

    def _start_rc2_connection_monitor(self) -> None:
        if self._rc2_monitor_thread and self._rc2_monitor_thread.is_alive():
            return

        def _worker() -> None:
            # Poll RC connectivity in the background so unplug/replug updates mode
            # color even when no manual refresh is triggered.
            while not self._rc2_monitor_stop.is_set():
                rc_io_busy = (
                    self._refresh_active
                    or self._rc2_retry_in_progress
                    or self._preview_bg_in_progress
                    or self._copy_in_progress
                    or self._delete_in_progress
                    or self._inspect_in_progress
                )
                if rc_io_busy:
                    self._rc2_monitor_stop.wait(5.0)
                    continue

                try:
                    with self._rc2_scan_lock:
                        connected = self._vm.is_rc2_connected(timeout_seconds=4)
                except Exception:
                    connected = False

                self._root.after(0, lambda c=connected: self._on_rc2_probe_result(c))
                self._rc2_monitor_stop.wait(5.0)

        self._rc2_monitor_thread = threading.Thread(target=_worker, daemon=True)
        self._rc2_monitor_thread.start()

    def _on_rc2_probe_result(self, connected: bool) -> None:
        was_connected = self._rc2_last_probe_connected

        if connected:
            self._rc2_probe_miss_streak = 0
            self._rc2_probe_grace_until = 0.0
            self._rc2_last_probe_connected = True
            self._update_connection_mode(rc2_connected=True)

            if was_connected is None:
                return

            if not was_connected:
                self._log("RC-2 waypoint path detected. Triggering refresh.", level="INFO")
                if self._busy or self._refresh_active:
                    self._refresh_pending = True
                    return
                self._refresh()
            return

        # A single failed probe can happen transiently while macOS USB daemons
        # race MTP. Require two consecutive misses before marking disconnected.
        if time.monotonic() < self._rc2_probe_grace_until:
            self._log("RC-2 probe miss ignored during post-copy-back grace period.", level="DEBUG")
            return

        self._rc2_probe_miss_streak += 1
        if was_connected and self._rc2_probe_miss_streak < 2:
            self._log("RC-2 probe miss detected; waiting for confirmation.", level="DEBUG")
            return

        self._rc2_last_probe_connected = False
        self._update_connection_mode(rc2_connected=False)

        if was_connected is None:
            return

        if was_connected:
            self._log("RC-2 waypoint path no longer available.", level="WARN")
            self._schedule_rc2_background_retry("monitor detected disconnect")

    def _flush_path_entries(self) -> None:
        """Persist any unsaved path-entry edits (e.g. paste without pressing Enter)."""
        rc2_path = self._rc2_entry.get().strip()
        pc_path  = self._pc_entry.get().strip()
        if rc2_path != self._vm.rc2_folder:
            self._vm.set_rc2_folder(rc2_path)
        if pc_path != self._vm.pc_folder:
            self._vm.set_pc_folder(pc_path)

    # ------------------------------------------------------------------
    # Styles
    # ------------------------------------------------------------------
    def _apply_styles(self) -> None:
        s = ttk.Style()
        s.theme_use("clam")

        s.configure(".",          background=_BG,       foreground=_TEXT,    font=_FONT_BODY)
        s.configure("TFrame",     background=_BG)
        s.configure("TLabel",     background=_BG,       foreground=_TEXT)
        s.configure("TEntry",     fieldbackground=_PANEL_BG, foreground=_TEXT,
                    insertcolor=_TEXT, bordercolor=_BORDER,
                    lightcolor=_BORDER, darkcolor=_BORDER)

        s.configure("TButton",    background="#edf2f7", foreground=_TEXT,
                    borderwidth=0, focusthickness=0, padding=6)
        s.map("TButton",
              background=[("active", "#e2e8f0"), ("pressed", "#cbd5e1")])

        s.configure("Accent.TButton", background=_ACCENT, foreground="#ffffff",
                    font=_FONT_BOLD, padding=(14, 8))
        s.map("Accent.TButton",
              background=[("active", "#b45309"), ("pressed", "#92400e")])

        s.configure("Treeview",
                    background=_PANEL_BG, fieldbackground=_PANEL_BG,
                    foreground=_TEXT, rowheight=28, font=_FONT_BODY,
                    borderwidth=0)
        s.configure("Mission.Treeview",
                background=_PANEL_BG, fieldbackground=_PANEL_BG,
                foreground=_TEXT, rowheight=68, font=_FONT_BODY,
                borderwidth=0)
        s.configure("Treeview.Heading",
                    background=_BG, foreground=_ACCENT2,
                    font=_FONT_BOLD, relief="flat", borderwidth=0)
        s.map("Treeview",
              background=[("selected", _SEL_BG)],
              foreground=[("selected", _SEL_FG)])
        s.map("Treeview.Heading",
              background=[("active", "#e5e7eb")])

        s.configure("TSeparator", background=_BORDER)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        # Header
        header = tk.Frame(self._root, bg=_PANEL_BG, height=48)
        header.pack(fill=tk.X)
        tk.Label(header, text="DJI RC-2  KMZ Mission Sync",
                 bg=_PANEL_BG, fg=_ACCENT, font=("Segoe UI", 13, "bold")).pack(
            side=tk.LEFT, padx=16, pady=10)
        tk.Label(header, text="RC-2  ←→  DJI Mission Planner",
                 bg=_PANEL_BG, fg=_TEXT_DIM, font=_FONT_SMALL).pack(
            side=tk.LEFT, padx=4, pady=10)
        tk.Label(
            header,
            text=_APP_VERSION,
            bg=_PANEL_BG,
            fg=_TEXT_DIM,
            font=_FONT_SMALL,
        ).pack(side=tk.LEFT, padx=4, pady=10)

        # Refresh button (right side)
        ttk.Button(
            header,
            text="Refresh",
            command=lambda: self._refresh(renew_rc2_session=True),
            style="Accent.TButton"
        ).pack(side=tk.RIGHT, padx=(0, 8), pady=8)

        self._mode_var = tk.StringVar(value="Mode: Not Set")
        self._mode_label = tk.Label(
            header,
            textvariable=self._mode_var,
            bg=_MODE_BG,
            fg=_MODE_FG,
            font=_FONT_SMALL,
            padx=10,
            pady=4,
        )
        self._mode_label.pack(side=tk.RIGHT, padx=16, pady=8)
        self._busy_var = tk.StringVar(value="")
        self._busy_label = tk.Label(
            header,
            textvariable=self._busy_var,
            bg=_PANEL_BG,
            fg=_TEXT_DIM,
            font=_FONT_SMALL,
            anchor=tk.E,
        )
        self._busy_label.pack(side=tk.RIGHT, padx=(0, 10), pady=10)

        # Path config bar
        cfg = tk.Frame(self._root, bg=_BG)
        cfg.pack(fill=tk.X, padx=12, pady=(10, 4))
        self._rc2_entry = self._path_row(cfg, "RC-2 Root:",     self._vm.rc2_folder, self._browse_rc2, row=0)
        self._pc_entry  = self._path_row(cfg, "PC KMZ Folder:", self._vm.pc_folder,  self._browse_pc,  row=1)

        # Refresh lists when a path is edited manually.
        self._rc2_entry.bind("<Return>", lambda _event: self._refresh())
        self._pc_entry.bind("<Return>", lambda _event: self._refresh())
        self._rc2_entry.bind("<FocusOut>", lambda _event: self._refresh())
        self._pc_entry.bind("<FocusOut>", lambda _event: self._refresh())

        ttk.Separator(self._root, orient="horizontal").pack(fill=tk.X, padx=12, pady=4)

        # Main panel
        main = tk.Frame(self._root, bg=_BG, height=420)
        main.pack(fill=tk.X, expand=False, padx=12, pady=(0, 4))
        main.pack_propagate(False)

        self._rc2_tree = self._mission_panel(main)
        self._copy_button_panel(main)
        self._pc_tree  = self._kmz_panel(main)
        self._selected_preview_panel(main)
        self._bind_tree_clear_on_blank(self._rc2_tree)
        self._bind_tree_clear_on_blank(self._pc_tree)
        self._root.bind("<Escape>", self._clear_all_selections)

        # Status bar
        self._status_var = tk.StringVar(value="Ready.")
        self._status_label = tk.Label(
            self._root, textvariable=self._status_var,
            bg=_BG, fg=_TEXT_DIM, font=_FONT_SMALL, anchor=tk.W)
        self._status_label.pack(fill=tk.X, padx=14, pady=(0, 6))

        # Activity log panel
        bottom_tabs = ttk.Notebook(self._root)
        bottom_tabs.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 10))

        log_panel = tk.Frame(bottom_tabs, bg=_PANEL_BG, highlightthickness=1,
                     highlightbackground=_LOG_BORDER, highlightcolor=_LOG_BORDER)
        mapping_panel = tk.Frame(bottom_tabs, bg=_PANEL_BG, highlightthickness=1,
                     highlightbackground=_LOG_BORDER, highlightcolor=_LOG_BORDER)
        bottom_tabs.add(log_panel, text="Activity Log")
        bottom_tabs.add(mapping_panel, text="Mission Mapping")

        log_header = tk.Frame(log_panel, bg=_PANEL_BG)
        log_header.pack(fill=tk.X, padx=8, pady=(6, 2))

        tk.Label(
            log_header,
            text="Activity Log",
            bg=_PANEL_BG,
            fg=_TEXT_DIM,
            font=_FONT_SMALL,
            anchor=tk.W,
        ).pack(side=tk.LEFT)
        ttk.Button(
            log_header,
            text="Detect RC-2",
            command=self._detect_rc2,
        ).pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Button(
            log_header,
            text="Inspect + Metadata",
            command=lambda: self._inspect_selected_mission(deep=True),
        ).pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Button(
            log_header,
            text="Clear Preview Cache",
            command=self._clear_preview_cache,
        ).pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Button(
            log_header,
            text="Inspect KMZ",
            command=lambda: self._inspect_selected_mission(deep=False),
        ).pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Button(log_header, text="Clear Log", command=self._clear_log).pack(side=tk.RIGHT)
        ttk.Button(log_header, text="Copy Log", command=self._copy_log_to_clipboard).pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Button(log_header, text="Save Log...", command=self._save_log_to_file).pack(side=tk.RIGHT, padx=(0, 6))

        log_body = tk.Frame(log_panel, bg=_PANEL_BG)
        log_body.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

        self._log_text = tk.Text(
            log_body,
            height=20,
            wrap="word",
            bg=_LOG_BG,
            fg=_TEXT,
            relief="flat",
            borderwidth=0,
            font=_FONT_SMALL,
            state=tk.NORMAL,
        )
        self._log_text.bind("<Button-1>", self._focus_log)
        self._log_text.bind("<Control-a>", self._select_all_log)
        self._log_text.bind("<Control-A>", self._select_all_log)
        self._log_text.bind("<Control-c>", self._copy_selected_log)
        self._log_text.bind("<Control-C>", self._copy_selected_log)
        self._log_text.bind("<Key>", self._block_log_editing)
        log_scroll = ttk.Scrollbar(log_body, orient="vertical", command=self._log_text.yview)
        self._log_text.configure(yscrollcommand=log_scroll.set)
        self._log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        # Mission mapping tab
        mapping_header = tk.Frame(mapping_panel, bg=_PANEL_BG)
        mapping_header.pack(fill=tk.X, padx=8, pady=(6, 2))
        tk.Label(
            mapping_header,
            text="Latest Source → RC-2 Mission Mapping",
            bg=_PANEL_BG,
            fg=_TEXT_DIM,
            font=_FONT_SMALL,
            anchor=tk.W,
        ).pack(side=tk.LEFT)
        ttk.Button(
            mapping_header,
            text="Delete Selected Mapping",
            command=self._delete_selected_mapping,
        ).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(
            mapping_header,
            text="Refresh Mapping",
            command=self._refresh_mapping,
        ).pack(side=tk.RIGHT)

        self._mapping_updated_var = tk.StringVar(value="Updated: n/a")
        tk.Label(
            mapping_panel,
            textvariable=self._mapping_updated_var,
            bg=_PANEL_BG,
            fg=_TEXT_DIM,
            font=_FONT_SMALL,
            anchor=tk.W,
        ).pack(fill=tk.X, padx=10, pady=(0, 2))

        self._mapping_note_var = tk.StringVar(value="")
        tk.Label(
            mapping_panel,
            textvariable=self._mapping_note_var,
            bg=_PANEL_BG,
            fg=_TEXT_DIM,
            font=_FONT_SMALL,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=1200,
        ).pack(fill=tk.X, padx=10, pady=(0, 6))

        mapping_body = tk.Frame(mapping_panel, bg=_PANEL_BG)
        mapping_body.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        self._mapping_tree = ttk.Treeview(
            mapping_body,
            columns=("source", "mission", "target", "mode", "copied"),
            show="headings",
            selectmode="browse",
        )
        self._mapping_tree.heading("source", text="Source KMZ")
        self._mapping_tree.heading("mission", text="Mission GUID")
        self._mapping_tree.heading("target", text="Saved As")
        self._mapping_tree.heading("mode", text="Mode")
        self._mapping_tree.heading("copied", text="Copied At")
        self._mapping_tree.column("source", width=300, stretch=True)
        self._mapping_tree.column("mission", width=300, stretch=True)
        self._mapping_tree.column("target", width=240, stretch=True)
        self._mapping_tree.column("mode", width=100, stretch=False, anchor=tk.CENTER)
        self._mapping_tree.column("copied", width=180, stretch=False)
        map_scroll = ttk.Scrollbar(mapping_body, orient="vertical", command=self._mapping_tree.yview)
        self._mapping_tree.configure(yscrollcommand=map_scroll.set)
        self._mapping_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        map_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._bind_tree_clear_on_blank(self._mapping_tree)

        self._log("Application started.")
        if Image is None or ImageTk is None:
            self._log(
                "Preview decoder unavailable (Pillow not bundled). Mission thumbnails will show placeholders.",
                level="WARN",
            )
        self._refresh_mapping()

    def _install_button_click_logging(self) -> None:
        # Log left-click interactions on all UI buttons in one place.
        self._root.bind_all("<ButtonRelease-1>", self._on_any_button_click, add="+")

    def _on_any_button_click(self, event) -> None:
        widget = event.widget
        if not isinstance(widget, (tk.Button, ttk.Button)):
            return

        if str(widget.cget("state")) == str(tk.DISABLED):
            return

        try:
            text = str(widget.cget("text") or "").strip()
        except Exception:
            text = ""

        label = text if text else widget.winfo_class()
        self._log(f"Button clicked: {label}", level="INFO")

    def _bind_tree_clear_on_blank(self, tree: ttk.Treeview) -> None:
        tree.bind("<Button-1>", lambda event, tv=tree: self._clear_tree_selection_if_blank(tv, event), add="+")

    @staticmethod
    def _clear_tree_selection_if_blank(tree: ttk.Treeview, event) -> None:
        region = tree.identify("region", event.x, event.y)
        row_id = tree.identify_row(event.y)
        if region in ("tree", "cell") and row_id:
            return
        tree.selection_remove(tree.selection())
        tree.focus("")

    def _clear_all_selections(self, _event=None):
        for tree in (self._rc2_tree, self._pc_tree, self._mapping_tree):
            tree.selection_remove(tree.selection())
            tree.focus("")
        self._set_large_preview(None)
        self._set_status("Selections cleared.", colour=_TEXT_DIM)
        return "break"

    @staticmethod
    def _block_log_editing(event) -> str | None:
        if event.keysym in {"BackSpace", "Delete", "Return", "KP_Enter", "Tab", "Insert"}:
            return "break"
        if event.state & 0x4 and event.keysym.lower() in {"v", "x"}:
            return "break"
        if event.char and event.char.isprintable():
            return "break"
        return None

    # ------------------------------------------------------------------
    # Path row helper
    # ------------------------------------------------------------------
    def _path_row(self, parent, label: str, default: str,
                  browse_cmd, row: int) -> ttk.Entry:
        tk.Label(parent, text=label, bg=_BG, fg=_TEXT_DIM,
                 font=_FONT_SMALL, width=14, anchor=tk.E).grid(
            row=row, column=0, sticky=tk.E, padx=(0, 6), pady=3)

        entry = ttk.Entry(parent, width=68)
        entry.insert(0, default)
        entry.grid(row=row, column=1, sticky=tk.EW, padx=(0, 6), pady=3)

        ttk.Button(parent, text="…", width=3, command=browse_cmd).grid(
            row=row, column=2, pady=3)

        parent.columnconfigure(1, weight=1)
        return entry

    # ------------------------------------------------------------------
    # Left panel — RC-2 missions
    # ------------------------------------------------------------------
    def _mission_panel(self, parent) -> ttk.Treeview:
        frame = tk.Frame(parent, bg=_PANEL_BG, width=480)
        frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=False)
        frame.pack_propagate(False)

        # Configure grid rows: top (fixed), middle (expanding), bottom (fixed)
        frame.grid_rowconfigure(1, weight=1)
        frame.grid_columnconfigure(0, weight=1)

        # Top section - labels and filter
        top_frame = tk.Frame(frame, bg=_PANEL_BG)
        top_frame.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 2))

        tk.Label(top_frame, text="DJI RC-2  —  Mission Slots",
                 bg=_PANEL_BG, fg=_ACCENT, font=_FONT_TITLE).pack(anchor=tk.W)
        tk.Label(top_frame, text="Filter by mission name, GUID, or timestamp",
                 bg=_PANEL_BG, fg=_TEXT_DIM, font=_FONT_SMALL).pack(
            anchor=tk.W, pady=(0, 4))

        filter_entry = ttk.Entry(top_frame, textvariable=self._rc2_filter_var)
        filter_entry.pack(fill=tk.X, pady=(0, 6))
        filter_entry.bind("<KeyRelease>", lambda _event: self._render_rc2_tree())

        # Middle section - tree with scrollbar
        tree_frame = tk.Frame(frame, bg=_PANEL_BG)
        tree_frame.grid(row=1, column=0, sticky="nsew", padx=(6, 0), pady=(0, 6))
        tree_frame.grid_rowconfigure(0, weight=1)
        tree_frame.grid_columnconfigure(0, weight=1)

        tree = ttk.Treeview(tree_frame, columns=("slot",),
                    show="tree headings", selectmode="browse",
                    style="Mission.Treeview")
        tree.heading("#0", text="Preview")
        tree.heading("slot", text="Mission (KMZ / Slot GUID / Last Modified)")
        tree.column("#0", width=92, minwidth=92, stretch=False, anchor=tk.CENTER)
        tree.column("slot", width=300, stretch=True)
        tree.tag_configure("empty", foreground=_TEXT_DIM)
        tree.tag_configure("dummy_slot", background=_DUMMY_SLOT_BG)
        tree.tag_configure("new_mission", background="#dcfce7")
        tree.bind("<<TreeviewSelect>>", self._on_rc2_selection_changed)

        vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        vsb.grid(row=0, column=1, sticky="ns", padx=(0, 4))
        tree.grid(row=0, column=0, sticky="nsew")

        # Bottom section - delete button
        bottom_frame = tk.Frame(frame, bg=_PANEL_BG)
        bottom_frame.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 8))
        ttk.Button(bottom_frame, text="Delete Selected Mission", command=self._delete_selected_mission).pack(
            fill=tk.X
        )

        return tree

    # ------------------------------------------------------------------
    # Centre — copy button
    # ------------------------------------------------------------------
    def _copy_button_panel(self, parent) -> None:
        frame = tk.Frame(parent, bg=_BG, width=100)
        frame.pack(side=tk.LEFT, fill=tk.Y, padx=8)
        frame.pack_propagate(False)

        tk.Frame(frame, bg=_BG).pack(expand=True, fill=tk.BOTH)
        ttk.Button(frame, text="COPY  ◀", style="Accent.TButton",
                   command=self._on_copy).pack(padx=8, pady=4)
        ttk.Button(frame, text="COPY  ▶",
                   command=self._on_copy_back).pack(padx=8, pady=4)
        ttk.Button(frame, text="Restore\nDummy  ◀",
            command=self._restore_dummy_slot).pack(padx=8, pady=4)
        tk.Label(frame, text="select KMZ\nthen COPY\nto dummy slot",
                 bg=_BG, fg=_TEXT_DIM, font=_FONT_SMALL,
                 justify=tk.CENTER).pack(pady=(6, 0))
        ttk.Button(frame, text="Set Dummy Slot",
            command=self._set_dummy_slot).pack(padx=8, pady=(8, 4))
        tk.Frame(frame, bg=_BG).pack(expand=True, fill=tk.BOTH)

    # ------------------------------------------------------------------
    # Right panel — PC KMZ files
    # ------------------------------------------------------------------
    def _kmz_panel(self, parent) -> ttk.Treeview:
        frame = tk.Frame(parent, bg=_PANEL_BG, width=380)
        frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=False)
        frame.pack_propagate(False)

        # Configure grid rows: top (fixed), middle (expanding), bottom (fixed)
        frame.grid_rowconfigure(1, weight=1)
        frame.grid_columnconfigure(0, weight=1)

        # Top section - labels
        top_frame = tk.Frame(frame, bg=_PANEL_BG)
        top_frame.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 2))

        tk.Label(top_frame, text="PC Source  —  DJI Mission Planner KMZ Files",
                 bg=_PANEL_BG, fg=_ACCENT2, font=_FONT_TITLE).pack(anchor=tk.W)
        tk.Label(top_frame, text="select the mission to inject",
                 bg=_PANEL_BG, fg=_TEXT_DIM, font=_FONT_SMALL).pack(
            anchor=tk.W, pady=(0, 4))

        # Middle section - tree with scrollbar
        tree_frame = tk.Frame(frame, bg=_PANEL_BG)
        tree_frame.grid(row=1, column=0, sticky="nsew", padx=(6, 0), pady=(0, 6))
        tree_frame.grid_rowconfigure(0, weight=1)
        tree_frame.grid_columnconfigure(0, weight=1)

        tree = ttk.Treeview(tree_frame, columns=("filename", "last_written"),
                                show="tree headings", selectmode="browse")
        tree.heading("#0", text="Folder / Path")
        tree.heading("filename", text="KMZ Filename")
        tree.heading("last_written", text="Last Written")
        tree.column("#0", width=120, stretch=False)
        tree.column("filename", width=170, stretch=True)
        tree.column("last_written", width=160, stretch=False)

        vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        vsb.grid(row=0, column=1, sticky="ns", padx=(0, 4))
        tree.grid(row=0, column=0, sticky="nsew")

        # Bottom section - delete button
        bottom_frame = tk.Frame(frame, bg=_PANEL_BG)
        bottom_frame.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 8))
        ttk.Button(bottom_frame, text="Delete Selected KMZ", command=self._delete_selected_kmz).pack(
            fill=tk.X
        )

        return tree

    def _selected_preview_panel(self, parent) -> None:
        frame = tk.Frame(parent, bg=_PANEL_BG, width=420)
        frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=False, padx=(8, 0))
        frame.pack_propagate(False)

        top_frame = tk.Frame(frame, bg=_PANEL_BG)
        top_frame.pack(fill=tk.X, padx=10, pady=(8, 2))
        tk.Label(
            top_frame,
            text="Selected RC Mission Preview",
            bg=_PANEL_BG,
            fg=_ACCENT,
            font=_FONT_TITLE,
        ).pack(anchor=tk.W)
        tk.Label(
            top_frame,
            text="Double click for larger image and easier location identification",
            bg=_PANEL_BG,
            fg=_TEXT_DIM,
            font=_FONT_SMALL,
        ).pack(anchor=tk.W, pady=(0, 4))

        image_frame = tk.Frame(frame, bg=_PANEL_BG)
        image_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(4, 8))

        self._selected_preview_label = tk.Label(
            image_frame,
            bg=_PANEL_BG,
            image=self._preview_large_placeholder_image(),
            borderwidth=1,
            relief="solid",
            cursor="hand2",
        )
        self._selected_preview_label.pack(fill=tk.BOTH, expand=True)
        self._selected_preview_label.bind("<Double-Button-1>", self._on_preview_double_click)

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------
    def _browse_rc2(self) -> None:
        path = filedialog.askdirectory(title="Select DJI RC-2 Waypoint Root Folder")
        if path:
            self._rc2_entry.delete(0, tk.END)
            self._rc2_entry.insert(0, path)
            self._vm.set_rc2_folder(path)
            self._log(f"RC-2 root set to: {path}")
            self._refresh()

    def _browse_pc(self) -> None:
        path = filedialog.askdirectory(title="Select PC Source KMZ Folder")
        if path:
            self._pc_entry.delete(0, tk.END)
            self._pc_entry.insert(0, path)
            self._vm.set_pc_folder(path)
            self._log(f"PC KMZ folder set to: {path}")
            self._refresh()

    def _on_copy(self) -> None:
        if self._copy_in_progress:
            self._set_status("Copy already in progress...", colour=_TEXT_DIM)
            self._log("Copy request ignored: copy is already in progress.", level="WARN")
            return

        if not self._can_run_rc2_file_operation("copy"):
            return

        kmz_file = self._selected_kmz()

        if kmz_file is None:
            self._set_status("Select one KMZ file first.", colour=_ERROR)
            self._log("Copy blocked: no KMZ file selected.", level="WARN")
            return

        mission = self._selected_mission()
        target_label = "selected slot"
        if mission is None:
            dummy_guid = self._vm.get_dummy_slot_guid().strip()
            if not dummy_guid:
                self._set_status("Select an RC mission or set the RC dummy mission slot first.", colour=_ERROR)
                self._log(
                    "Copy blocked: no RC mission selected and dummy slot is not configured.",
                    level="WARN",
                )
                return

            mission = self._resolve_dummy_mission()
            if mission is None:
                self._set_status("Set or select the RC dummy mission slot first.", colour=_ERROR)
                self._log(
                    "Copy blocked: configured dummy slot could not be resolved.",
                    level="WARN",
                )
                return
            target_label = "dummy slot"

        # Never query the RC-2 on the UI thread; use the already-loaded slot
        # state for the log. The worker re-resolves the live filename.
        dest_filename = mission.kmz_name if mission.kmz_name else f"{mission.guid}.kmz"
        slot_has_existing_kmz = bool(mission.kmz_name)
        self._log(f"Copy requested: {kmz_file.filename} -> {target_label} {mission.guid}", level="INFO")
        self._log(
            f"Copy started: source={kmz_file.full_path} | destination={mission.full_folder_path}\\{dest_filename}",
            level="INFO",
        )
        if slot_has_existing_kmz:
            self._log(
                f"Target slot contains '{dest_filename}'. Attempting overwrite.",
                level="INFO",
            )
        self._log(self._vm.confirm_copy_message(mission, kmz_file).replace("\n", " | "), level="INFO")

        self._pause_preview_background_for_copy()
        self._copy_target_guid = mission.guid
        self._set_busy(True, "Copying mission to RC-2...")
        self._set_status("Copy in progress...", colour=_TEXT_DIM)
        self._copy_in_progress = True
        self._start_copy_progress("Copy to RC-2")

        def _worker() -> None:
            started = time.monotonic()
            try:
                with self._rc2_scan_lock:
                    ok, msg = self._vm.execute_copy(
                        mission,
                        kmz_file,
                    )
            except Exception as exc:
                ok, msg = False, f"Unhandled copy error: {exc}"
            elapsed_ms = int((time.monotonic() - started) * 1000)
            self._copy_queue.put(("copy_to_rc", ok, msg, elapsed_ms))

        threading.Thread(target=_worker, daemon=True).start()
        self._root.after(50, self._drain_copy_queue)

    def _restore_dummy_slot(self) -> None:
        if self._copy_in_progress:
            self._set_status("Copy already in progress...", colour=_TEXT_DIM)
            self._log("Restore dummy request ignored: copy is already in progress.", level="WARN")
            return

        if not self._can_run_rc2_file_operation("restore dummy"):
            return

        mission = self._resolve_dummy_mission()
        if mission is None:
            self._set_status("Set or select the RC dummy mission slot first.", colour=_ERROR)
            self._log("Restore dummy blocked: dummy slot is not configured and no RC-2 mission is selected.", level="WARN")
            return

        kmz_file = self._find_pc_dummy_kmz_file()
        if kmz_file is None:
            self._set_status("dummy.kmz not found in PC KMZ list.", colour=_ERROR)
            self._log("Restore dummy blocked: could not find dummy.kmz in PC source list.", level="WARN")
            return

        dest_filename = mission.kmz_name if mission.kmz_name else f"{mission.guid}.kmz"
        self._log(f"Restore dummy requested: {kmz_file.filename} -> mission {mission.guid}", level="INFO")
        self._log(
            f"Restore dummy started: source={kmz_file.full_path} | destination={mission.full_folder_path}\\{dest_filename}",
            level="INFO",
        )

        self._pause_preview_background_for_copy()
        self._copy_target_guid = mission.guid
        self._set_busy(True, "Restoring dummy slot...")
        self._set_status("Restore dummy in progress...", colour=_TEXT_DIM)
        self._copy_in_progress = True
        self._start_copy_progress("Restore dummy slot")

        def _worker() -> None:
            started = time.monotonic()
            try:
                with self._rc2_scan_lock:
                    ok, msg = self._vm.execute_copy(mission, kmz_file)
            except Exception as exc:
                ok, msg = False, f"Unhandled restore dummy error: {exc}"
            elapsed_ms = int((time.monotonic() - started) * 1000)
            self._copy_queue.put(("restore_dummy", ok, msg, elapsed_ms))

        threading.Thread(target=_worker, daemon=True).start()
        self._root.after(50, self._drain_copy_queue)

    def _set_dummy_slot(self) -> None:
        mission = self._selected_mission()
        if mission is None:
            self._set_status("Select the RC dummy mission slot first.", colour=_ERROR)
            self._log("Set dummy slot blocked: no RC-2 mission selected.", level="WARN")
            return

        self._vm.set_dummy_slot_guid(mission.guid)
        self._render_rc2_tree()
        self._set_status(f"Dummy slot set to {mission.guid}.", colour=_SUCCESS)
        self._log(f"Dummy slot saved: {mission.guid}", level="OK")

    def _on_copy_back(self) -> None:
        if self._copy_in_progress:
            self._set_status("Copy already in progress...", colour=_TEXT_DIM)
            self._log("Copy-back request ignored: copy is already in progress.", level="WARN")
            return

        if not self._can_run_rc2_file_operation("copy-back"):
            return

        mission = self._selected_mission()
        target_kmz = self._selected_kmz()

        if mission is None:
            self._set_status("Select an existing RC-2 mission first.", colour=_ERROR)
            self._log("Copy-back blocked: no RC-2 mission selected.", level="WARN")
            return

        if target_kmz is None:
            dummy_guid = self._vm.get_dummy_slot_guid().strip()
            if dummy_guid and mission.guid == dummy_guid:
                default_name = "dummy.kmz"
            else:
                default_name = f"{mission.guid}.kmz"
            self._log(
                f"Copy-back target not selected. Defaulting target filename to {default_name}",
                level="INFO",
            )
            target_name = default_name
            target_kmz = KMZFile(
                filename=default_name,
                full_path=os.path.join(self._vm.pc_folder, default_name),
            )
        else:
            target_name = target_kmz.filename

        self._log(f"Copy-back requested: mission {mission.guid} -> {target_name}", level="INFO")
        self._pause_preview_background_for_copy()
        self._set_busy(True, "Copying mission back to PC...")
        self._set_status("Copy-back in progress...", colour=_TEXT_DIM)
        self._copy_in_progress = True
        self._start_copy_progress("Copy-back to PC")

        def _worker() -> None:
            started = time.monotonic()
            try:
                with self._rc2_scan_lock:
                    ok, msg = self._vm.execute_copy_from_mission(mission, target_kmz)
            except Exception as exc:
                ok, msg = False, f"Unhandled copy-back error: {exc}"
            elapsed_ms = int((time.monotonic() - started) * 1000)
            self._copy_queue.put(("copy_back", ok, msg, elapsed_ms))

        threading.Thread(target=_worker, daemon=True).start()
        self._root.after(50, self._drain_copy_queue)

    def _delete_selected_mission(self) -> None:
        if not self._can_run_rc2_file_operation("delete"):
            return

        mission = self._selected_mission()
        if mission is None:
            self._set_status("Select an RC-2 mission to delete.", colour=_ERROR)
            self._log("Delete blocked: no RC-2 mission selected.", level="WARN")
            return

        if not messagebox.askyesno(
            "Confirm Delete",
            f"Permanently delete RC-2 mission slot?\n\n{mission.guid}\n\nThis cannot be undone."
        ):
            return

        self._set_busy(True, "Deleting mission...")
        self._set_status("Delete in progress...", colour=_TEXT_DIM)
        self._delete_in_progress = True

        def _worker() -> None:
            started = time.monotonic()
            try:
                ok, msg = self._vm.delete_rc2_mission(mission)
            except Exception as exc:
                ok, msg = False, f"Unhandled delete error: {exc}"
            elapsed_ms = int((time.monotonic() - started) * 1000)
            self._delete_queue.put((ok, msg, elapsed_ms))

        threading.Thread(target=_worker, daemon=True).start()
        self._root.after(50, self._drain_delete_queue)

    def _delete_selected_kmz(self) -> None:
        kmz_file = self._selected_kmz()
        if kmz_file is None:
            self._set_status("Select a DJI Mission Planner KMZ file to delete.", colour=_ERROR)
            self._log("Delete blocked: no PC KMZ selected.", level="WARN")
            return

        if not messagebox.askyesno(
            "Confirm Delete",
            f"Delete PC KMZ file?\n\n{kmz_file.filename}"
        ):
            return

        ok, msg = self._vm.delete_pc_kmz_file(kmz_file)
        if ok:
            self._set_status("KMZ file deleted.", colour=_SUCCESS)
            self._log(msg, level="OK")
            files = self._vm.load_pc_kmz_files()
            pc_error = self._vm.consume_last_error()
            self._populate_pc_tree(files, pc_error)
            self._refresh_mapping()
            return

        self._set_status("✘  KMZ delete failed.", colour=_ERROR)
        self._log(msg.replace("\n", " | "), level="ERROR")

    def _delete_selected_mapping(self) -> None:
        sel = self._mapping_tree.selection()
        if not sel:
            self._set_status("Select a mapping entry to delete.", colour=_ERROR)
            self._log("Delete mapping blocked: no mapping row selected.", level="WARN")
            return

        item = self._mapping_tree.item(sel[0])
        values = item.get("values", ())
        source_filename = str(values[0]).strip() if len(values) > 0 else ""
        target_guid = str(values[1]).strip() if len(values) > 1 else ""
        if not source_filename:
            self._set_status("Selected mapping row is missing source KMZ filename.", colour=_ERROR)
            self._log("Delete mapping blocked: selected row has no source filename.", level="WARN")
            return

        if not messagebox.askyesno(
            "Confirm Delete",
            f"Delete mapping entry?\n\nSource: {source_filename}\nMission: {target_guid or 'n/a'}"
        ):
            return

        ok, msg = self._vm.delete_copy_mapping_entry(source_filename, target_guid)
        if ok:
            self._set_status("Mapping entry deleted.", colour=_SUCCESS)
            self._log(msg, level="OK")
            self._refresh_mapping(rerender_rc2=True)
            return

        self._set_status("✘  Mapping delete failed.", colour=_ERROR)
        self._log(msg.replace("\n", " | "), level="ERROR")

    def _drain_copy_queue(self) -> None:
        latest = None
        while True:
            try:
                latest = self._copy_queue.get_nowait()
            except queue.Empty:
                break

        if latest is None:
            if self._copy_in_progress:
                self._root.after(50, self._drain_copy_queue)
            return

        if len(latest) == 4:
            operation, ok, msg, elapsed_ms = latest
        else:
            # Backward compatibility for any legacy tuple shape.
            operation = "copy_to_rc"
            ok, msg, elapsed_ms = latest
        self._copy_in_progress = False
        self._stop_copy_progress()
        self._set_busy(False, "")

        if ok:
            if operation == "copy_back":
                self._set_status(f"✔  {msg.splitlines()[0]}", colour=_SUCCESS)
                self._log(msg.replace("\n", " | "), level="OK")
                self._log(f"Copy completed in {elapsed_ms} ms", level="DEBUG")

                # Copy-back does not modify RC slot contents; avoid expensive
                # RC/MTP list refresh and only refresh local PC/mapping views.
                files = self._vm.load_pc_kmz_files()
                pc_error = self._vm.consume_last_error()
                self._populate_pc_tree(files, pc_error)
                self._refresh_mapping(rerender_rc2=True)
                self._resume_preview_background_after_copy()
                return
            self._set_status(f"✔  {msg.splitlines()[0]}", colour=_SUCCESS)
            self._log(msg.replace("\n", " | "), level="OK")
            self._log(f"Copy completed in {elapsed_ms} ms", level="DEBUG")
            # RC writes can leave MTP unsettled briefly; defer preview pulls.
            self._preview_settle_until = time.monotonic() + 45.0
            self._log("Deferring preview background fetch for 45s after RC write.", level="DEBUG")
            self._apply_copy_to_rc_locally()
            self._resume_preview_background_after_copy()
            return

        self._set_status("✘  Copy failed.", colour=_ERROR)
        self._log(msg.replace("\n", " | "), level="ERROR")
        self._log(f"Copy failed after {elapsed_ms} ms", level="DEBUG")

        if operation == "copy_back" and self._copy_back_failure_is_not_found(msg):
            self._rc2_probe_grace_until = max(self._rc2_probe_grace_until, time.monotonic() + 20.0)
            self._log(
                "Applying 20s RC-2 probe grace after copy-back file-not-found to avoid false disconnect.",
                level="DEBUG",
            )

        if self._copy_failure_indicates_disconnect(msg):
            self._rc2_connected = False
            self._rc2_last_probe_connected = False
            self._rc2_probe_miss_streak = 2
            self._update_connection_mode(rc2_connected=False)
            self._schedule_rc2_background_retry("copy operation lost RC-2 connection")

        # Always clear copy pause state after a copy attempt. If RC-2 is
        # disconnected this will not restart preview fetch until reconnect.
        self._resume_preview_background_after_copy()

    def _apply_copy_to_rc_locally(self) -> None:
        """Reflect a successful RC-2 write on the one affected row.

        A full RC-2 re-list costs several seconds; a write only changes this
        slot's modified time, possibly its KMZ name, and invalidates its preview.
        Use Refresh to pick up missions created on the RC-2 (e.g. Save As).
        """
        mission = next(
            (m for m in self._last_rc2_missions if m.guid == self._copy_target_guid),
            None,
        )
        if mission is None:
            self._refresh()
            return

        if not mission.kmz_name:
            mission.kmz_name = f"{mission.guid}.kmz"
        mission.last_modified = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
        self._last_preview_data[mission.guid] = None
        self._render_rc2_tree()
        self._refresh_mapping(rerender_rc2=False)

    @staticmethod
    def _copy_failure_indicates_disconnect(message: str) -> bool:
        text = (message or "").lower()
        markers = (
            "nodeviceconnected",
            "no device connected",
            "no devices/emulators found",
            "mtp path not found",
            "unable to initialize device",
            "not connected",
            "connection reset",
            "device not found",
        )
        return any(marker in text for marker in markers)

    @staticmethod
    def _copy_back_failure_is_not_found(message: str) -> bool:
        text = (message or "").lower()
        return (
            "mtp file not found" in text
            or "expected mission kmz not found" in text
            or "file not found after retries" in text
        )

    def _drain_delete_queue(self) -> None:
        latest = None
        while True:
            try:
                latest = self._delete_queue.get_nowait()
            except queue.Empty:
                break

        if latest is None:
            if self._delete_in_progress:
                self._root.after(50, self._drain_delete_queue)
            return

        ok, msg, elapsed_ms = latest
        self._delete_in_progress = False
        self._set_busy(False, "")

        if ok:
            self._set_status(f"✔  Mission deleted.", colour=_SUCCESS)
            self._log(msg, level="OK")
            self._log(f"Delete completed in {elapsed_ms} ms", level="DEBUG")
            self._refresh()
            return

        self._set_status("✘  Delete failed.", colour=_ERROR)
        self._log(msg.replace("\n", " | "), level="ERROR")
        self._log(f"Delete failed after {elapsed_ms} ms", level="DEBUG")

    def _inspect_selected_mission(self, deep: bool = False) -> None:
        if self._inspect_in_progress:
            self._set_status("Mission inspection already in progress...", colour=_TEXT_DIM)
            self._log("Inspect request ignored: inspection already in progress.", level="WARN")
            return

        mission = self._selected_mission()
        if mission is None:
            self._set_status("Select an RC-2 mission to inspect.", colour=_ERROR)
            self._log("Inspect blocked: no RC-2 mission selected.", level="WARN")
            return

        self._inspect_in_progress = True
        self._inspect_request_id += 1
        request_id = self._inspect_request_id
        self._inspect_started_at = time.time()
        mode = "Deep" if deep else "Quick"
        self._set_busy(True, f"{mode} inspecting selected mission...")
        self._set_status(f"{mode} inspecting selected mission...", colour=_TEXT_DIM)
        self._log(f"{mode} inspect mission requested for mission {mission.guid}", level="INFO")

        def _worker() -> None:
            try:
                ok, details = self._vm.inspect_mission_storage(mission, deep=deep)
            except Exception:
                ok = False
                details = "Inspect failed with an unexpected error:\n" + traceback.format_exc()
            self._inspect_queue.put((ok, details, deep, request_id))

        threading.Thread(target=_worker, daemon=True).start()
        if self._inspect_watchdog_after_id is not None:
            try:
                self._root.after_cancel(self._inspect_watchdog_after_id)
            except Exception:
                pass
        self._inspect_watchdog_after_id = self._root.after(500, self._inspect_watchdog)
        self._root.after(50, self._drain_inspect_queue)

    def _inspect_watchdog(self) -> None:
        if not self._inspect_in_progress:
            self._inspect_watchdog_after_id = None
            return

        age_seconds = time.time() - self._inspect_started_at
        if age_seconds >= _INSPECT_TIMEOUT_SECONDS:
            # Invalidate any eventual late result from the hanging worker.
            self._inspect_request_id += 1
            self._inspect_in_progress = False
            self._inspect_started_at = 0.0
            self._set_busy(False, "")
            self._set_status("Inspect timed out. Try Quick Inspect or reconnect RC-2.", colour=_ERROR)
            self._log(
                f"Inspect timed out after {int(age_seconds)}s. Backend operation appears blocked.",
                level="ERROR",
            )
            self._inspect_watchdog_after_id = None
            return

        self._inspect_watchdog_after_id = self._root.after(500, self._inspect_watchdog)

    def _drain_inspect_queue(self) -> None:
        latest = None
        while True:
            try:
                latest = self._inspect_queue.get_nowait()
            except queue.Empty:
                break

        if latest is None:
            if self._inspect_in_progress:
                self._root.after(50, self._drain_inspect_queue)
            return

        if len(latest) >= 4:
            ok, details, deep, request_id = latest
        elif len(latest) >= 3:
            ok, details, deep = latest
            request_id = self._inspect_request_id
        else:
            ok, details = latest
            deep = False

        if request_id != self._inspect_request_id:
            return

        self._inspect_in_progress = False
        self._inspect_started_at = 0.0
        if self._inspect_watchdog_after_id is not None:
            try:
                self._root.after_cancel(self._inspect_watchdog_after_id)
            except Exception:
                pass
            self._inspect_watchdog_after_id = None
        self._set_busy(False, "")
        self._show_inspect_report(details, ok=ok, deep=deep)
        self._log(details, level="OK" if ok else "ERROR")
        self._set_status("Mission inspection complete." if ok else "Mission inspection failed.", colour=_SUCCESS if ok else _ERROR)

    def _show_inspect_report(self, details: str, ok: bool, deep: bool) -> None:
        title_mode = "Inspect + Metadata" if deep else "Inspect KMZ"
        status = "OK" if ok else "Failed"
        title = f"{title_mode} Report ({status})"
        try:
            if self._inspect_popup is not None and self._inspect_popup.winfo_exists():
                self._inspect_popup.destroy()

            popup = tk.Toplevel(self._root)
            self._inspect_popup = popup
            popup.title(title)
            popup.configure(bg=_PANEL_BG)
            popup.transient(self._root)
            popup.geometry("920x620")
            popup.minsize(640, 420)
            popup.protocol("WM_DELETE_WINDOW", self._close_inspect_popup)

            header = tk.Frame(popup, bg=_PANEL_BG)
            header.pack(fill=tk.X, padx=10, pady=(10, 6))

            tk.Label(
                header,
                text=title,
                bg=_PANEL_BG,
                fg=_SUCCESS if ok else _ERROR,
                font=_FONT_TITLE,
                anchor=tk.W,
            ).pack(side=tk.LEFT)

            def _copy_report() -> None:
                try:
                    self._root.clipboard_clear()
                    self._root.clipboard_append(details)
                    self._set_status("Inspect report copied to clipboard.", colour=_SUCCESS)
                except Exception:
                    self._set_status("Failed to copy inspect report.", colour=_ERROR)

            ttk.Button(header, text="Copy Report", command=_copy_report).pack(side=tk.RIGHT)

            body = tk.Frame(popup, bg=_PANEL_BG)
            body.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

            text = tk.Text(
                body,
                wrap="word",
                bg=_LOG_BG,
                fg=_TEXT,
                relief="flat",
                borderwidth=0,
                font=_FONT_SMALL,
            )
            scroll = ttk.Scrollbar(body, orient="vertical", command=text.yview)
            text.configure(yscrollcommand=scroll.set)
            text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            scroll.pack(side=tk.RIGHT, fill=tk.Y)

            text.insert("1.0", details)
            text.configure(state=tk.DISABLED)

            # Force visibility above the main window on platforms where transient windows
            # can appear behind or de-focused.
            popup.deiconify()
            popup.lift()
            popup.attributes("-topmost", True)
            popup.after(150, lambda: popup.attributes("-topmost", False))
            popup.focus_force()
        except Exception as exc:
            self._set_status("Inspect report popup failed; showed fallback dialog.", colour=_ERROR)
            self._log(f"Inspect popup error: {exc}", level="ERROR")
            messagebox.showinfo(title, details)

    def _close_inspect_popup(self) -> None:
        if self._inspect_popup is None:
            return
        if self._inspect_popup.winfo_exists():
            self._inspect_popup.destroy()
        self._inspect_popup = None

    def _detect_rc2(self) -> None:
        self._log("RC-2 detection requested.")
        ok, message = self._vm.auto_detect_rc2_folder()
        if ok:
            self._rc2_entry.delete(0, tk.END)
            self._rc2_entry.insert(0, self._vm.rc2_folder)
            self._set_status("RC-2 access path detected.", colour=_SUCCESS)
            self._log(message, level="OK")
            self._refresh()
            return

        self._set_status("✘  RC-2 not detected.", colour=_ERROR)
        self._log(message, level="ERROR")

    def _clear_preview_cache(self) -> None:
        if self._refresh_active or self._copy_in_progress or self._delete_in_progress:
            self._set_status("Wait for current operation to finish before clearing preview cache.", colour=_TEXT_DIM)
            self._log("Clear preview cache blocked: operation already in progress.", level="WARN")
            return

        self._log("Clear preview cache requested.", level="INFO")
        ok, message = self._vm.clear_all_preview_cache()
        if not ok:
            self._set_status("✘  Clear preview cache failed.", colour=_ERROR)
            self._log(message.replace("\n", " | "), level="ERROR")
            return

        self._set_status("Preview cache cleared. Refreshing...", colour=_SUCCESS)
        self._log(message, level="OK")
        self._refresh()

    # ------------------------------------------------------------------
    # Tree population
    # ------------------------------------------------------------------
    def _refresh(self, *, renew_rc2_session: bool = False) -> None:
        if self._busy:
            self._refresh_pending = True
            self._refresh_session_pending |= renew_rc2_session
            return

        renew_rc2_session |= self._refresh_session_pending
        self._refresh_session_pending = False
        self._cancel_rc2_background_retry(reset_attempts=False)
        self._cancel_preview_background_retry(reset_attempts=True)
        self._flush_path_entries()

        self._refresh_serial += 1
        serial = self._refresh_serial
        self._refresh_active = True
        self._refresh_pc_loaded = False
        self._refresh_rc_loaded = False
        self._refresh_error_seen = False
        self._set_busy(True, "Please wait initializing...")
        self._set_status("Please wait initializing...")
        self._log("Initializing mission and file lists...", level="INFO")

        def _worker() -> None:
            started = time.monotonic()

            def _load_pc() -> None:
                try:
                    files = self._vm.load_pc_kmz_files()
                    pc_error = self._vm.consume_last_error()
                    self._refresh_queue.put(("pc", serial, files, pc_error, None))
                except Exception as exc:
                    self._refresh_queue.put(("error", serial, f"PC refresh failed: {exc}"))

            def _load_rc2() -> None:
                try:
                    missions, rc2_error, preview_data = self._load_rc2_payload(
                        renew_rc2_session=renew_rc2_session,
                    )
                    self._refresh_queue.put(("rc", serial, missions, rc2_error, preview_data))
                except Exception as exc:
                    self._refresh_queue.put(("error", serial, f"RC-2 refresh failed: {exc}"))

            pc_thread = threading.Thread(target=_load_pc, daemon=True)
            rc_thread = threading.Thread(target=_load_rc2, daemon=True)
            pc_thread.start()
            rc_thread.start()
            pc_thread.join()
            rc_thread.join()

            elapsed_ms = int((time.monotonic() - started) * 1000)
            self._refresh_queue.put(("done", serial, elapsed_ms))

        threading.Thread(target=_worker, daemon=True).start()
        self._root.after(50, self._drain_refresh_queue)

    def _load_rc2_payload(
        self,
        preview_copy_timeout_seconds: int | None = None,
        *,
        renew_rc2_session: bool = False,
    ) -> tuple[list[RC2Mission], str | None, dict[str, bytes | None]]:
        preview_started = time.monotonic()
        with self._rc2_scan_lock:
            if renew_rc2_session:
                self._vm.refresh_rc2_session()
            missions = self._vm.load_rc2_missions()
            rc2_error = self._vm.consume_last_error()

        preview_data: dict[str, bytes | None] = {}

        if missions:
            self._log("Loading RC-2 mission preview thumbnails (cache-first)...", level="DEBUG")
            resolve_started = time.monotonic()
            preview_paths = self._vm.get_all_mission_preview_paths(
                missions,
                copy_timeout_seconds=preview_copy_timeout_seconds,
                list_timeout_seconds=preview_copy_timeout_seconds,
                allow_live_fetch=False,
            )
            resolve_elapsed = int((time.monotonic() - resolve_started) * 1000)
            for mission in missions:
                path = preview_paths.get(mission.guid)
                data: bytes | None = None
                if path and os.path.isfile(path):
                    try:
                        with open(path, "rb") as fh:
                            data = fh.read()
                    except OSError:
                        data = None
                preview_data[mission.guid] = data

            loaded_previews = sum(1 for data in preview_data.values() if data)
            self._log(f"{loaded_previews} previews loaded", level="DEBUG")
            missing = len(missions) - loaded_previews
            if missing > 0:
                self._log(
                    f"Queued background preview fetch for {missing} mission(s).",
                    level="DEBUG",
                )
            read_elapsed = int((time.monotonic() - resolve_started) * 1000) - resolve_elapsed
            total_elapsed = int((time.monotonic() - preview_started) * 1000)
            self._log(
                f"Preview timing: resolve_paths={resolve_elapsed} ms | read_files={max(read_elapsed, 0)} ms | total={total_elapsed} ms",
                level="DEBUG",
            )

        return missions, rc2_error, preview_data

    def _start_background_preview_fetch(
        self,
        *,
        serial: int,
        missions: list[RC2Mission],
        preview_data: dict[str, bytes | None],
        attempt: int = 1,
    ) -> None:
        if self._preview_bg_in_progress:
            return
        if self._preview_pause_for_copy:
            return

        missing = [mission for mission in missions if not preview_data.get(mission.guid)]
        if not missing:
            return

        self._preview_bg_in_progress = True
        self._log("Preview image background loader is in progress...", level="INFO")
        self._log(
            f"Background preview fetch started for {len(missing)} mission(s) (attempt {attempt}).",
            level="DEBUG",
        )

        def _worker() -> None:
            started = time.monotonic()
            refreshed: dict[str, bytes | None] = {}
            worker_error: str | None = None
            paused = False
            try:
                total = len(missing)
                for index, mission in enumerate(missing, start=1):
                    if self._preview_pause_for_copy:
                        paused = True
                        break

                    self._log(
                        f"Background preview fetch step {index}/{total}: {mission.guid}",
                        level="DEBUG",
                    )
                    with self._rc2_scan_lock:
                        preview_paths = self._vm.get_all_mission_preview_paths(
                            [mission],
                            allow_live_fetch=True,
                        )

                    path = preview_paths.get(mission.guid)
                    data: bytes | None = None
                    if path and os.path.isfile(path):
                        try:
                            with open(path, "rb") as fh:
                                data = fh.read()
                        except OSError:
                            data = None
                    refreshed[mission.guid] = data
            except Exception as exc:
                worker_error = str(exc)
            finally:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                self._refresh_queue.put(("preview_bg", serial, refreshed, elapsed_ms, attempt, worker_error, paused))

        threading.Thread(target=_worker, daemon=True).start()
        self._root.after(50, self._drain_refresh_queue)

    def _schedule_preview_background_retry(
        self,
        *,
        serial: int,
        failed_guids: list[str],
        current_attempt: int,
        reason: str,
    ) -> None:
        if serial != self._refresh_serial:
            return
        if not failed_guids:
            return

        self._preview_retry_pending_guids.update(failed_guids)
        if self._preview_retry_after_id is not None:
            return

        next_attempt = current_attempt + 1
        # Keep retries alive but progressively back off to reduce MTP churn.
        delay_seconds = min(60, max(2, 5 * min(next_attempt, 6)))
        self._preview_retry_delay_ms = delay_seconds * 1000
        self._log(
            f"Background preview retry queued in {int(self._preview_retry_delay_ms / 1000)}s for "
            f"{len(self._preview_retry_pending_guids)} mission(s) (attempt {next_attempt}, {reason}).",
            level="DEBUG",
        )
        self._preview_retry_after_id = self._root.after(
            self._preview_retry_delay_ms,
            lambda s=serial, a=next_attempt: self._run_scheduled_preview_retry(s, a),
        )

    def _cancel_preview_background_retry(self, reset_attempts: bool) -> None:
        if self._preview_retry_after_id is not None:
            try:
                self._root.after_cancel(self._preview_retry_after_id)
            except tk.TclError:
                pass
            self._preview_retry_after_id = None

        if reset_attempts:
            self._preview_retry_attempt = 0
            self._preview_retry_pending_guids.clear()

    def _run_scheduled_preview_retry(self, serial: int, attempt: int) -> None:
        self._preview_retry_after_id = None
        if serial != self._refresh_serial:
            return

        now = time.monotonic()
        if now < self._preview_settle_until:
            pending = list(self._preview_retry_pending_guids)
            if pending:
                remaining_ms = int(max(500, (self._preview_settle_until - now) * 1000))
                self._log(
                    f"Background preview retry delayed {int(remaining_ms / 1000)}s for post-write settle.",
                    level="DEBUG",
                )
                self._preview_retry_after_id = self._root.after(
                    remaining_ms,
                    lambda s=serial, a=attempt: self._run_scheduled_preview_retry(s, a),
                )
            return

        if self._preview_pause_for_copy:
            self._schedule_preview_background_retry(
                serial=serial,
                failed_guids=list(self._preview_retry_pending_guids),
                current_attempt=attempt - 1,
                reason="copy activity",
            )
            return

        if not self._rc2_connected:
            self._schedule_preview_background_retry(
                serial=serial,
                failed_guids=list(self._preview_retry_pending_guids),
                current_attempt=attempt - 1,
                reason="RC-2 unavailable",
            )
            return

        if self._refresh_active or self._busy or self._copy_in_progress or self._delete_in_progress or self._inspect_in_progress:
            # Keep retrying in the background, but avoid fighting active UI work.
            self._schedule_preview_background_retry(
                serial=serial,
                failed_guids=list(self._preview_retry_pending_guids),
                current_attempt=attempt - 1,
                reason="UI busy",
            )
            return

        retry_guids = set(self._preview_retry_pending_guids)
        if not retry_guids:
            return

        retry_missions = [m for m in self._last_rc2_missions if m.guid in retry_guids]
        if not retry_missions:
            self._preview_retry_pending_guids.clear()
            return

        self._preview_retry_attempt = max(self._preview_retry_attempt, attempt)
        self._preview_retry_pending_guids.clear()
        self._start_background_preview_fetch(
            serial=serial,
            missions=retry_missions,
            preview_data=self._last_preview_data,
            attempt=attempt,
        )

    def _schedule_rc2_background_retry(self, reason: str) -> None:
        if self._rc2_retry_after_id is not None:
            return

        self._rc2_retry_delay_ms = self._vm.get_rc2_refresh_retry_interval_seconds() * 1000

        self._log(
            f"RC-2 list refresh restart queued in {int(self._rc2_retry_delay_ms / 1000)}s ({reason}).",
            level="INFO",
        )
        self._rc2_retry_after_id = self._root.after(self._rc2_retry_delay_ms, self._start_rc2_background_retry)

    def _cancel_rc2_background_retry(self, reset_attempts: bool) -> None:
        if self._rc2_retry_after_id is not None:
            try:
                self._root.after_cancel(self._rc2_retry_after_id)
            except tk.TclError:
                pass
            self._rc2_retry_after_id = None

        if reset_attempts:
            self._rc2_retry_attempt = 0

    def _start_rc2_background_retry(self) -> None:
        self._rc2_retry_after_id = None
        if self._refresh_active or self._busy or self._copy_in_progress or self._delete_in_progress or self._inspect_in_progress:
            self._schedule_rc2_background_retry("UI busy")
            return

        if self._rc2_retry_in_progress:
            return

        self._rc2_retry_in_progress = True
        self._rc2_retry_attempt += 1
        attempt = self._rc2_retry_attempt
        self._log(f"RC-2 list refresh restart #{attempt} started in background.", level="INFO")

        def _worker() -> None:
            started = time.monotonic()
            try:
                missions, rc2_error, preview_data = self._load_rc2_payload()
            except Exception as exc:
                missions, rc2_error, preview_data = [], f"RC-2 background refresh failed: {exc}", {}
            elapsed_ms = int((time.monotonic() - started) * 1000)
            self._refresh_queue.put(("rc_retry", attempt, missions, rc2_error, preview_data, elapsed_ms))

        threading.Thread(target=_worker, daemon=True).start()
        self._root.after(50, self._drain_refresh_queue)

    def _drain_refresh_queue(self) -> None:
        had_items = False
        while True:
            try:
                payload = self._refresh_queue.get_nowait()
            except queue.Empty:
                break
            had_items = True

            kind = payload[0]
            if kind == "preview_bg":
                self._preview_bg_in_progress = False
                serial = payload[1]
                if serial != self._refresh_serial:
                    continue

                refreshed, elapsed_ms, attempt, worker_error = payload[2], payload[3], payload[4], payload[5]
                paused = bool(payload[6]) if len(payload) > 6 else False
                updated = 0
                failed_guids: list[str] = []
                for guid, data in refreshed.items():
                    if data:
                        self._last_preview_data[guid] = data
                        updated += 1
                    else:
                        failed_guids.append(guid)

                if updated > 0:
                    self._render_rc2_tree()
                    selected = self._selected_mission()
                    if selected is not None:
                        self._set_large_preview(selected)
                if worker_error:
                    self._log(f"Background preview fetch failed: {worker_error}", level="ERROR")

                self._log(
                    f"Background previews loaded: {updated}/{len(refreshed)} in {elapsed_ms} ms (attempt {attempt})",
                    level="DEBUG",
                )

                if paused:
                    self._log(
                        "Background preview fetch paused for copy activity.",
                        level="DEBUG",
                    )
                    continue

                if refreshed and failed_guids:
                    self._log(
                        f"Background preview fetch still missing {len(failed_guids)} mission(s); keeping retry loop active.",
                        level="WARN",
                    )
                    self._schedule_preview_background_retry(
                        serial=serial,
                        failed_guids=failed_guids,
                        current_attempt=attempt,
                        reason="previews still missing",
                    )
                elif refreshed:
                    self._cancel_preview_background_retry(reset_attempts=True)
                continue

            if kind == "rc_retry":
                _attempt, missions, rc2_error, preview_data, elapsed_ms = payload[1], payload[2], payload[3], payload[4], payload[5]
                self._rc2_retry_in_progress = False
                self._populate_rc2_tree(missions, rc2_error, preview_data)
                if not rc2_error:
                    self._start_background_preview_fetch(
                        serial=self._refresh_serial,
                        missions=missions,
                        preview_data=preview_data,
                    )
                self._log(f"RC-2 background refresh time: {elapsed_ms} ms", level="DEBUG")

                if rc2_error:
                    self._schedule_rc2_background_retry("previous attempt failed")
                else:
                    # Retry succeeded, so treat probe state as connected to avoid
                    # an immediate duplicate refresh from the monitor transition.
                    self._rc2_last_probe_connected = True
                    self._cancel_rc2_background_retry(reset_attempts=True)
                    rerender = self._force_mapping_rerender_on_next_refresh_done
                    self._refresh_mapping(rerender_rc2=rerender)
                    self._force_mapping_rerender_on_next_refresh_done = False
                    self._update_connection_mode()
                    self._log("RC-2 list background refresh successful.", level="INFO")
                continue

            serial = payload[1]
            if serial != self._refresh_serial:
                continue

            if kind == "pc":
                files, pc_error = payload[2], payload[3]
                self._populate_pc_tree(files, pc_error)
                self._refresh_pc_loaded = True
                if not self._refresh_rc_loaded:
                    self._set_status("PC files loaded. Loading RC-2 missions...")
                continue

            if kind == "rc":
                missions, rc2_error, preview_data = payload[2], payload[3], payload[4]
                self._populate_rc2_tree(missions, rc2_error, preview_data)
                if not rc2_error:
                    self._start_background_preview_fetch(
                        serial=serial,
                        missions=missions,
                        preview_data=preview_data,
                    )
                self._refresh_rc_loaded = True
                if rc2_error:
                    self._schedule_rc2_background_retry("initial/manual refresh failed")
                else:
                    # Manual/initial refresh succeeded with RC reachable.
                    self._rc2_last_probe_connected = True
                    self._cancel_rc2_background_retry(reset_attempts=True)
                    self._cancel_preview_background_retry(reset_attempts=True)
                if not self._refresh_pc_loaded:
                    self._set_status("RC-2 missions loaded. Loading PC files...")
                continue

            if kind == "error":
                worker_error = payload[2]
                self._refresh_active = False
                self._refresh_error_seen = True
                self._set_status("✘  Refresh failed.", colour=_ERROR)
                self._set_busy(False, "")
                self._log(f"Background refresh failed: {worker_error}", level="ERROR")
                continue

            if kind == "done":
                elapsed_ms = payload[2]
                self._refresh_active = False
                if not self._refresh_error_seen:
                    rerender = self._force_mapping_rerender_on_next_refresh_done
                    self._refresh_mapping(rerender_rc2=rerender)
                    self._force_mapping_rerender_on_next_refresh_done = False
                    self._update_connection_mode()
                    self._set_status("Ready.")
                    self._set_busy(False, "")
                    self._log(f"Refresh time: {elapsed_ms} ms", level="DEBUG")
                    self._log("Lists refreshed.")

                if self._refresh_pending:
                    self._refresh_pending = False
                    self._root.after(10, self._refresh)

        if (self._refresh_active or self._rc2_retry_in_progress or self._preview_bg_in_progress) and not had_items:
            self._root.after(50, self._drain_refresh_queue)
            return

        if self._refresh_active or self._rc2_retry_in_progress or self._preview_bg_in_progress:
            self._root.after(50, self._drain_refresh_queue)

    def _pause_preview_background_for_copy(self) -> None:
        self._preview_pause_for_copy = True
        self._cancel_preview_background_retry(reset_attempts=False)
        self._log("Preview background fetch paused during copy activity.", level="DEBUG")

    def _resume_preview_background_after_copy(self) -> None:
        self._preview_pause_for_copy = False
        if self._refresh_active or self._copy_in_progress:
            return
        if not self._rc2_connected:
            return

        missing_missions = [
            mission
            for mission in self._last_rc2_missions
            if not self._last_preview_data.get(mission.guid)
        ]
        if not missing_missions:
            self._cancel_preview_background_retry(reset_attempts=True)
            return

        now = time.monotonic()
        if now < self._preview_settle_until:
            remaining_ms = int(max(500, (self._preview_settle_until - now) * 1000))
            self._preview_retry_pending_guids.update(m.guid for m in missing_missions)
            self._log(
                f"Preview resume delayed {int(remaining_ms / 1000)}s for post-write settle.",
                level="DEBUG",
            )
            if self._preview_retry_after_id is None:
                next_attempt = max(1, self._preview_retry_attempt + 1)
                self._preview_retry_after_id = self._root.after(
                    remaining_ms,
                    lambda s=self._refresh_serial, a=next_attempt: self._run_scheduled_preview_retry(s, a),
                )
            return

        self._log(
            f"Resuming background preview fetch after copy for {len(missing_missions)} mission(s).",
            level="DEBUG",
        )
        self._start_background_preview_fetch(
            serial=self._refresh_serial,
            missions=missing_missions,
            preview_data=self._last_preview_data,
            attempt=max(1, self._preview_retry_attempt + 1),
        )

    def _start_copy_progress(self, operation: str) -> None:
        self._stop_copy_progress()
        self._copy_progress_operation = operation
        self._copy_progress_started_at = time.monotonic()

        def _tick() -> None:
            self._copy_progress_after_id = None
            if not self._copy_in_progress:
                return
            elapsed = int(max(0.0, time.monotonic() - self._copy_progress_started_at))
            self._log(f"{self._copy_progress_operation} in progress... {elapsed}s elapsed", level="DEBUG")
            self._copy_progress_after_id = self._root.after(10000, _tick)

        self._copy_progress_after_id = self._root.after(10000, _tick)

    def _stop_copy_progress(self) -> None:
        if self._copy_progress_after_id is not None:
            try:
                self._root.after_cancel(self._copy_progress_after_id)
            except tk.TclError:
                pass
            self._copy_progress_after_id = None
        self._clear_log_overwrite("copy_progress")
        self._copy_progress_started_at = 0.0
        self._copy_progress_operation = ""

    def _populate_rc2_tree(
        self,
        missions: list[RC2Mission],
        last_error: str | None,
        preview_data: dict[str, bytes | None],
    ) -> None:
        deduped_missions: list[RC2Mission] = []
        by_guid: dict[str, RC2Mission] = {}
        duplicate_guids: list[str] = []

        for mission in missions:
            guid = (mission.guid or "").strip()
            if not guid:
                continue

            key = guid.lower()
            existing = by_guid.get(key)
            if existing is None:
                by_guid[key] = mission
                deduped_missions.append(mission)
                continue

            if guid not in duplicate_guids:
                duplicate_guids.append(guid)

            has_kmz = bool((mission.kmz_name or "").strip())
            existing_has_kmz = bool((existing.kmz_name or "").strip())
            if has_kmz and not existing_has_kmz:
                by_guid[key] = mission
                for idx, current in enumerate(deduped_missions):
                    if (current.guid or "").strip().lower() == key:
                        deduped_missions[idx] = mission
                        break

        missions = deduped_missions
        current_guids = {m.guid for m in missions}
        is_success = not bool(last_error)
        now = time.monotonic()

        if not self._rc2_guid_baseline_initialized:
            # Startup baseline should be established only from a successful RC
            # load; transient startup failures/empty-error snapshots must not
            # cause the next successful load to mark everything as new.
            self._new_guids_in_latest_refresh = set()
            if is_success:
                self._previous_refresh_guids = current_guids
                self._rc2_guid_baseline_initialized = True
        elif is_success:
            detected_new_guids = current_guids - self._previous_refresh_guids
            same_guid_set = current_guids == self._previous_refresh_guids
            if detected_new_guids:
                self._new_guids_in_latest_refresh = detected_new_guids
                # Keep highlight briefly so immediate duplicate refresh cycles
                # (same GUID set, same data) do not clear it before the user sees it.
                self._new_guid_highlight_expires_at = now + 20.0
            elif (
                same_guid_set
                and self._new_guids_in_latest_refresh
                and now < self._new_guid_highlight_expires_at
            ):
                # Preserve current highlight set for a short hold window.
                pass
            else:
                self._new_guids_in_latest_refresh = set()
            self._previous_refresh_guids = current_guids
        else:
            # Do not mutate baseline/new markers on failed loads.
            self._new_guids_in_latest_refresh = set()

        self._last_rc2_missions = list(missions)
        self._last_preview_data = dict(preview_data)
        self._render_rc2_tree()

        if duplicate_guids:
            joined = ", ".join(sorted(duplicate_guids))
            self._log(
                f"Duplicate RC-2 slot rows collapsed during refresh: {joined}",
                level="WARN",
            )

        count = len(missions)
        active_filter = self._rc2_filter_var.get().strip()
        if active_filter:
            shown = len(self._rc2_tree.get_children())
            self._set_status(f"Showing {shown} of {count} missions on RC-2.")
        else:
            self._set_status(f"{count} mission{'s' if count != 1 else ''} found on RC-2.")
        self._log(f"RC-2 missions loaded: {count}")
        if last_error:
            self._log(self._compact_error_message(last_error), level="ERROR")

    @staticmethod
    def _compact_error_message(message: str) -> str:
        """Return the first useful line to avoid noisy traceback blocks in the UI log."""
        text = (message or "").strip()
        if not text:
            return "Unknown error"

        first_line = text.splitlines()[0].strip()
        if first_line:
            return first_line
        return text

    def _render_rc2_tree(self) -> None:
        for row in self._rc2_tree.get_children():
            self._rc2_tree.delete(row)
        self._missions_by_guid = {}
        self._mission_preview_images = {}
        self._set_large_preview(None)
        filter_text = self._rc2_filter_var.get().strip().lower()
        dummy_slot_guid = self._vm.get_dummy_slot_guid().strip()

        sorted_missions = sorted(
            self._last_rc2_missions,
            key=self._mission_sort_key,
            reverse=True,
        )

        for m in sorted_missions:
            source_kmz = self._mapped_source_kmz_for_guid(m.guid)
            if filter_text:
                haystack = f"{m.guid} {m.display_kmz_name} {m.display_last_modified} {source_kmz}".lower()
                if filter_text not in haystack:
                    continue

            self._missions_by_guid[m.guid] = m
            tags: list[str] = []
            if m.is_empty:
                tags.append("empty")
            if dummy_slot_guid and m.guid == dummy_slot_guid:
                tags.append("dummy_slot")
            if m.guid in self._new_guids_in_latest_refresh:
                # Keep this tag last so green highlight wins over other row tags.
                tags.append("new_mission")
            preview_image = self._preview_image_for_mission(m.guid, self._last_preview_data.get(m.guid))
            timestamp_display = m.display_last_modified
            if source_kmz:
                timestamp_display = f"{timestamp_display}   |   {source_kmz}"
            slot_display = f"{m.display_kmz_name}\n{m.guid}\n{timestamp_display}"
            self._rc2_tree.insert("", tk.END,
                                  iid=m.guid,
                                  image=preview_image,
                                  values=(slot_display,),
                                  tags=tuple(tags))

    def _mapped_source_kmz_for_guid(self, guid: str) -> str:
        target = (guid or "").strip().lower()
        if not target:
            return ""

        for row in self._mapping_rows:
            mapped_guid = str(row.get("target_mission_guid") or "").strip().lower()
            if mapped_guid == target:
                return str(row.get("source_filename") or "").strip()
        return ""

    @staticmethod
    def _mission_sort_key(mission: RC2Mission) -> tuple[int, datetime]:
        raw = (mission.last_modified or "").strip()
        if not raw:
            return (0, datetime.min)

        try:
            parsed = datetime.strptime(raw, "%d/%m/%Y %H:%M:%S")
        except ValueError:
            return (0, datetime.min)

        return (1, parsed)

    def _populate_pc_tree(self, files: list[KMZFile], last_error: str | None) -> None:
        for row in self._pc_tree.get_children():
            self._pc_tree.delete(row)
        self._pc_files_by_item = {}

        # Build folder hierarchy from relative file paths.
        folders: dict[str, str] = {}
        for f in files:
            parts = [part for part in f.filename.replace("\\", "/").split("/") if part]
            if not parts:
                continue

            parent_path = ""
            parent_id = ""
            for folder_name in parts[:-1]:
                parent_path = f"{parent_path}/{folder_name}" if parent_path else folder_name
                folder_id = folders.get(parent_path)
                if folder_id is None:
                    folder_id = self._pc_tree.insert(
                        parent_id if parent_id else "",
                        tk.END,
                        text=folder_name,
                        open=True,
                    )
                    folders[parent_path] = folder_id
                parent_id = folder_id

            kmz_name = parts[-1]
            if parent_id:
                # File inside a subfolder — show name in the filename column.
                item_id = self._pc_tree.insert(
                    parent_id,
                    tk.END,
                    values=(kmz_name, f.last_written),
                    tags=("file",),
                )
            else:
                # Root-level file — show name in the tree (#0) column so it
                # aligns visually with top-level folder nodes.
                item_id = self._pc_tree.insert(
                    "",
                    tk.END,
                    text=kmz_name,
                    values=("", f.last_written),
                    tags=("file",),
                )
            self._pc_files_by_item[item_id] = f
        self._log(f"PC KMZ files loaded: {len(files)}")
        if last_error:
            self._log(last_error, level="ERROR")

    def _refresh_mapping(self, rerender_rc2: bool = True) -> None:
        rows, updated_at, note = self._vm.get_copy_mapping_summary()
        mapping_changed = rows != self._mapping_rows
        self._mapping_rows = rows
        self._mapping_updated_var.set(f"Updated: {updated_at or 'n/a'}")
        self._mapping_note_var.set(note)

        for row_id in self._mapping_tree.get_children():
            self._mapping_tree.delete(row_id)

        for row in rows:
            self._mapping_tree.insert(
                "",
                tk.END,
                values=(
                    row.get("source_filename", ""),
                    row.get("target_mission_guid", ""),
                    row.get("target_kmz_filename", ""),
                    row.get("connection_mode", ""),
                    row.get("copied_at", ""),
                ),
            )

        if rerender_rc2 and mapping_changed and self._last_rc2_missions:
            self._render_rc2_tree()

    def _can_run_rc2_file_operation(self, operation: str) -> bool:
        mode = self._vm.get_rc2_connection_mode()
        if mode == "MTP" and not self._rc2_connected:
            self._set_status("RC-2 not connected. Reconnect and refresh before retrying.", colour=_ERROR)
            self._log(
                f"{operation.capitalize()} blocked: RC-2 MTP path is currently unavailable. Reconnect and wait for list refresh.",
                level="WARN",
            )

            # Auto-refresh so the UI can recover quickly after reconnect without
            # requiring the user to press Refresh manually.
            if self._busy or self._refresh_active:
                self._refresh_pending = True
            else:
                self._log("Attempting automatic refresh after blocked operation.", level="INFO")
                self._refresh()
            return False
        return True

    # ------------------------------------------------------------------
    # Selection helpers — return model objects
    # ------------------------------------------------------------------
    def _selected_mission(self) -> RC2Mission | None:
        sel = self._rc2_tree.selection()
        if not sel:
            return None
        guid = str(sel[0])
        return self._missions_by_guid.get(guid)

    def _on_rc2_selection_changed(self, _event=None) -> None:
        mission = self._selected_mission()
        if mission is None:
            self._set_large_preview(None)
            return
        self._set_large_preview(mission)

    def _selected_kmz(self) -> KMZFile | None:
        sel = self._pc_tree.selection()
        if not sel:
            return None
        item_id = sel[0]
        mapped = self._pc_files_by_item.get(item_id)
        if mapped is not None:
            return mapped

        item = self._pc_tree.item(item_id)
        values = item.get("values", ())

        # Only allow selection of file nodes (which have values)
        if not values:
            return None

        filename = values[0]
        full_path = os.path.join(self._vm.pc_folder, filename)
        return KMZFile(filename=filename, full_path=full_path)

    def _find_pc_dummy_kmz_file(self) -> KMZFile | None:
        for kmz_file in self._pc_files_by_item.values():
            normalized = kmz_file.filename.replace("\\", "/")
            if normalized.lower().endswith("/dummy.kmz") or normalized.lower() == "dummy.kmz":
                return kmz_file
        return None

    def _resolve_dummy_mission(self) -> RC2Mission | None:
        saved_guid = self._vm.get_dummy_slot_guid().strip()
        if saved_guid:
            mission = self._missions_by_guid.get(saved_guid)
            if mission is not None:
                return mission

            # Do not fabricate mission objects from stale/non-slot saved values.
            if not _GUID_RE.fullmatch(saved_guid):
                return None
            return None

        return self._selected_mission()

    # ------------------------------------------------------------------
    # Status bar
    # ------------------------------------------------------------------
    def _set_status(self, text: str, colour: str = _TEXT_DIM) -> None:
        self._status_var.set(text)
        self._status_label.configure(fg=colour)

    def _update_connection_mode(self, rc2_connected: bool | None = None) -> None:
        if rc2_connected is not None:
            self._rc2_connected = rc2_connected

        mode = self._vm.get_rc2_connection_mode()
        colours = {
            "MTP": (_MODE_BG, _MODE_FG),
            "Filesystem": ("#ecfdf5", "#166534"),
            "Unavailable": ("#fef2f2", "#b91c1c"),
            "Not Set": ("#f3f4f6", _TEXT_DIM),
        }
        bg, fg = colours.get(mode, ("#f3f4f6", _TEXT_DIM))
        mode_text = mode
        if mode == "MTP" and self._rc2_connected:
            bg, fg = ("#15803d", "#ffffff")
        elif mode == "MTP":
            mode_text = "Not Connected"

        self._mode_var.set(f"Mode: {mode_text}")
        self._mode_label.configure(bg=bg, fg=fg)

    def _set_busy(self, busy: bool, message: str) -> None:
        self._busy = busy
        self._busy_var.set(message if busy else "")
        if busy:
            self._show_busy_popup(message)
        else:
            self._hide_busy_popup()

    def _show_busy_popup(self, message: str) -> None:
        popup = self._busy_popup
        if popup is not None and popup.winfo_exists():
            if self._busy_popup_message_var is not None:
                self._busy_popup_message_var.set(message or "Working...")
            popup.deiconify()
            popup.lift()
            return

        popup = tk.Toplevel(self._root)
        self._busy_popup = popup
        popup.title("Progress")
        popup.configure(bg=_PANEL_BG)
        popup.resizable(False, False)
        popup.transient(self._root)
        popup.protocol("WM_DELETE_WINDOW", lambda: None)

        frame = tk.Frame(popup, bg=_PANEL_BG)
        frame.pack(fill=tk.BOTH, expand=True, padx=14, pady=12)

        self._busy_popup_message_var = tk.StringVar(value=message or "Working...")
        tk.Label(
            frame,
            textvariable=self._busy_popup_message_var,
            bg=_PANEL_BG,
            fg=_TEXT,
            font=_FONT_BODY,
            anchor=tk.W,
            justify=tk.LEFT,
            width=38,
        ).pack(fill=tk.X, pady=(0, 10))

        progress = ttk.Progressbar(frame, mode="indeterminate", length=320)
        progress.pack(fill=tk.X)
        progress.start(12)
        self._busy_popup_progress = progress

        popup.update_idletasks()
        root_x = self._root.winfo_rootx()
        root_y = self._root.winfo_rooty()
        root_w = self._root.winfo_width()
        root_h = self._root.winfo_height()
        popup_w = popup.winfo_width()
        popup_h = popup.winfo_height()
        x = root_x + max((root_w - popup_w) // 2, 0)
        y = root_y + max((root_h - popup_h) // 2, 0)
        popup.geometry(f"+{x}+{y}")
        popup.lift()

    def _hide_busy_popup(self) -> None:
        progress = self._busy_popup_progress
        if progress is not None:
            try:
                progress.stop()
            except tk.TclError:
                pass

        popup = self._busy_popup
        if popup is not None and popup.winfo_exists():
            try:
                popup.grab_release()
            except tk.TclError:
                pass
            popup.destroy()

        self._busy_popup = None
        self._busy_popup_message_var = None
        self._busy_popup_progress = None

    def _preview_image_for_mission(self, guid: str, image_data: bytes | None) -> tk.PhotoImage:
        if not image_data:
            return self._preview_placeholder_image()

        # Tk PhotoImage can fail for JPEG depending on Tcl/Tk build; Pillow
        # gives consistent decoding for RC-2 preview images.
        if Image is not None and ImageTk is not None:
            try:
                with Image.open(io.BytesIO(image_data)) as opened:
                    rendered = opened.convert("RGB")
                    rendered.thumbnail((80, 60))
                    image = ImageTk.PhotoImage(rendered)
                self._mission_preview_images[guid] = image
                return image
            except Exception as e:
                self._log(f"Failed to decode preview bytes for {guid}: {e}", level="ERROR")
                return self._preview_placeholder_image()

        return self._preview_placeholder_image()

    def _preview_placeholder_image(self) -> tk.PhotoImage:
        if self._preview_placeholder is None:
            image = tk.PhotoImage(width=80, height=60)
            image.put("#e5e7eb", to=(0, 0, 80, 60))
            image.put("#cbd5e1", to=(0, 0, 80, 1))
            image.put("#cbd5e1", to=(0, 59, 80, 60))
            image.put("#cbd5e1", to=(0, 0, 1, 60))
            image.put("#cbd5e1", to=(79, 0, 80, 60))
            self._preview_placeholder = image
        return self._preview_placeholder

    def _preview_large_placeholder_image(self) -> tk.PhotoImage:
        if self._preview_large_placeholder is None:
            image = tk.PhotoImage(width=400, height=340)
            image.put("#e5e7eb", to=(0, 0, 400, 340))
            image.put("#cbd5e1", to=(0, 0, 400, 2))
            image.put("#cbd5e1", to=(0, 338, 400, 340))
            image.put("#cbd5e1", to=(0, 0, 2, 340))
            image.put("#cbd5e1", to=(398, 0, 400, 340))
            self._preview_large_placeholder = image
        return self._preview_large_placeholder

    def _on_preview_double_click(self, _event=None) -> None:
        guid = (self._selected_preview_guid or "").strip()
        if not guid:
            self._set_status("Select an RC mission first.", colour=_TEXT_DIM)
            return

        image_data = self._last_preview_data.get(guid)
        if not image_data:
            self._set_status("No preview image available for this mission.", colour=_TEXT_DIM)
            return

        if self._preview_popup is not None and self._preview_popup.winfo_exists():
            self._preview_popup.deiconify()
            self._preview_popup.lift()
            self._preview_popup.focus_force()
            self._refresh_preview_popup_image()
            return

        popup = tk.Toplevel(self._root)
        self._preview_popup = popup
        popup.title(f"Mission Preview - {guid}")
        popup.configure(bg="#111827")
        popup.minsize(900, 640)

        screen_w = self._root.winfo_screenwidth()
        screen_h = self._root.winfo_screenheight()
        popup_w = min(1200, max(screen_w - 80, 900))
        popup_h = min(860, max(screen_h - 80, 640))

        # Keep popup vertically centered but shifted right so the RC list stays visible.
        centered_x = (screen_w - popup_w) // 2
        x = centered_x + int(screen_w * 0.12)
        y = max((screen_h - popup_h) // 2, 0)
        x = max(0, min(x, screen_w - popup_w))

        popup.geometry(f"{popup_w}x{popup_h}+{x}+{y}")
        popup.transient(self._root)

        self._preview_popup_label = tk.Label(
            popup,
            bg="#111827",
            image=self._preview_large_placeholder_image(),
            borderwidth=0,
            relief="flat",
        )
        self._preview_popup_label.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)

        popup.bind("<Configure>", self._on_preview_popup_configure)
        popup.bind("<Escape>", lambda _e: self._close_preview_popup())
        popup.protocol("WM_DELETE_WINDOW", self._close_preview_popup)

        self._refresh_preview_popup_image()

    def _on_preview_popup_configure(self, _event=None) -> None:
        if self._preview_popup is None or not self._preview_popup.winfo_exists():
            return

        if self._preview_popup_resize_after_id is not None:
            try:
                self._preview_popup.after_cancel(self._preview_popup_resize_after_id)
            except tk.TclError:
                pass
        self._preview_popup_resize_after_id = self._preview_popup.after(120, self._refresh_preview_popup_image)

    def _close_preview_popup(self) -> None:
        if self._preview_popup is not None and self._preview_popup.winfo_exists():
            self._preview_popup.destroy()
        self._preview_popup = None
        self._preview_popup_label = None
        self._preview_popup_image = None
        self._preview_popup_resize_after_id = None

    def _refresh_preview_popup_image(self) -> None:
        if self._preview_popup is None or not self._preview_popup.winfo_exists():
            return
        if self._preview_popup_label is None or not self._preview_popup_label.winfo_exists():
            return

        guid = (self._selected_preview_guid or "").strip()
        if not guid:
            self._preview_popup_label.configure(image=self._preview_large_placeholder_image())
            return

        self._preview_popup.title(f"Mission Preview - {guid}")
        image_data = self._last_preview_data.get(guid)
        if not image_data or Image is None or ImageTk is None:
            self._preview_popup_label.configure(image=self._preview_large_placeholder_image())
            return

        try:
            with Image.open(io.BytesIO(image_data)) as opened:
                rendered = opened.convert("RGB")
                target_w = max(self._preview_popup_label.winfo_width() - 2, 1)
                target_h = max(self._preview_popup_label.winfo_height() - 2, 1)
                if target_w <= 1 or target_h <= 1:
                    target_w, target_h = 1200, 860
                resample_filter = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
                fitted = rendered.resize((target_w, target_h), resample=resample_filter)
                self._preview_popup_image = ImageTk.PhotoImage(fitted)
            self._preview_popup_label.configure(image=self._preview_popup_image)
        except Exception:
            self._preview_popup_image = None
            self._preview_popup_label.configure(image=self._preview_large_placeholder_image())

    def _set_large_preview(self, mission: RC2Mission | None) -> None:
        if mission is None:
            self._selected_preview_guid = None
            self._selected_preview_image = None
            self._selected_preview_label.configure(image=self._preview_large_placeholder_image())
            self._refresh_preview_popup_image()
            return

        self._selected_preview_guid = mission.guid
        image_data = self._last_preview_data.get(mission.guid)
        if image_data and Image is not None and ImageTk is not None:
            try:
                with Image.open(io.BytesIO(image_data)) as opened:
                    rendered = opened.convert("RGB")
                    target_w = max(self._selected_preview_label.winfo_width() - 2, 1)
                    target_h = max(self._selected_preview_label.winfo_height() - 2, 1)
                    if target_w <= 1 or target_h <= 1:
                        target_w, target_h = 400, 340
                    resample_filter = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
                    fitted = rendered.resize((target_w, target_h), resample=resample_filter)
                    self._selected_preview_image = ImageTk.PhotoImage(fitted)
                self._selected_preview_label.configure(image=self._selected_preview_image)
            except Exception:
                self._selected_preview_image = None
                self._selected_preview_label.configure(image=self._preview_large_placeholder_image())
        else:
            self._selected_preview_image = None
            self._selected_preview_label.configure(image=self._preview_large_placeholder_image())

        self._refresh_preview_popup_image()

    @staticmethod
    def _log_mark_name(overwrite_key: str, suffix: str) -> str:
        safe = re.sub(r"[^0-9A-Za-z_]+", "_", overwrite_key or "")
        if not safe:
            safe = "key"
        return f"log_ow_{safe}_{suffix}"

    def _clear_log_overwrite(self, overwrite_key: str) -> None:
        marks = self._log_overwrite_marks.pop(overwrite_key, None)
        if not marks:
            return
        start_mark, end_mark = marks
        try:
            self._log_text.mark_unset(start_mark)
            self._log_text.mark_unset(end_mark)
        except Exception:
            pass

    def _log(self, message: str, level: str = "INFO", overwrite_key: str | None = None) -> None:
        if level == "ERROR":
            key = message.strip()
            now = time.monotonic()
            if key == self._last_error_log_key and (now - self._last_error_log_time) < 2.0:
                return
            self._last_error_log_key = key
            self._last_error_log_time = now

        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] [{level}] {message}\n"
        if overwrite_key:
            start_mark, end_mark = self._log_overwrite_marks.get(
                overwrite_key,
                (
                    self._log_mark_name(overwrite_key, "s"),
                    self._log_mark_name(overwrite_key, "e"),
                ),
            )
            if overwrite_key in self._log_overwrite_marks:
                try:
                    start_idx = self._log_text.index(start_mark)
                    end_idx = self._log_text.index(end_mark)
                    self._log_text.delete(start_idx, end_idx)
                    self._log_text.insert(start_idx, line)
                    new_end_idx = self._log_text.index(f"{start_idx}+{len(line)}c")
                    self._log_text.mark_set(start_mark, start_idx)
                    self._log_text.mark_set(end_mark, new_end_idx)
                except Exception:
                    self._log_text.insert(tk.END, line)
                    end_idx = self._log_text.index("end-1c")
                    start_idx = self._log_text.index(f"{end_idx}-{len(line)}c")
                    self._log_text.mark_set(start_mark, start_idx)
                    self._log_text.mark_set(end_mark, end_idx)
                self._log_overwrite_marks[overwrite_key] = (start_mark, end_mark)
            else:
                self._log_text.insert(tk.END, line)
                end_idx = self._log_text.index("end-1c")
                start_idx = self._log_text.index(f"{end_idx}-{len(line)}c")
                self._log_text.mark_set(start_mark, start_idx)
                self._log_text.mark_set(end_mark, end_idx)
                self._log_overwrite_marks[overwrite_key] = (start_mark, end_mark)
        else:
            self._log_text.insert(tk.END, line)
        self._log_text.yview_moveto(1.0)
        self._log_text.see(tk.END)

    def _clear_log(self) -> None:
        self._log_text.delete("1.0", tk.END)
        self._log_overwrite_marks.clear()
        self._log("Button clicked: Clear Log", level="INFO")
        self._log("Log cleared.")

    def _focus_log(self, _event) -> None:
        self._log_text.focus_set()

    def _select_all_log(self, _event):
        self._log_text.tag_add(tk.SEL, "1.0", tk.END)
        self._log_text.mark_set(tk.INSERT, "1.0")
        self._log_text.see(tk.INSERT)
        return "break"

    def _copy_selected_log(self, _event):
        try:
            selected = self._log_text.get(tk.SEL_FIRST, tk.SEL_LAST)
        except tk.TclError:
            self._set_status("No log selection to copy.", colour=_TEXT_DIM)
            return "break"

        self._root.clipboard_clear()
        self._root.clipboard_append(selected)
        self._root.update()
        self._set_status("Selected log copied to clipboard.", colour=_SUCCESS)
        self._log("Selected log copied to clipboard.", level="OK")
        return "break"

    def _copy_log_to_clipboard(self) -> None:
        try:
            content = self._log_text.get("1.0", tk.END).strip()
        except Exception as exc:
            self._set_status("Failed to read log text.", colour=_ERROR)
            self._log(f"Copy log failed: {exc}", level="ERROR")
            return

        if not content:
            self._set_status("Log is empty. Nothing to copy.", colour=_TEXT_DIM)
            return

        try:
            self._root.clipboard_clear()
            self._root.clipboard_append(content)
            self._root.update()
        except Exception as exc:
            self._set_status("Failed to copy log to clipboard.", colour=_ERROR)
            self._log(f"Copy log failed: {exc}", level="ERROR")
            return

        self._set_status("Full log copied to clipboard.", colour=_SUCCESS)
        self._log("Full log copied to clipboard.", level="OK")

    def _save_log_to_file(self) -> None:
        try:
            content = self._log_text.get("1.0", tk.END).rstrip()
        except Exception as exc:
            self._set_status("Failed to read log text.", colour=_ERROR)
            self._log(f"Save log failed: {exc}", level="ERROR")
            return

        if not content:
            self._set_status("Log is empty. Nothing to save.", colour=_TEXT_DIM)
            return

        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        default_name = f"djirc2kmzsync-log-{timestamp}.txt"
        path = filedialog.asksaveasfilename(
            title="Save Activity Log",
            defaultextension=".txt",
            initialfile=default_name,
            filetypes=[("Text Files", "*.txt"), ("All Files", "*.*")],
        )
        if not path:
            return

        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)
                fh.write("\n")
        except OSError as exc:
            self._set_status("Failed to save log file.", colour=_ERROR)
            self._log(f"Save log failed: {exc}", level="ERROR")
            return

        self._set_status(f"Log saved to {path}", colour=_SUCCESS)
        self._log(f"Log saved: {path}", level="OK")

    def _handle_callback_exception(self, exc_type, exc_value, exc_tb) -> None:
        summary = f"Unhandled UI exception: {exc_value}"
        self._set_status("✘  Unhandled UI exception occurred.", colour=_ERROR)
        self._log(summary, level="ERROR")
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb)).strip()
        if tb_text:
            self._log(tb_text, level="ERROR")
