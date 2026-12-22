"""Native Windows desktop GUI (tkinter/ttk) for standalone ZCU FBL AutoTool.

Zero web/Node/AIDT dependencies. All user settings (ZCU type, CANFD default,
per-ZCU file slots, channel/bitrate, flash mode, ESK policy) are persisted
under FBL_AutoTool/data/config.json.
"""
from __future__ import annotations

import ctypes
import logging
import os
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk
from typing import Any, Dict, List, Optional

try:
    from .canoe_fbl_driver import (
        CanoeComNotRegisteredError,
        CanoeFblDriver,
        CanoeMultiInstanceConflictError,
        CanoeNotRunningError,
        _same_cfg_path,
    )
    from .config_store import (
        BUS_TYPE_MAP,
        FLASH_MODES,
        LOG_DIR,
        ZCU_PROFILES,
        ConfigStore,
    )
    from .gac_bin_parser import (
        ValidationResult,
        check_cross_1113_dev_requirement,
        infer_zcu_from_files,
        validate_flash_files,
    )
    from .orchestrator import FblOrchestrator, RunResult
    from .zcu_uds_client import list_vector_channels
except ImportError:
    from canoe_fbl_driver import (
        CanoeComNotRegisteredError,
        CanoeFblDriver,
        CanoeMultiInstanceConflictError,
        CanoeNotRunningError,
        _same_cfg_path,
    )
    from config_store import (
        BUS_TYPE_MAP,
        FLASH_MODES,
        LOG_DIR,
        ZCU_PROFILES,
        ConfigStore,
    )
    from gac_bin_parser import (
        ValidationResult,
        check_cross_1113_dev_requirement,
        infer_zcu_from_files,
        validate_flash_files,
    )
    from orchestrator import FblOrchestrator, RunResult
    from zcu_uds_client import list_vector_channels


ESK_POLICY_OPTIONS = [
    ("force", "强制执行（无论版本均刷前备份、刷后回写并回读校验，默认）"),
    ("skip", "跳过 ESK 读写（仅执行 FBL 刷写）"),
]


class FblAutoToolApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("ZCU FBL 一键刷写工具 v1.1（独立发布版）")

        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        win_w = max(840, min(940, sw - 40))
        win_h = max(540, min(600, sh - 80))
        pos_x = max(10, (sw - win_w) // 2)
        pos_y = max(10, min(32, (sh - win_h) // 4))
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
        self.root.minsize(800, 520)

        self.store = ConfigStore()
        self.cfg: Dict[str, Any] = self.store.load()
        self._ui_queue: queue.Queue = queue.Queue()
        self._cancel_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._running = False
        self._latest_report_html: str = ""
        self._latest_report_dir: str = ""
        self._channel_map: Dict[str, int] = {}
        self._esk_backups_cache: List[Dict[str, Any]] = []
        self._inline_editor: Optional[ttk.Entry] = None
        self._last_read_f195: str = ""

        self._setup_file_logger()
        self._setup_styles()
        self._build_ui()
        self._load_cfg_into_ui()
        self._refresh_channels()
        self._revalidate_files()
        self._refresh_esk_table()
        self._poll_ui_queue()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _setup_file_logger(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_file = LOG_DIR / f"fbl_tool_{time.strftime('%Y%m%d')}.log"
        self._logger = logging.getLogger("fbl_autotool")
        self._logger.setLevel(logging.INFO)
        if not self._logger.handlers:
            fh = logging.FileHandler(log_file, encoding="utf-8")
            fh.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
            self._logger.addHandler(fh)

    def _setup_styles(self) -> None:
        style = ttk.Style()
        for theme in ("vista", "xpnative", "clam"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break
        default_font = ("Microsoft YaHei UI", 9)
        self.root.option_add("*Font", default_font)
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 11, "bold"), foreground="#1B365D")
        style.configure("Sub.TLabel", font=("Microsoft YaHei UI", 8), foreground="#555555")
        style.configure("Pill.TLabel", font=("Microsoft YaHei UI", 8), foreground="#005A9E")
        style.configure("Accent.TButton", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("TLabelframe.Label", font=("Microsoft YaHei UI", 9, "bold"), foreground="#1B365D")
        style.configure("TNotebook.Tab", padding=(10, 4), font=("Microsoft YaHei UI", 9, "bold"))

    # ── UI Construction (Plan A: Compact 3-Tab Laptop Layout) ────────────

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=(8, 6, 8, 6))
        outer.pack(fill=tk.BOTH, expand=True)

        # Compact Top Header Bar
        hdr = ttk.Frame(outer)
        hdr.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(hdr, text="ZCU FBL 一键刷写工具", style="Title.TLabel").pack(side=tk.LEFT)
        ttk.Label(hdr, text="  (基于客户 CANoe FBL_onCAN V2.2.1)", style="Sub.TLabel").pack(side=tk.LEFT)
        ttk.Button(hdr, text="检测 CANoe", width=11, command=self._check_canoe_status).pack(side=tk.RIGHT)
        self.canoe_status_lbl = ttk.Label(hdr, text="CANoe：未检测", style="Sub.TLabel")
        self.canoe_status_lbl.pack(side=tk.RIGHT, padx=(0, 8))

        # 3-Tab Notebook
        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self.tab_flash = ttk.Frame(self.notebook, padding=(6, 6, 6, 4))
        self.tab_esk = ttk.Frame(self.notebook, padding=(8, 8, 8, 6))
        self.tab_settings = ttk.Frame(self.notebook, padding=(10, 10, 10, 8))

        self.notebook.add(self.tab_flash, text="  一键刷写  ")
        self.notebook.add(self.tab_esk, text="  ESK 备份管理  ")
        self.notebook.add(self.tab_settings, text="  高级与通讯设置  ")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self._build_flash_tab(self.tab_flash)
        self._build_esk_tab(self.tab_esk)
        self._build_settings_tab(self.tab_settings)

    def _build_flash_tab(self, parent: ttk.Frame) -> None:
        # 1. Target ZCU selector (Left=ZCUD, Right=ZCUP) + Active config summary pill
        top_row = ttk.Frame(parent)
        top_row.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(top_row, text="目标：").pack(side=tk.LEFT)
        self.zcu_var = tk.StringVar(value="ZCUP")
        ttk.Radiobutton(
            top_row, text="ZCUD / ZCUL 左域 (771/779)",
            variable=self.zcu_var, value="ZCUD", command=self._on_zcu_changed,
        ).pack(side=tk.LEFT, padx=(2, 10))
        ttk.Radiobutton(
            top_row, text="ZCUP / ZCUR 右域 (772/77A)",
            variable=self.zcu_var, value="ZCUP", command=self._on_zcu_changed,
        ).pack(side=tk.LEFT, padx=(0, 8))

        ttk.Button(
            top_row, text="参数设置", width=8,
            command=lambda: self.notebook.select(self.tab_settings),
        ).pack(side=tk.RIGHT)
        self.summary_pill_lbl = ttk.Label(top_row, text="", style="Pill.TLabel")
        self.summary_pill_lbl.pack(side=tk.RIGHT, padx=(0, 6))

        # 2. Compact File Picker (auto-detects ZCUD/ZCUP + warns on left/right mix)
        file_box = ttk.LabelFrame(parent, text="刷写文件（选文件自动识别左/右域 ZCUD/ZCUP 并同步至 FBL）", padding=(6, 4, 6, 4))
        file_box.pack(fill=tk.X, pady=(0, 4))

        self.drv_path_var = tk.StringVar()
        self.app_path_var = tk.StringVar()
        self.dll_path_var = tk.StringVar()
        self.cfg_path_var = tk.StringVar()

        r_drv = ttk.Frame(file_box)
        r_drv.pack(fill=tk.X, pady=1)
        ttk.Label(r_drv, text="FlashDriver：", width=11).pack(side=tk.LEFT)
        self.drv_entry = ttk.Entry(r_drv, textvariable=self.drv_path_var)
        self.drv_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
        self.drv_entry.bind("<FocusOut>", lambda _e: self._on_file_path_edited())
        self.drv_tag_lbl = ttk.Label(r_drv, text="", width=16, anchor=tk.CENTER, style="Sub.TLabel")
        self.drv_tag_lbl.pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(r_drv, text="浏览...", width=7, command=self._browse_drv).pack(side=tk.LEFT)

        r_app = ttk.Frame(file_box)
        r_app.pack(fill=tk.X, pady=2)
        ttk.Label(r_app, text="Application：", width=11).pack(side=tk.LEFT)
        self.app_entry = ttk.Entry(r_app, textvariable=self.app_path_var)
        self.app_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
        self.app_entry.bind("<FocusOut>", lambda _e: self._on_file_path_edited())
        self.app_tag_lbl = ttk.Label(r_app, text="", width=16, anchor=tk.CENTER, style="Sub.TLabel")
        self.app_tag_lbl.pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(r_app, text="浏览...", width=7, command=self._browse_app).pack(side=tk.LEFT)

        self.val_banner_lbl = ttk.Label(file_box, text="", wraplength=860, justify=tk.LEFT)
        self.val_banner_lbl.pack(fill=tk.X, pady=(2, 0))

        # 3. Flash Mode + Primary Actions + F195 Read Version Probe (single compact row)
        act = ttk.Frame(parent)
        act.pack(fill=tk.X, pady=(2, 4))
        ttk.Label(act, text="模式：").pack(side=tk.LEFT)
        self.flash_mode_var = tk.StringVar()
        self._mode_label_to_key = {v["label"]: k for k, v in FLASH_MODES.items()}
        self._mode_key_to_label = {k: v["label"] for k, v in FLASH_MODES.items()}
        mode_cb = ttk.Combobox(
            act, textvariable=self.flash_mode_var, values=list(self._mode_label_to_key.keys()),
            width=25, state="readonly",
        )
        mode_cb.pack(side=tk.LEFT, padx=(0, 6))
        mode_cb.bind("<<ComboboxSelected>>", lambda _e: self._save_ui_to_cfg())

        self.btn_start = ttk.Button(act, text="▶ 开始一键升级", style="Accent.TButton", width=13, command=self._on_start_upgrade)
        self.btn_start.pack(side=tk.LEFT, padx=(0, 4))
        self.btn_stop = ttk.Button(act, text="■ 停止", width=6, command=self._on_stop, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=(0, 6))

        self.f195_var = tk.StringVar(value="")
        self.f195_entry = ttk.Entry(act, textvariable=self.f195_var, width=19, state="readonly")
        self.f195_entry.pack(side=tk.LEFT, padx=(0, 4))
        self.btn_read_f195 = ttk.Button(act, text="读取版本号", width=9, command=self._on_read_f195)
        self.btn_read_f195.pack(side=tk.LEFT, padx=(0, 4))

        self.btn_open_html = ttk.Button(act, text="HTML报告", width=8, command=self._open_latest_html, state=tk.DISABLED)
        self.btn_open_html.pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(act, text="报告目录", width=8, command=self._open_report_dir).pack(side=tk.RIGHT)

        # 4. Compact Progress Row
        prog_hdr = ttk.Frame(parent)
        prog_hdr.pack(fill=tk.X, pady=(0, 2))
        self.stage_lbl = ttk.Label(prog_hdr, text="当前阶段：待机就绪", font=("Microsoft YaHei UI", 9, "bold"))
        self.stage_lbl.pack(side=tk.LEFT)
        self.prog_text_lbl = ttk.Label(prog_hdr, text="0%", style="Sub.TLabel")
        self.prog_text_lbl.pack(side=tk.RIGHT)
        self.progress_bar = ttk.Progressbar(parent, orient=tk.HORIZONTAL, mode="determinate", maximum=100)
        self.progress_bar.pack(fill=tk.X, pady=(0, 4))

        # 5. Spacious Live Log Area (occupies ~50% height on laptops)
        log_box = ttk.Frame(parent)
        log_box.pack(fill=tk.BOTH, expand=True)
        log_hdr = ttk.Frame(log_box)
        log_hdr.pack(fill=tk.X, pady=(0, 2))
        ttk.Label(log_hdr, text="运行日志与故障定位", font=("Microsoft YaHei UI", 9, "bold"), foreground="#1B365D").pack(side=tk.LEFT)
        ttk.Button(log_hdr, text="清空日志", width=8, command=self._clear_log).pack(side=tk.RIGHT)

        self.log_text = scrolledtext.ScrolledText(
            log_box, wrap=tk.WORD, font=("Consolas", 9), state=tk.DISABLED, height=12,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.log_text.tag_config("err", foreground="#B00020")
        self.log_text.tag_config("warn", foreground="#B26A00")
        self.log_text.tag_config("ok", foreground="#0B6E4F")
        self.log_text.tag_config("stage", foreground="#005A9E", font=("Consolas", 9, "bold"))

    def _build_esk_tab(self, parent: ttk.Frame) -> None:
        bar = ttk.Frame(parent)
        bar.pack(fill=tk.X, pady=(0, 6))
        self.btn_read_esk = ttk.Button(bar, text="仅读取并备份 ESK (27 03/04)", style="Accent.TButton", command=self._on_read_esk)
        self.btn_read_esk.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_write_esk = ttk.Button(bar, text="回写选中 ESK 到 ZCUR", command=self._on_write_selected_esk)
        self.btn_write_esk.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(bar, text="修改车号", width=9, command=self._on_edit_selected_vehicle_id).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(bar, text="刷新列表", width=8, command=self._refresh_esk_table).pack(side=tk.LEFT, padx=(0, 10))

        ttk.Label(bar, text="默认车号：").pack(side=tk.LEFT)
        self.default_veh_var = tk.StringVar(value="ZCUP")
        veh_ent = ttk.Entry(bar, textvariable=self.default_veh_var, width=10)
        veh_ent.pack(side=tk.LEFT, padx=(0, 6))
        veh_ent.bind("<FocusOut>", lambda _e: self._save_ui_to_cfg())
        veh_ent.bind("<Return>", lambda _e: self._save_ui_to_cfg())

        ttk.Button(bar, text="备份目录", width=9, command=self._open_esk_dir).pack(side=tk.RIGHT)

        self.esk_status_lbl = ttk.Label(parent, text="", style="Sub.TLabel", wraplength=860, justify=tk.LEFT)
        self.esk_status_lbl.pack(fill=tk.X, pady=(0, 6))

        tbl_frame = ttk.Frame(parent)
        tbl_frame.pack(fill=tk.BOTH, expand=True)
        cols = ("saved_at", "vehicle_id", "f195", "esk_hex", "status", "note")
        self.esk_tree = ttk.Treeview(tbl_frame, columns=cols, show="headings")
        self.esk_tree.heading("saved_at", text="备份时间")
        self.esk_tree.heading("vehicle_id", text="车号 (双击可改)")
        self.esk_tree.heading("f195", text="F195 版本")
        self.esk_tree.heading("esk_hex", text="ESK (DID 0x0203, 16B HEX)")
        self.esk_tree.heading("status", text="状态")
        self.esk_tree.heading("note", text="备注")
        self.esk_tree.column("saved_at", width=130, stretch=False)
        self.esk_tree.column("vehicle_id", width=105, stretch=False, anchor=tk.CENTER)
        self.esk_tree.column("f195", width=145, stretch=False)
        self.esk_tree.column("esk_hex", width=290, stretch=True)
        self.esk_tree.column("status", width=65, stretch=False, anchor=tk.CENTER)
        self.esk_tree.column("note", width=135, stretch=True)
        self.esk_tree.bind("<Double-1>", self._on_esk_tree_double_click)

        vsb = ttk.Scrollbar(tbl_frame, orient=tk.VERTICAL, command=self.esk_tree.yview)
        self.esk_tree.configure(yscrollcommand=vsb.set)
        self.esk_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

    def _build_settings_tab(self, parent: ttk.Frame) -> None:
        # Hardware & CANoe project
        hw_box = ttk.LabelFrame(parent, text="通讯硬件与工程配置（自动保存记忆）", padding=8)
        hw_box.pack(fill=tk.X, pady=(0, 8))

        r1 = ttk.Frame(hw_box)
        r1.pack(fill=tk.X, pady=3)
        ttk.Label(r1, text="总线类型：", width=14).pack(side=tk.LEFT)
        self.bus_type_var = tk.StringVar(value="CANFD")
        bus_cb = ttk.Combobox(r1, textvariable=self.bus_type_var, values=list(BUS_TYPE_MAP.keys()), width=14, state="readonly")
        bus_cb.pack(side=tk.LEFT, padx=(0, 18))
        bus_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_settings_changed())

        ttk.Label(r1, text="数据段波特率：").pack(side=tk.LEFT)
        self.data_br_var = tk.StringVar(value="5000000")
        dbr_cb = ttk.Combobox(r1, textvariable=self.data_br_var, values=["5000000", "2000000"], width=12, state="readonly")
        dbr_cb.pack(side=tk.LEFT)
        dbr_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_settings_changed())

        r2 = ttk.Frame(hw_box)
        r2.pack(fill=tk.X, pady=3)
        ttk.Label(r2, text="Vector 通道：", width=14).pack(side=tk.LEFT)
        self.channel_var = tk.StringVar()
        self.channel_cb = ttk.Combobox(r2, textvariable=self.channel_var, width=32, state="readonly")
        self.channel_cb.pack(side=tk.LEFT, padx=(0, 6))
        self.channel_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_settings_changed())
        ttk.Button(r2, text="刷新通道", width=9, command=self._refresh_channels).pack(side=tk.LEFT, padx=(0, 10))
        self.auto_sync_ch_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            r2,
            text="刷写时自动同步此通道到 CANoe (CAN 1)",
            variable=self.auto_sync_ch_var,
            command=self._on_settings_changed,
        ).pack(side=tk.LEFT)

        r3 = ttk.Frame(hw_box)
        r3.pack(fill=tk.X, pady=3)
        ttk.Label(r3, text="CANoe 工程 (.cfg)：", width=14).pack(side=tk.LEFT)
        self.cfg_entry = ttk.Entry(r3, textvariable=self.cfg_path_var)
        self.cfg_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self.cfg_entry.bind("<FocusOut>", lambda _e: self._on_file_path_edited())
        ttk.Button(r3, text="浏览...", width=8, command=self._browse_cfg).pack(side=tk.LEFT)

        r4 = ttk.Frame(hw_box)
        r4.pack(fill=tk.X, pady=3)
        ttk.Label(r4, text="安全算法 (.dll)：", width=14).pack(side=tk.LEFT)
        self.dll_entry = ttk.Entry(r4, textvariable=self.dll_path_var)
        self.dll_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self.dll_entry.bind("<FocusOut>", lambda _e: self._on_file_path_edited())
        ttk.Button(r4, text="浏览...", width=8, command=self._browse_dll).pack(side=tk.LEFT)

        # Flash protection & report policy
        pol_box = ttk.LabelFrame(parent, text="刷写保护与报告过滤策略", padding=8)
        pol_box.pack(fill=tk.X, pady=(0, 8))

        rp1 = ttk.Frame(pol_box)
        rp1.pack(fill=tk.X, pady=3)
        ttk.Label(rp1, text="ESK 保护策略：", width=14).pack(side=tk.LEFT)
        self.esk_policy_var = tk.StringVar()
        self._esk_label_to_key = {lbl: k for k, lbl in ESK_POLICY_OPTIONS}
        self._esk_key_to_label = {k: lbl for k, lbl in ESK_POLICY_OPTIONS}
        self.esk_policy_cb = ttk.Combobox(
            rp1, textvariable=self.esk_policy_var, values=list(self._esk_label_to_key.keys()),
            width=54, state="readonly",
        )
        self.esk_policy_cb.pack(side=tk.LEFT)
        self.esk_policy_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_settings_changed())

        rp2 = ttk.Frame(pol_box)
        rp2.pack(fill=tk.X, pady=(6, 2))
        self.filter_stmin_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            rp2,
            text="过滤 STmin 温馨提示 fail（ECU 返回 STmin=0x03 时不计入升级失败）",
            variable=self.filter_stmin_var,
            command=self._on_settings_changed,
        ).pack(side=tk.LEFT)

        ttk.Label(
            parent,
            text="说明：以上所有选项（含 ZCUP / ZCUD 各自文件路径）修改后均自动保存至 FBL_AutoTool/data/config.json，下次启动自动恢复。",
            style="Sub.TLabel",
            wraplength=860,
        ).pack(fill=tk.X, pady=(4, 0))

    # ── Config & UI Sync ─────────────────────────────────────────────────

    def _scroll_entries_end(self) -> None:
        """Scrolls file entries to the right end so the actual filename is always visible."""
        for ent in (self.drv_entry, self.app_entry, self.cfg_entry, self.dll_entry):
            try:
                ent.xview_moveto(1.0)
            except Exception:
                pass

    def _on_tab_changed(self, _event: Any = None) -> None:
        if self.notebook.select() == str(self.tab_esk):
            self._refresh_esk_table()
        self.root.after(20, self._scroll_entries_end)

    def _on_settings_changed(self) -> None:
        self._save_ui_to_cfg()
        self._update_summary_pill()

    def _load_cfg_into_ui(self) -> None:
        zcu = self.cfg.get("zcu_type", "ZCUP")
        self.zcu_var.set(zcu)
        self.bus_type_var.set(self.cfg.get("bus_type", "CANFD"))
        self.data_br_var.set(str(self.cfg.get("data_bitrate", 5000000)))
        self.cfg_path_var.set(self.cfg.get("canoe_cfg_path", ""))
        self.filter_stmin_var.set(bool(self.cfg.get("filter_stmin_fail", True)))
        self.auto_sync_ch_var.set(bool(self.cfg.get("auto_sync_canoe_channel", True)))
        self.default_veh_var.set(str(self.cfg.get("default_vehicle_id") or "ZCUP"))

        mode_key = self.cfg.get("flash_mode", "normal_x2")
        self.flash_mode_var.set(self._mode_key_to_label.get(mode_key, self._mode_key_to_label["normal_x2"]))

        esk_key = self.cfg.get("esk_policy", "force")
        self.esk_policy_var.set(self._esk_key_to_label.get(esk_key, self._esk_key_to_label["force"]))

        self._load_slot_into_ui(zcu)
        self._update_zcu_dependent_ui()
        self.root.after(30, self._scroll_entries_end)

    def _load_slot_into_ui(self, zcu: str) -> None:
        slot = self.cfg.get("slots", {}).get(zcu, {})
        self.drv_path_var.set(slot.get("flash_driver", ""))
        self.app_path_var.set(slot.get("app_file", ""))
        self.dll_path_var.set(slot.get("security_dll", ""))
        self.root.after(20, self._scroll_entries_end)

    def _save_ui_to_cfg(self) -> None:
        zcu = self.zcu_var.get()
        self.cfg["zcu_type"] = zcu
        self.cfg["bus_type"] = self.bus_type_var.get()
        self.cfg["data_bitrate"] = int(self.data_br_var.get() or 5000000)
        self.cfg["canoe_cfg_path"] = self.cfg_path_var.get().strip()
        self.cfg["filter_stmin_fail"] = bool(self.filter_stmin_var.get())
        self.cfg["auto_sync_canoe_channel"] = bool(self.auto_sync_ch_var.get())
        self.cfg["default_vehicle_id"] = (self.default_veh_var.get() or "").strip() or "ZCUP"
        self.cfg["flash_mode"] = self._mode_label_to_key.get(self.flash_mode_var.get(), "normal_x2")
        self.cfg["esk_policy"] = self._esk_label_to_key.get(self.esk_policy_var.get(), "force")

        ch_label = self.channel_var.get()
        if ch_label in self._channel_map:
            self.cfg["vector_channel"] = self._channel_map[ch_label]

        slots = self.cfg.setdefault("slots", {})
        slots.setdefault(zcu, {})
        slots[zcu]["flash_driver"] = self.drv_path_var.get().strip()
        slots[zcu]["app_file"] = self.app_path_var.get().strip()
        slots[zcu]["security_dll"] = self.dll_path_var.get().strip()
        self.store.save(self.cfg)
        self._update_summary_pill()

    def _update_summary_pill(self) -> None:
        zcu = self.zcu_var.get()
        prof = ZCU_PROFILES[zcu]
        bus = self.bus_type_var.get()
        ch = int(self.cfg.get("vector_channel", 0))
        dbr_m = int(self.data_br_var.get() or 5000000) // 1000000
        if prof["supports_esk"]:
            esk_k = self._esk_label_to_key.get(self.esk_policy_var.get(), "force")
            esk_txt = "ESK强制回写" if esk_k == "force" else "ESK跳过"
        else:
            esk_txt = "无ESK"
        stmin_txt = "STmin过滤开" if self.filter_stmin_var.get() else "STmin过滤关"
        self.summary_pill_lbl.config(text=f"{bus} · CH{ch} · {dbr_m}M · {esk_txt} · {stmin_txt}")

    def _update_zcu_dependent_ui(self) -> None:
        zcu = self.zcu_var.get()
        prof = ZCU_PROFILES[zcu]
        self._update_summary_pill()
        if prof["supports_esk"]:
            self.esk_policy_cb.config(state="readonly")
            self.btn_read_esk.config(state=tk.NORMAL if not self._running else tk.DISABLED)
            self.btn_write_esk.config(state=tk.NORMAL if not self._running else tk.DISABLED)
            self.esk_status_lbl.config(
                text="当前目标为 ZCUP(ZCUR)：刷写前自动经 $27 03/04 读取备份 DID 0x0203，刷写后强制回写并逐字节校验（无效空值自动安全跳过）。"
            )
        else:
            self.esk_policy_cb.config(state=tk.DISABLED)
            self.btn_read_esk.config(state=tk.DISABLED)
            self.btn_write_esk.config(state=tk.DISABLED)
            self.esk_status_lbl.config(
                text="当前目标为 ZCUD(ZCUL)：不涉及 ZCUR ESK (0x0203)，一键升级将自动跳过 ESK 步骤。"
            )

    def _on_zcu_changed(self) -> None:
        prev_zcu = self.cfg.get("zcu_type", "ZCUP")
        if prev_zcu in self.cfg.get("slots", {}):
            self.cfg["slots"][prev_zcu]["flash_driver"] = self.drv_path_var.get().strip()
            self.cfg["slots"][prev_zcu]["app_file"] = self.app_path_var.get().strip()
            self.cfg["slots"][prev_zcu]["security_dll"] = self.dll_path_var.get().strip()

        new_zcu = self.zcu_var.get()
        self.cfg["zcu_type"] = new_zcu
        self._load_slot_into_ui(new_zcu)
        self._update_zcu_dependent_ui()
        self.store.save(self.cfg)
        self._revalidate_files()

    def _refresh_channels(self) -> None:
        channels = list_vector_channels()
        self._channel_map = {}
        labels = []
        saved_ch = int(self.cfg.get("vector_channel", 0))
        selected_label = ""
        for ch in channels:
            idx = ch["channel_index"]
            lbl = f"CH{idx} - {ch['name']}"
            self._channel_map[lbl] = idx
            labels.append(lbl)
            if idx == saved_ch:
                selected_label = lbl
        self.channel_cb["values"] = labels
        if selected_label:
            self.channel_var.set(selected_label)
        elif labels:
            self.channel_var.set(labels[0])
        self._update_summary_pill()

    def _refresh_esk_table(self) -> None:
        self._destroy_inline_editor()
        self._esk_backups_cache = self.store.list_esk_backups(limit=50)
        for item in self.esk_tree.get_children():
            self.esk_tree.delete(item)
        for idx, b in enumerate(self._esk_backups_cache):
            status = "空值/无效" if b.get("is_blank") else "有效 ✓"
            self.esk_tree.insert(
                "", tk.END, iid=str(idx),
                values=(
                    b.get("saved_at", ""),
                    b.get("vehicle_id") or b.get("zcu_type", "ZCUP"),
                    b.get("supplier_sw_version", ""),
                    b.get("esk_hex", ""),
                    status,
                    b.get("note", ""),
                ),
            )
        if self._esk_backups_cache:
            self.esk_tree.selection_set("0")

    def _destroy_inline_editor(self) -> None:
        if self._inline_editor is not None:
            try:
                self._inline_editor.destroy()
            except Exception:
                pass
            self._inline_editor = None

    def _on_esk_tree_double_click(self, event: Any) -> None:
        """Allows double-clicking the '车号' column (#2) to edit vehicle_id in place."""
        region = self.esk_tree.identify("region", event.x, event.y)
        if region != "cell":
            return
        col = self.esk_tree.identify_column(event.x)
        row_id = self.esk_tree.identify_row(event.y)
        if not row_id or col != "#2":
            return
        bbox = self.esk_tree.bbox(row_id, col)
        if not bbox:
            return
        self._destroy_inline_editor()
        idx = int(row_id)
        item = self._esk_backups_cache[idx]
        cur_val = str(item.get("vehicle_id") or item.get("zcu_type") or "ZCUP")

        x, y, w, h = bbox
        ent = ttk.Entry(self.esk_tree)
        ent.insert(0, cur_val)
        ent.select_range(0, tk.END)
        ent.place(x=x, y=y, width=w, height=h)
        ent.focus_set()
        self._inline_editor = ent

        def _commit(_ev: Any = None) -> None:
            if self._inline_editor is not ent:
                return
            new_val = ent.get().strip()
            self._destroy_inline_editor()
            try:
                saved_val = self.store.update_esk_backup_vehicle_id(item["file_path"], new_val)
                item["vehicle_id"] = saved_val
                vals = list(self.esk_tree.item(row_id, "values"))
                vals[1] = saved_val
                self.esk_tree.item(row_id, values=vals)
                self._append_log(f"[ESK] 已更新备份车号: {item['file_name']} -> {saved_val}")
            except Exception as exc:
                messagebox.showerror("保存车号失败", str(exc), parent=self.root)

        ent.bind("<Return>", _commit)
        ent.bind("<FocusOut>", _commit)
        ent.bind("<Escape>", lambda _ev: self._destroy_inline_editor())

    def _on_edit_selected_vehicle_id(self) -> None:
        sel = self.esk_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在下方列表选中一条 ESK 备份记录。", parent=self.root)
            return
        idx = int(sel[0])
        item = self._esk_backups_cache[idx]
        cur_val = str(item.get("vehicle_id") or item.get("zcu_type") or "ZCUP")
        new_val = simpledialog.askstring(
            "修改车号",
            "请输入该条 ESK 备份对应的车号（例如 PVL027，留空恢复默认 ZCUP）：",
            initialvalue=cur_val,
            parent=self.root,
        )
        if new_val is None:
            return
        try:
            saved_val = self.store.update_esk_backup_vehicle_id(item["file_path"], new_val)
            self._refresh_esk_table()
            self.esk_tree.selection_set(str(idx))
            self._append_log(f"[ESK] 已更新备份车号: {item['file_name']} -> {saved_val}")
        except Exception as exc:
            messagebox.showerror("保存车号失败", str(exc), parent=self.root)

    # ── File Selection & Live Anti-Mistake Validation ────────────────────

    def _initial_dir_for(self, current_path: str) -> str:
        if current_path and os.path.isdir(os.path.dirname(current_path)):
            return os.path.dirname(current_path)
        last_dir = self.cfg.get("last_browse_dir", "")
        if last_dir and os.path.isdir(last_dir):
            return last_dir
        return str(Path(__file__).resolve().parent.parent)

    def _browse_cfg(self) -> None:
        p = filedialog.askopenfilename(
            title="选择 CANoe FBL 工程文件 (.cfg)",
            initialdir=self._initial_dir_for(self.cfg_path_var.get()),
            filetypes=[("CANoe Config", "*.cfg"), ("All Files", "*.*")],
        )
        if p:
            self.cfg_path_var.set(os.path.normpath(p))
            self._on_file_path_edited()

    def _browse_drv(self) -> None:
        p = filedialog.askopenfilename(
            title="选择 FlashDriver 文件（已过滤仅显示 Driver 文件）",
            initialdir=self._initial_dir_for(self.drv_path_var.get()),
            filetypes=[
                ("FlashDriver 文件 (*.bin)", "*FlashDrv*.bin;*Driver*.bin;*Drv*.bin"),
                ("全部 BIN 文件 (*.bin)", "*.bin"),
                ("All Files", "*.*"),
            ],
        )
        if p:
            p = os.path.normpath(p)
            self.drv_path_var.set(p)
            self.cfg["last_browse_dir"] = os.path.dirname(p)
            self._on_file_path_edited(from_picker=True)

    def _browse_app(self) -> None:
        p = filedialog.askopenfilename(
            title="选择 Application 刷写文件（已过滤仅显示 APP 文件）",
            initialdir=self._initial_dir_for(self.app_path_var.get()),
            filetypes=[
                ("Application 文件 (*.bin)", "*AY5T*.bin;*APP*.bin;*App*.bin"),
                ("全部 BIN 文件 (*.bin)", "*.bin"),
                ("All Files", "*.*"),
            ],
        )
        if p:
            p = os.path.normpath(p)
            self.app_path_var.set(p)
            self.cfg["last_browse_dir"] = os.path.dirname(p)
            self._on_file_path_edited(from_picker=True)

    def _browse_dll(self) -> None:
        p = filedialog.askopenfilename(
            title="选择安全算法 DLL 文件 (.dll)",
            initialdir=self._initial_dir_for(self.dll_path_var.get()),
            filetypes=[("Security DLL", "*.dll"), ("All Files", "*.*")],
        )
        if p:
            self.dll_path_var.set(os.path.normpath(p))
            self._on_file_path_edited(from_picker=False)

    def _on_file_path_edited(self, from_picker: bool = False) -> None:
        """Auto-detects ZCUD/ZCUP from selected files and warns immediately if left/right mixed."""
        drv = self.drv_path_var.get().strip()
        app = self.app_path_var.get().strip()
        inf = infer_zcu_from_files(drv, app)
        if inf.conflict:
            if from_picker:
                messagebox.showwarning("左右域文件混选提醒", inf.conflict_message, parent=self.root)
        elif inf.inferred_zcu and inf.inferred_zcu != self.zcu_var.get():
            new_zcu = inf.inferred_zcu
            prof = ZCU_PROFILES[new_zcu]
            self.zcu_var.set(new_zcu)
            # Keep the newly selected file paths and ensure dll is valid for the new ZCU slot
            if not self.dll_path_var.get().strip():
                self.dll_path_var.set(self.cfg.get("slots", {}).get(new_zcu, {}).get("security_dll", ""))
            self._update_zcu_dependent_ui()
            self._append_log(
                f"[自动识别] 已根据所选文件自动切换目标为 {new_zcu} "
                f"(Req=0x{prof['request_id']:03X}, Resp=0x{prof['response_id']:03X})，刷写时将同步至 FBL 面板。"
            )

        self._save_ui_to_cfg()
        self._revalidate_files()
        self._scroll_entries_end()

    def _revalidate_files(self) -> ValidationResult:
        res = validate_flash_files(
            zcu_type=self.zcu_var.get(),
            flash_driver_path=self.drv_path_var.get().strip(),
            app_path=self.app_path_var.get().strip(),
            security_dll_path=self.dll_path_var.get().strip(),
            canoe_cfg_path=self.cfg_path_var.get().strip(),
        )
        zcu = self.zcu_var.get()

        d = res.flash_driver_info
        if d and d.exists:
            det = d.detected_zcu_by_header or d.detected_zcu_by_name or "?"
            tag = f"[{d.header_magic or '?'} · {det}]"
            color = "#B00020" if (det in ("ZCUP", "ZCUD") and det != zcu) else "#0B6E4F"
            self.drv_tag_lbl.config(text=tag, foreground=color)
        else:
            self.drv_tag_lbl.config(text="[未选择]", foreground="#888888")

        a = res.app_info
        if a and a.exists:
            det = a.detected_zcu_by_header or a.detected_zcu_by_name or "?"
            tag = f"[{det} · {a.sw_version or '?'}]"
            color = "#B00020" if (det in ("ZCUP", "ZCUD") and det != zcu) else "#0B6E4F"
            self.app_tag_lbl.config(text=tag, foreground=color)
        else:
            self.app_tag_lbl.config(text="[未选择]", foreground="#888888")

        if res.hard_errors:
            self.val_banner_lbl.config(text="✗ 校验阻断：" + " | ".join(res.hard_errors), foreground="#B00020")
        elif res.soft_warnings:
            self.val_banner_lbl.config(text="⚠ 告警（启动前弹窗确认）：" + " | ".join(res.soft_warnings), foreground="#B26A00")
        else:
            self.val_banner_lbl.config(text="✓ 防错校验通过：" + " | ".join(res.infos), foreground="#0B6E4F")
        return res

    # ── Logging & Async Queue Bridge ─────────────────────────────────────

    def _enqueue(self, kind: str, *args: Any) -> None:
        self._ui_queue.put((kind, args))

    def _append_log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        self._logger.info(msg)
        tag = ""
        if "[错误]" in msg or "失败" in msg or "阻断" in msg:
            tag = "err"
        elif "[告警]" in msg or "[警告]" in msg or "⚠" in msg:
            tag = "warn"
        elif "✓" in msg or "成功" in msg:
            tag = "ok"
        elif "[阶段" in msg:
            tag = "stage"
        self.log_text.config(state=tk.NORMAL)
        self.log_text.insert(tk.END, line + "\n", tag)
        self.log_text.see(tk.END)
        self.log_text.config(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.config(state=tk.DISABLED)

    def _poll_ui_queue(self) -> None:
        try:
            while True:
                kind, args = self._ui_queue.get_nowait()
                if kind == "log":
                    self._append_log(args[0])
                elif kind == "stage":
                    self.stage_lbl.config(text=f"当前阶段：{args[1]}")
                elif kind == "progress":
                    pct, text = args
                    self.progress_bar["value"] = pct
                    self.prog_text_lbl.config(text=f"{pct}%  {text}")
                elif kind == "canoe_status":
                    self.canoe_status_lbl.config(text=args[0], foreground=args[1])
                elif kind == "confirm_prompt":
                    prompt_msg, holder, done_evt = args
                    holder["ok"] = messagebox.askyesno("请确认", prompt_msg, parent=self.root)
                    done_evt.set()
                elif kind == "dev_warn_prompt":
                    prompt_msg, holder, done_evt = args
                    holder["ok"] = messagebox.askyesno(
                        "跨 2026-11-13 版本必须使用 dev 包告警",
                        prompt_msg,
                        icon="warning",
                        parent=self.root,
                    )
                    done_evt.set()
                elif kind == "mode_warn_prompt":
                    prompt_msg, holder, done_evt = args
                    holder["choice"] = messagebox.askyesnocancel(
                        "跨 2026-11-13 版本刷写模式告警",
                        prompt_msg,
                        icon="warning",
                        parent=self.root,
                    )
                    done_evt.set()
                elif kind == "mode_switched":
                    new_mode_key = args[0]
                    if new_mode_key in self._mode_key_to_label:
                        self.flash_mode_var.set(self._mode_key_to_label[new_mode_key])
                        self.cfg["flash_mode"] = new_mode_key
                        self.store.save(self.cfg)
                elif kind == "com_not_registered":
                    self._offer_com_register_fix(args[0], args[1])
                elif kind == "f195_read_done":
                    self._on_read_f195_finished(args[0])
                elif kind == "upgrade_done":
                    self._on_upgrade_finished(args[0])
                elif kind == "esk_read_done":
                    self._on_esk_read_finished(args[0])
                elif kind == "esk_write_done":
                    self._on_esk_write_finished(args[0])
        except queue.Empty:
            pass
        self.root.after(120, self._poll_ui_queue)

    def _set_busy(self, busy: bool) -> None:
        self._running = busy
        self.btn_start.config(state=tk.DISABLED if busy else tk.NORMAL)
        self.btn_stop.config(state=tk.NORMAL if busy else tk.DISABLED)
        self.btn_read_f195.config(state=tk.DISABLED if busy else tk.NORMAL)
        self._update_zcu_dependent_ui()

    def _offer_com_register_fix(self, err_msg: str, reg_exe: str) -> None:
        if reg_exe and os.path.isfile(reg_exe):
            ok = messagebox.askyesno(
                "CANoe COM 未注册 — 一键修复",
                f"{err_msg}\n\n"
                "是否立即以管理员权限运行上述 RegisterComponents.exe 完成 CANoe COM 注册？\n"
                "（建议先手动关闭正在运行的 CANoe，注册完成后再重新打开 CANoe）",
                icon="warning",
                parent=self.root,
            )
            if ok:
                try:
                    rc = ctypes.windll.shell32.ShellExecuteW(
                        None, "runas", reg_exe, "", os.path.dirname(reg_exe), 1
                    )
                    if rc > 32:
                        self._append_log(f"[COM修复] 已请求管理员运行 {reg_exe}，完成后请重启 CANoe 并点「检测 CANoe」。")
                    else:
                        messagebox.showerror("启动失败", f"无法提权启动 RegisterComponents.exe (返回码 {rc})，请手工右键以管理员身份运行：\n{reg_exe}", parent=self.root)
                except Exception as exc:
                    messagebox.showerror("启动失败", str(exc), parent=self.root)
        else:
            messagebox.showerror("CANoe COM 未注册 (0x800401F3)", err_msg, parent=self.root)

    # ── Actions ──────────────────────────────────────────────────────────

    def _check_canoe_status(self) -> None:
        self._save_ui_to_cfg()
        cfg_path = self.cfg.get("canoe_cfg_path", "")

        def _worker() -> None:
            import pythoncom
            pythoncom.CoInitialize()
            try:
                drv = CanoeFblDriver(log_cb=lambda m: self._enqueue("log", m))
                # Passive check: allow_launch=False so it NEVER spawns a new CANoe process
                st = drv.connect(cfg_path=None, retries=1, allow_launch=False)
                cur_cfg = st["cfg_path"]
                loaded = os.path.basename(cur_cfg) if cur_cfg else "无工程"
                proc_cnt = int(st.get("process_count", 1))
                is_mismatch = bool(cfg_path and cur_cfg and not _same_cfg_path(cfg_path, cur_cfg))
                if is_mismatch and proc_cnt >= 2:
                    txt = f"CANoe 多开冲突 (COM连到 {loaded}，共{proc_cnt}个进程)"
                    self._enqueue("canoe_status", txt, "#B00020")
                    self._enqueue(
                        "log",
                        f"[告警] 检测到同时打开了 {proc_cnt} 个 CANoe，COM 默认绑定到最早启动的 {loaded}；"
                        f"如需多开，请先启动 {os.path.basename(cfg_path)} 作为第一个 CANoe，再开其他仿真工程。",
                    )
                elif is_mismatch:
                    txt = f"CANoe 已连到其他工程 ({loaded})"
                    self._enqueue("canoe_status", txt, "#B26A00")
                    self._enqueue("log", f"[提示] CANoe 当前加载的是 {cur_cfg}，并非目标 {cfg_path}（开始刷写前会弹窗确认）。")
                else:
                    txt = f"CANoe 已连接 ({loaded} | {'运行中' if st['running'] else '已停止'})"
                    self._enqueue("canoe_status", txt, "#0B6E4F")
            except CanoeComNotRegisteredError as exc:
                self._enqueue("canoe_status", "CANoe COM 未注册 (0x800401F3)", "#B00020")
                self._enqueue("log", f"[错误] {exc}")
                self._enqueue("com_not_registered", str(exc), exc.register_exe)
            except CanoeNotRunningError as exc:
                self._enqueue("canoe_status", "CANoe 未运行（请先打开 CANoe 16）", "#B26A00")
                self._enqueue("log", f"[提示] {exc}")
            except Exception as exc:
                self._enqueue("canoe_status", "CANoe 连接失败", "#B00020")
                self._enqueue("log", f"[告警] {exc}")
            finally:
                pythoncom.CoUninitialize()

        threading.Thread(target=_worker, daemon=True).start()

    def _on_read_f195(self) -> None:
        """Reads DID 0xF195 via Vector channel to verify wiring/channel & preview cross-11.13 warning."""
        if self._running:
            return
        self._save_ui_to_cfg()
        self._set_busy(True)
        self.f195_var.set("读取中...")
        cfg_copy = dict(self.cfg)

        def _worker() -> None:
            orch = FblOrchestrator(self.store, log_cb=lambda m: self._enqueue("log", m))
            out = orch.standalone_read_f195(cfg_copy)
            self._enqueue("f195_read_done", out)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_read_f195_finished(self, out: Dict[str, Any]) -> None:
        self._set_busy(False)
        if out.get("ok"):
            f195 = out.get("f195") or "(空)"
            self._last_read_f195 = f195
            self.f195_var.set(f195)
            # Immediate cross-11.13 dev check against currently selected files
            val = self._revalidate_files()
            dev_warn = check_cross_1113_dev_requirement(f195, val.flash_driver_info, val.app_info)
            if dev_warn:
                self._append_log("[版本探测][告警] 检测到当前 ECU 与所选刷写包跨越 2026-11-13 且非 dev 包！")
                messagebox.showwarning("跨 2026-11-13 版本提醒", dev_warn, parent=self.root)
        else:
            self.f195_var.set("读取失败")
            err = out.get("error", "未知错误")
            self._append_log(f"[版本探测][失败] {err}")
            messagebox.showerror("读取 F195 版本号失败", f"未能读取到 ECU 版本号（请检查供电、接线、通道及 ZCUD/ZCUP 目标）：\n\n{err}", parent=self.root)

    def _on_start_upgrade(self) -> None:
        if self._running:
            return
        self._save_ui_to_cfg()
        val = self._revalidate_files()

        # L1 Hard block: never allow proceed
        if not val.ok_to_proceed:
            messagebox.showerror(
                "高危防错阻断 — 禁止刷写",
                "检测到以下防错阻断项，已禁止启动刷写：\n\n• " + "\n• ".join(val.hard_errors),
                parent=self.root,
            )
            return

        # L2 Soft warnings: popup confirmation required
        if val.soft_warnings:
            ok = messagebox.askyesno(
                "文件告警确认 — 请核对刷写文件",
                "检测到以下告警项（请仔细确认以免刷错文件）：\n\n• "
                + "\n• ".join(val.soft_warnings)
                + "\n\n确认所选文件无误并继续执行刷写？",
                icon="warning",
                parent=self.root,
            )
            if not ok:
                self._append_log("[提示] 用户在文件告警弹窗中取消了本次刷写。")
                return

        self._cancel_event.clear()
        self._set_busy(True)
        self.progress_bar["value"] = 0
        self.prog_text_lbl.config(text="0%")
        cfg_copy = dict(self.cfg)
        cfg_copy["slots"] = {k: dict(v) for k, v in self.cfg["slots"].items()}

        def _confirm_bridge(msg: str) -> bool:
            holder: Dict[str, bool] = {"ok": False}
            done = threading.Event()
            self._enqueue("confirm_prompt", msg, holder, done)
            done.wait()
            return holder["ok"]

        def _dev_warn_bridge(msg: str) -> bool:
            holder: Dict[str, bool] = {"ok": False}
            done = threading.Event()
            self._enqueue("dev_warn_prompt", msg, holder, done)
            done.wait()
            return holder["ok"]

        def _mode_warn_bridge(msg: str) -> Optional[bool]:
            holder: Dict[str, Optional[bool]] = {"choice": None}
            done = threading.Event()
            self._enqueue("mode_warn_prompt", msg, holder, done)
            done.wait()
            return holder["choice"]

        def _worker() -> None:
            orch = FblOrchestrator(
                self.store,
                log_cb=lambda m: self._enqueue("log", m),
                stage_cb=lambda c, d: self._enqueue("stage", c, d),
                progress_cb=lambda p, t: self._enqueue("progress", p, t),
                esk_confirm_cb=_confirm_bridge,
                dev_warning_cb=_dev_warn_bridge,
                mode_warning_cb=_mode_warn_bridge,
                mode_switched_cb=lambda mk: self._enqueue("mode_switched", mk),
                canoe_switch_confirm_cb=_confirm_bridge,
            )
            result = orch.run_upgrade(cfg_copy, cancel_event=self._cancel_event)
            self._enqueue("upgrade_done", result)

        self._worker_thread = threading.Thread(target=_worker, daemon=True)
        self._worker_thread.start()

    def _on_upgrade_finished(self, res: RunResult) -> None:
        self._set_busy(False)
        self._refresh_esk_table()
        if res.round_reports:
            last = res.round_reports[-1]
            self._latest_report_html = last.html_path
            self._latest_report_dir = last.report_dir
            if last.html_path:
                self.btn_open_html.config(state=tk.NORMAL)

        if res.success:
            pre_f195 = (res.pre_probe.supplier_sw_version if res.pre_probe else "") or "未知"
            post_f195 = (res.post_probe.supplier_sw_version if res.post_probe else "") or "未知"
            if res.post_probe and res.post_probe.supplier_sw_version:
                self.f195_var.set(res.post_probe.supplier_sw_version)
            pre_cnt = f"{res.pre_probe.flash_count_actual}/{res.pre_probe.flash_count_attempt}" if res.pre_probe else "未知"
            post_cnt = f"{res.post_probe.flash_count_actual}/{res.post_probe.flash_count_attempt}" if res.post_probe else "未知"
            self._append_log("========================================")
            self._append_log(f"✓ 最终结论：{res.message}")
            self._append_log(f"  升级前供应商软件版本 (0xF195)：{pre_f195}（刷写计数 {pre_cnt}）")
            self._append_log(f"  升级后供应商软件版本 (0xF195)：{post_f195}（刷写计数 {post_cnt}）")
            self._append_log(f"  ESK (0x0203) 状态：{res.esk_status_note or ('已回写 ✓' if res.esk_restored else '未执行回写')}")
            if res.esk_backup_path:
                self._append_log(f"  ESK 备份文件：{res.esk_backup_path}")
            self._append_log("========================================")
            popup_body = (
                f"{res.message}\n\n"
                f"升级前供应商软件版本 (0xF195)：{pre_f195}\n"
                f"升级后供应商软件版本 (0xF195)：{post_f195}\n"
                f"刷写计数变化：{pre_cnt} -> {post_cnt}\n"
                f"ESK (0x0203) 状态：{res.esk_status_note or ('已回写 ✓' if res.esk_restored else '未执行回写')}"
            )
            messagebox.showinfo("升级成功", popup_body, parent=self.root)
        else:
            self.stage_lbl.config(text=f"当前阶段：异常中止 ({res.stage_reached})")
            self._append_log("========================================")
            self._append_log(f"✗ 最终结论：{res.message}")
            if res.error_detail:
                self._append_log(res.error_detail)
            if res.esk_backup_path:
                self._append_log(f"  [保护提示] 刷前 ESK 已安全保存在：{res.esk_backup_path}")
            self._append_log("========================================")
            if res.register_exe or "0x800401F3" in res.message:
                self._offer_com_register_fix(res.error_detail or res.message, res.register_exe)
            else:
                messagebox.showerror(
                    "升级未完成",
                    f"{res.message}\n\n详情：\n{res.error_detail or '请查看运行日志'}",
                    parent=self.root,
                )

    def _on_stop(self) -> None:
        if not self._running:
            return
        if messagebox.askyesno("确认停止", "确定要中止当前刷写流程吗？\n（若正在传输数据，中止后可能需要重新刷写）", parent=self.root):
            self._cancel_event.set()
            self._append_log("[提示] 正在请求中止当前任务...")

    def _on_read_esk(self) -> None:
        if self._running:
            return
        self._save_ui_to_cfg()
        self._set_busy(True)
        cfg_copy = dict(self.cfg)

        def _worker() -> None:
            orch = FblOrchestrator(self.store, log_cb=lambda m: self._enqueue("log", m))
            out = orch.standalone_read_esk(cfg_copy)
            self._enqueue("esk_read_done", out)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_esk_read_finished(self, out: Dict[str, Any]) -> None:
        self._set_busy(False)
        self._refresh_esk_table()
        if out.get("ok"):
            blank_warn = "\n\n⚠ 警告：读出的 ESK 为空值/无效模式（全 00 / 全 FF / 00 11..FF）！" if out.get("is_blank") else ""
            messagebox.showinfo(
                "ESK 读取备份成功",
                f"ESK (DID 0x0203)：\n{out['esk_hex']}\n\n已保存至：\n{out['backup_path']}{blank_warn}",
                parent=self.root,
            )
        else:
            messagebox.showerror("ESK 读取失败", out.get("error", "未知错误"), parent=self.root)

    def _on_write_selected_esk(self) -> None:
        if self._running:
            return
        self._save_ui_to_cfg()
        sel = self.esk_tree.selection()
        if not sel:
            messagebox.showwarning("未选择备份", "请先在下方列表中选中一条有效的 ESK 备份记录。", parent=self.root)
            return
        chosen = self._esk_backups_cache[int(sel[0])]
        if chosen.get("is_blank"):
            messagebox.showerror("禁止写入无效值", "所选备份为空值/无效模式（固件会拒收 NRC 0x31），请选择有效备份！", parent=self.root)
            return
        if not messagebox.askyesno(
            "确认回写 ESK",
            f"确定经 $27 03/04 安全访问后，将以下 ESK 写入当前 ZCUR (0x772) 的 DID 0x0203？\n\n{chosen['esk_hex']}",
            parent=self.root,
        ):
            return
        self._set_busy(True)
        cfg_copy = dict(self.cfg)
        esk_hex = chosen["esk_hex"]

        def _worker() -> None:
            orch = FblOrchestrator(self.store, log_cb=lambda m: self._enqueue("log", m))
            out = orch.standalone_write_esk(cfg_copy, esk_hex)
            self._enqueue("esk_write_done", out)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_esk_write_finished(self, out: Dict[str, Any]) -> None:
        self._set_busy(False)
        if out.get("ok"):
            messagebox.showinfo("ESK 回写成功", out.get("message", "ESK 回写与回读校验一致 ✓"), parent=self.root)
        else:
            messagebox.showerror("ESK 回写失败", out.get("error", "未知错误"), parent=self.root)

    def _open_latest_html(self) -> None:
        if self._latest_report_html and os.path.isfile(self._latest_report_html):
            os.startfile(self._latest_report_html)

    def _open_report_dir(self) -> None:
        target = self._latest_report_dir
        if not target or not os.path.isdir(target):
            cfg_p = self.cfg_path_var.get().strip()
            if cfg_p and os.path.isfile(cfg_p):
                target = str(Path(cfg_p).resolve().parent / "Report")
        if target and os.path.isdir(target):
            os.startfile(target)
        else:
            messagebox.showinfo("提示", "Report 目录尚未生成", parent=self.root)

    def _open_esk_dir(self) -> None:
        os.startfile(str(self.store.backup_dir))

    def _on_close(self) -> None:
        if self._running:
            if not messagebox.askyesno("任务运行中", "刷写任务仍在运行，确定强制关闭窗口吗？", parent=self.root):
                return
            self._cancel_event.set()
        self._save_ui_to_cfg()
        self.root.destroy()


def launch_gui() -> None:
    root = tk.Tk()
    FblAutoToolApp(root)
    root.mainloop()
