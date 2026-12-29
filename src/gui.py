"""
Borderless Dark-Mode Desktop GUI for Dota 2 Live Draft Assistant.
Designed to live on a secondary monitor while scanning the Dota 2 screen
continuously for 3 minutes (180s) and updating hero & lane recommendations live
as new heroes are drafted.
"""

import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import ttk
from typing import Dict, List, Optional

from PIL import Image

from src.constants import HERO_BY_NAME, HERO_DATABASE, LANE_POSITIONS, MAX_MAPPED_PLAYERS
from src.data_provider import DataProvider, parse_steam32_account_id
from src.models import (
    DraftState,
    MappedPlayer,
    PlayerHeroStat,
    SquadSlotAssignment,
)
from src.recommendation_engine import RecommendationEngine
from src.screen_scanner import (
    LIVE_SCAN_DURATION_SECONDS,
    LIVE_SCAN_INTERVAL_SECONDS,
    MAX_LIVE_SCAN_STEPS,
    LiveDraftScanSession,
    MonitorInfo,
    ScanResult,
    ScreenScanner,
)


# Dark Theme Palette (Dota 2 Inspired)
BG_DARK = "#10141a"
BG_TITLEBAR = "#0b0e13"
BG_PANEL = "#181f29"
BG_CARD = "#202936"
BG_INPUT = "#263242"
FG_PRIMARY = "#ecf2f8"
FG_SECONDARY = "#9fb1c6"
ACCENT_GOLD = "#e5a93c"
ACCENT_GREEN = "#3fb950"
ACCENT_BLUE = "#388bfd"
ACCENT_RED = "#f85149"
BORDER_COLOR = "#303d4f"


class DotaDraftAssistantApp:
    """Borderless Dark-Mode Desktop Application for the Dota 2 Live Draft Assistant."""

    def __init__(self, root: tk.Tk, data_provider: Optional[DataProvider] = None) -> None:
        self.root = root
        self.root.title("Dota 2 Live Draft Assistant — Legend · Turbo")
        self.root.configure(bg=BG_DARK)

        self.data_provider = data_provider or DataProvider()
        self.engine = RecommendationEngine(self.data_provider)
        self.scanner = ScreenScanner()
        self.live_session = LiveDraftScanSession(
            scanner=self.scanner,
            duration_seconds=LIVE_SCAN_DURATION_SECONDS,
            interval_seconds=LIVE_SCAN_INTERVAL_SECONDS,
            max_steps=MAX_LIVE_SCAN_STEPS,
        )
        self.draft_state = DraftState()

        # Prepopulate slots 0..4 with the first 5 mapped players by default
        for i in range(5):
            if i < len(self.data_provider.players):
                p = self.data_provider.players[i]
                self.draft_state.allied_slots[i].player_slot_id = p.slot_id
                self.draft_state.allied_slots[i].detected_name = p.name

        # Multi-monitor detection: place borderless window on the secondary monitor by default
        self.monitors: List[MonitorInfo] = self.scanner.get_monitors()
        self.current_window_monitor_idx: int = 2 if len(self.monitors) >= 2 else 1

        self.borderless_var = tk.BooleanVar(value=True)
        self.always_on_top_var = tk.BooleanVar(value=True)
        self.team_side_var = tk.StringVar(value="Radiant")
        self.scan_monitor_var = tk.StringVar()

        self.startup_status_var = tk.StringVar(
            value="⏳ Running startup check (verifying active patch, Legend Turbo meta, and 9 player profiles)..."
        )
        self.scan_status_var = tk.StringVar(
            value="Ready. Click 'START 3-MIN LIVE SCAN' when the Dota 2 draft begins."
        )
        self.live_timer_var = tk.StringVar(value="Idle (3:00 duration)")
        self.telemetry_var = tk.StringVar(value="Tick: -- ms")
        self.live_progress_var = tk.DoubleVar(value=0.0)
        self._recorder = None
        self._recording_active: bool = False

        self._drag_offset_x: int = 0
        self._drag_offset_y: int = 0

        self._hero_names_sorted = sorted(h["name"] for h in HERO_DATABASE)
        self._hero_choices_with_none = ["-- Unpicked --"] + self._hero_names_sorted

        self._setup_styles()
        self._build_ui()
        self._apply_window_placement_and_borderless()
        self.refresh_recommendations()

        # Run startup check right after launch
        self.root.after(150, self._run_startup_verification_async)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")

        style.configure(".", background=BG_DARK, foreground=FG_PRIMARY, font=("Segoe UI", 10))
        style.configure("TFrame", background=BG_DARK)
        style.configure("Panel.TFrame", background=BG_PANEL)
        style.configure("Card.TFrame", background=BG_CARD)

        style.configure("TLabel", background=BG_DARK, foreground=FG_PRIMARY)
        style.configure("Panel.TLabel", background=BG_PANEL, foreground=FG_PRIMARY)
        style.configure("Card.TLabel", background=BG_CARD, foreground=FG_PRIMARY)
        style.configure("Muted.TLabel", background=BG_PANEL, foreground=FG_SECONDARY, font=("Segoe UI", 9))
        style.configure("Header.TLabel", background=BG_DARK, foreground=ACCENT_GOLD, font=("Segoe UI", 13, "bold"))
        style.configure("SubHeader.TLabel", background=BG_PANEL, foreground=ACCENT_GOLD, font=("Segoe UI", 11, "bold"))

        style.configure("TNotebook", background=BG_DARK, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=BG_PANEL,
            foreground=FG_SECONDARY,
            padding=(16, 8),
            font=("Segoe UI", 10, "bold"),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", BG_CARD)],
            foreground=[("selected", ACCENT_GOLD)],
        )

        style.configure(
            "Scan.TButton",
            background=ACCENT_GREEN,
            foreground="#081109",
            font=("Segoe UI", 10, "bold"),
            padding=(14, 7),
        )
        style.map("Scan.TButton", background=[("active", "#4dd462")])

        style.configure(
            "Stop.TButton",
            background=ACCENT_RED,
            foreground="#ffffff",
            font=("Segoe UI", 10, "bold"),
            padding=(14, 7),
        )
        style.map("Stop.TButton", background=[("active", "#ff6b63")])

        style.configure(
            "Action.TButton",
            background=BG_INPUT,
            foreground=FG_PRIMARY,
            font=("Segoe UI", 9, "bold"),
            padding=(10, 6),
        )
        style.map("Action.TButton", background=[("active", ACCENT_BLUE)])

        style.configure(
            "Gold.TButton",
            background=ACCENT_GOLD,
            foreground="#141109",
            font=("Segoe UI", 9, "bold"),
            padding=(10, 6),
        )
        style.map("Gold.TButton", background=[("active", "#f2bc57")])

        style.configure(
            "TCombobox",
            fieldbackground=BG_INPUT,
            background=BG_INPUT,
            foreground=FG_PRIMARY,
            arrowcolor=FG_PRIMARY,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", BG_INPUT)],
            foreground=[("readonly", FG_PRIMARY)],
            selectbackground=[("readonly", BG_INPUT)],
            selectforeground=[("readonly", FG_PRIMARY)],
        )

        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=BG_INPUT,
            background=ACCENT_GREEN,
            bordercolor=BORDER_COLOR,
            lightcolor=ACCENT_GREEN,
            darkcolor=ACCENT_GREEN,
        )

        style.configure(
            "Treeview",
            background=BG_CARD,
            fieldbackground=BG_CARD,
            foreground=FG_PRIMARY,
            rowheight=30,
            borderwidth=0,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Treeview.Heading",
            background=BG_INPUT,
            foreground=ACCENT_GOLD,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
        )
        style.map("Treeview", background=[("selected", "#2b4263")])

    def _build_ui(self) -> None:
        # Outer 1px border frame so the borderless window has a crisp outline on the second screen
        self.outer_border = tk.Frame(
            self.root,
            bg=BG_DARK,
            highlightbackground=ACCENT_GOLD,
            highlightthickness=1,
        )
        self.outer_border.pack(fill=tk.BOTH, expand=True)

        # 0. Custom Draggable Borderless Title Bar
        self.title_bar = tk.Frame(self.outer_border, bg=BG_TITLEBAR, height=34, padx=10, pady=4)
        self.title_bar.pack(fill=tk.X)
        self.title_bar.bind("<ButtonPress-1>", self._start_window_drag)
        self.title_bar.bind("<B1-Motion>", self._on_window_drag)

        title_lbl = tk.Label(
            self.title_bar,
            text="⚔ DOTA 2 LIVE DRAFT ASSISTANT  —  BORDERLESS OVERLAY (TURBO · LEGEND TIER)",
            bg=BG_TITLEBAR,
            fg=ACCENT_GOLD,
            font=("Segoe UI", 10, "bold"),
        )
        title_lbl.pack(side=tk.LEFT)
        title_lbl.bind("<ButtonPress-1>", self._start_window_drag)
        title_lbl.bind("<B1-Motion>", self._on_window_drag)

        # Window Controls on Right of Custom Title Bar
        tk.Button(
            self.title_bar,
            text="✕",
            bg=BG_TITLEBAR,
            fg=FG_SECONDARY,
            activebackground=ACCENT_RED,
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            padx=8,
            command=self._on_close,
        ).pack(side=tk.RIGHT, padx=(4, 0))

        tk.Button(
            self.title_bar,
            text="⇄ Move to Other Screen",
            bg=BG_INPUT,
            fg=FG_PRIMARY,
            activebackground=ACCENT_BLUE,
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            command=self.move_to_next_monitor,
        ).pack(side=tk.RIGHT, padx=4)

        tk.Checkbutton(
            self.title_bar,
            text="⛶ Borderless",
            variable=self.borderless_var,
            command=self._toggle_borderless,
            bg=BG_TITLEBAR,
            fg=FG_SECONDARY,
            selectcolor=BG_INPUT,
            activebackground=BG_TITLEBAR,
            activeforeground=ACCENT_GOLD,
            font=("Segoe UI", 8, "bold"),
        ).pack(side=tk.RIGHT, padx=4)

        tk.Checkbutton(
            self.title_bar,
            text="📌 Always on Top",
            variable=self.always_on_top_var,
            command=self._toggle_always_on_top,
            bg=BG_TITLEBAR,
            fg=FG_SECONDARY,
            selectcolor=BG_INPUT,
            activebackground=BG_TITLEBAR,
            activeforeground=ACCENT_GOLD,
            font=("Segoe UI", 8, "bold"),
        ).pack(side=tk.RIGHT, padx=4)

        # 1. Top Control & Startup Verification Bar
        top_bar = ttk.Frame(self.outer_border, padding=(12, 8))
        top_bar.pack(fill=tk.X)

        title_col = ttk.Frame(top_bar)
        title_col.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.startup_banner_lbl = tk.Label(
            title_col,
            textvariable=self.startup_status_var,
            bg="#15261d",
            fg="#6ee7b7",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
            anchor="w",
        )
        self.startup_banner_lbl.pack(anchor="w", fill=tk.X)

        # Target Monitor Selector + Live Scan Controls
        btn_col = ttk.Frame(top_bar)
        btn_col.pack(side=tk.RIGHT, padx=(8, 0))

        ttk.Label(btn_col, text="Scan Target:").pack(side=tk.LEFT, padx=(0, 4))
        monitor_choices = self._get_monitor_dropdown_choices()
        self.scan_monitor_var.set(monitor_choices[0])
        self.monitor_cb = ttk.Combobox(
            btn_col,
            textvariable=self.scan_monitor_var,
            values=monitor_choices,
            width=28,
            state="readonly",
        )
        self.monitor_cb.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Button(
            btn_col,
            text="🔄 Check Updates",
            style="Action.TButton",
            command=self._run_startup_verification_async,
        ).pack(side=tk.LEFT, padx=3)

        ttk.Button(
            btn_col,
            text="🧪 Demo Live Draft",
            style="Action.TButton",
            command=self.run_demo_progressive_live_scan,
        ).pack(side=tk.LEFT, padx=3)

        self.record_btn = ttk.Button(
            btn_col,
            text="📹 Record Draft",
            style="Action.TButton",
            command=self.toggle_recording,
        )
        self.record_btn.pack(side=tk.LEFT, padx=3)

        ttk.Button(
            btn_col,
            text="🗑 Reset Draft",
            style="Action.TButton",
            command=self.reset_draft,
        ).pack(side=tk.LEFT, padx=3)

        self.live_scan_btn = ttk.Button(
            btn_col,
            text="🔍 START 3-MIN LIVE SCAN",
            style="Scan.TButton",
            command=self.toggle_live_scan,
        )
        self.live_scan_btn.pack(side=tk.LEFT, padx=(8, 0))

        # Live Scan Progress & Status Strip
        status_strip = tk.Frame(self.outer_border, bg=BG_PANEL, padx=12, pady=5)
        status_strip.pack(fill=tk.X, padx=12, pady=(0, 6))

        tk.Label(
            status_strip,
            textvariable=self.scan_status_var,
            bg=BG_PANEL,
            fg=FG_SECONDARY,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        tk.Label(
            status_strip,
            textvariable=self.live_timer_var,
            bg=BG_PANEL,
            fg=ACCENT_GOLD,
            font=("Segoe UI", 9, "bold"),
        ).pack(side=tk.RIGHT, padx=(8, 0))

        tk.Label(
            status_strip,
            textvariable=self.telemetry_var,
            bg=BG_PANEL,
            fg="#79c0ff",
            font=("Consolas", 8, "bold"),
        ).pack(side=tk.RIGHT, padx=(8, 6))

        self.progress_bar = ttk.Progressbar(
            status_strip,
            orient="horizontal",
            length=180,
            mode="determinate",
            maximum=LIVE_SCAN_DURATION_SECONDS,
            variable=self.live_progress_var,
        )
        self.progress_bar.pack(side=tk.RIGHT, padx=6)

        # 2. Main Notebook Tabs
        self.notebook = ttk.Notebook(self.outer_border)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 10))

        self.draft_tab = ttk.Frame(self.notebook)
        self.roster_tab = ttk.Frame(self.notebook)
        self.algo_tab = ttk.Frame(self.notebook)

        self.notebook.add(self.draft_tab, text="  ⚔ Live Draft & Pick Recommendations  ")
        self.notebook.add(self.roster_tab, text="  👥 9 Mapped Players & Dotabuff Config  ")
        self.notebook.add(self.algo_tab, text="  📊 Weighted Algorithm & Scoring Guide  ")

        self._build_draft_tab()
        self._build_roster_tab()
        self._build_algo_tab()

    def _get_monitor_dropdown_choices(self) -> List[str]:
        choices = ["Auto (Dota 2 / Primary Screen)"]
        for m in self.monitors:
            choices.append(m.label)
        return choices

    def _get_selected_monitor_index(self) -> Optional[int]:
        val = self.scan_monitor_var.get()
        if val.startswith("Monitor "):
            try:
                return int(val.split(" ")[1])
            except ValueError:
                return None
        return None

    def _apply_window_placement_and_borderless(self) -> None:
        """Places the borderless assistant window on the target screen (defaulting to Secondary monitor)."""
        target_mon = next(
            (m for m in self.monitors if m.index == self.current_window_monitor_idx),
            self.monitors[0],
        )
        wx, wy, wr, wb = target_mon.work_area
        avail_w = wr - wx
        avail_h = wb - wy

        win_w = min(1460, max(1180, int(avail_w * 0.92)))
        win_h = min(900, max(740, int(avail_h * 0.88)))
        pos_x = wx + max(0, (avail_w - win_w) // 2)
        pos_y = wy + max(0, (avail_h - win_h) // 2)

        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
        self.root.overrideredirect(bool(self.borderless_var.get()))
        self.root.attributes("-topmost", bool(self.always_on_top_var.get()))

    def move_to_next_monitor(self) -> None:
        """Moves the borderless assistant window to the other monitor."""
        if len(self.monitors) < 2:
            self.scan_status_var.set("Only 1 monitor detected.")
            return
        self.current_window_monitor_idx = (self.current_window_monitor_idx % len(self.monitors)) + 1
        self._apply_window_placement_and_borderless()
        target_mon = next(
            (m for m in self.monitors if m.index == self.current_window_monitor_idx),
            self.monitors[0],
        )
        self.scan_status_var.set(f"Moved assistant window to {target_mon.label}.")

    def _toggle_borderless(self) -> None:
        self.root.overrideredirect(bool(self.borderless_var.get()))
        self.root.attributes("-topmost", bool(self.always_on_top_var.get()))

    def _toggle_always_on_top(self) -> None:
        self.root.attributes("-topmost", bool(self.always_on_top_var.get()))

    def _start_window_drag(self, event: tk.Event) -> None:
        self._drag_offset_x = event.x_root - self.root.winfo_x()
        self._drag_offset_y = event.y_root - self.root.winfo_y()

    def _on_window_drag(self, event: tk.Event) -> None:
        new_x = event.x_root - self._drag_offset_x
        new_y = event.y_root - self._drag_offset_y
        self.root.geometry(f"+{new_x}+{new_y}")

    def _on_close(self) -> None:
        self.live_session.stop()
        if self._recorder is not None:
            try:
                self._recorder.finalize()
            except Exception:
                pass
            self._recorder = None
        self.scanner.close()
        self.root.destroy()

    def toggle_recording(self) -> None:
        """Toggles golden-frame draft recording on/off with live counter and zero-frame warning."""
        if self._recording_active and self._recorder is not None:
            out_dir = self._recorder.finalize()
            saved = self._recorder.saved_frame_count
            self._recorder = None
            self._recording_active = False
            self.record_btn.configure(text="📹 Record Draft", style="Action.TButton")
            if saved == 0:
                self.scan_status_var.set(
                    f"⚠ Recording stopped with 0 frames saved ({out_dir}). Ensure Live Scan is active and Dota 2 is visible."
                )
            else:
                self.scan_status_var.set(f"Saved draft recording ({saved} keyframes) to {out_dir}")
        else:
            from src.recorder import DraftSessionRecorder

            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_dir = Path("data") / "cache" / "recordings" / f"session_{stamp}"
            self._recorder = DraftSessionRecorder(output_dir=out_dir, max_frames=400)
            self._recording_active = True
            self.record_btn.configure(text="⏹ Stop Recording (0 frames)", style="Stop.TButton")
            if not self.live_session.is_running:
                self.toggle_live_scan()
                self.scan_status_var.set(f"Recording golden frames + Live Scan started -> {out_dir}")
            else:
                self.scan_status_var.set(f"Recording golden frames to {out_dir} (max 400 frames).")

    def _build_draft_tab(self) -> None:
        paned = ttk.PanedWindow(self.draft_tab, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, pady=6)

        left_panel = ttk.Frame(paned, style="Panel.TFrame", padding=10)
        paned.add(left_panel, weight=2)

        right_panel = ttk.Frame(paned, style="Panel.TFrame", padding=10)
        paned.add(right_panel, weight=3)

        # --- LEFT PANEL CONTENTS ---
        side_row = ttk.Frame(left_panel, style="Panel.TFrame")
        side_row.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(side_row, text="Allied Squad (5 Slots)", style="SubHeader.TLabel").pack(side=tk.LEFT)

        side_select_frame = ttk.Frame(side_row, style="Panel.TFrame")
        side_select_frame.pack(side=tk.RIGHT)
        ttk.Label(side_select_frame, text="Team Side:", style="Panel.TLabel").pack(side=tk.LEFT, padx=(0, 6))
        side_cb = ttk.Combobox(
            side_select_frame,
            textvariable=self.team_side_var,
            values=["Radiant", "Dire"],
            width=10,
            state="readonly",
        )
        side_cb.pack(side=tk.LEFT)
        side_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_draft_ui_changed())

        self.slot_player_vars: List[tk.StringVar] = []
        self.slot_pos_vars: List[tk.StringVar] = []
        self.slot_hero_vars: List[tk.StringVar] = []
        self.slot_hover_vars: List[tk.StringVar] = []
        self.slot_player_cbs: List[ttk.Combobox] = []

        player_choices = self._get_player_dropdown_choices()
        pos_choices = ["Auto"] + [f"Pos {k} ({LANE_POSITIONS[k]['lane']})" for k in (1, 2, 3, 4, 5)]

        slots_container = ttk.Frame(left_panel, style="Panel.TFrame")
        slots_container.pack(fill=tk.X, pady=(0, 10))

        for idx in range(5):
            card = tk.Frame(
                slots_container,
                bg=BG_CARD,
                highlightbackground=BORDER_COLOR,
                highlightthickness=1,
                padx=8,
                pady=6,
            )
            card.pack(fill=tk.X, pady=3)

            top_r = tk.Frame(card, bg=BG_CARD)
            top_r.pack(fill=tk.X)

            tk.Label(
                top_r,
                text=f"Slot {idx + 1}",
                bg=BG_CARD,
                fg=ACCENT_GOLD,
                font=("Segoe UI", 9, "bold"),
                width=6,
                anchor="w",
            ).pack(side=tk.LEFT)

            p_var = tk.StringVar(
                value=player_choices[idx + 1] if (idx + 1) < len(player_choices) else player_choices[0]
            )
            self.slot_player_vars.append(p_var)
            p_cb = ttk.Combobox(top_r, textvariable=p_var, values=player_choices, width=22, state="readonly")
            p_cb.pack(side=tk.LEFT, padx=(4, 8))
            p_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_draft_ui_changed())
            self.slot_player_cbs.append(p_cb)

            tk.Label(top_r, text="Role:", bg=BG_CARD, fg=FG_SECONDARY, font=("Segoe UI", 9)).pack(side=tk.LEFT)
            pos_var = tk.StringVar(value="Auto")
            self.slot_pos_vars.append(pos_var)
            pos_cb = ttk.Combobox(top_r, textvariable=pos_var, values=pos_choices, width=18, state="readonly")
            pos_cb.pack(side=tk.LEFT, padx=(4, 0))
            pos_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_draft_ui_changed())

            bot_r = tk.Frame(card, bg=BG_CARD)
            bot_r.pack(fill=tk.X, pady=(5, 0))

            tk.Label(bot_r, text="Locked Pick:", bg=BG_CARD, fg=FG_SECONDARY, font=("Segoe UI", 9)).pack(side=tk.LEFT)
            h_var = tk.StringVar(value="-- Unpicked --")
            self.slot_hero_vars.append(h_var)
            h_cb = ttk.Combobox(bot_r, textvariable=h_var, values=self._hero_choices_with_none, width=19)
            h_cb.pack(side=tk.LEFT, padx=(4, 10))
            h_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_draft_ui_changed())
            h_cb.bind("<Return>", lambda _e: self._on_draft_ui_changed())

            tk.Label(bot_r, text="Hover:", bg=BG_CARD, fg=FG_SECONDARY, font=("Segoe UI", 9)).pack(side=tk.LEFT)
            hov_var = tk.StringVar(value="-- Unpicked --")
            self.slot_hover_vars.append(hov_var)
            hov_cb = ttk.Combobox(bot_r, textvariable=hov_var, values=self._hero_choices_with_none, width=16)
            hov_cb.pack(side=tk.LEFT, padx=(4, 0))
            hov_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_draft_ui_changed())
            hov_cb.bind("<Return>", lambda _e: self._on_draft_ui_changed())

        # Still Needed Lane Positions Indicator
        needed_box = tk.Frame(
            left_panel,
            bg=BG_CARD,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
            padx=10,
            pady=8,
        )
        needed_box.pack(fill=tk.X, pady=(4, 10))
        tk.Label(
            needed_box,
            text="STILL NEEDED LANE POSITIONS:",
            bg=BG_CARD,
            fg=ACCENT_GOLD,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        ).pack(fill=tk.X)
        self.needed_lanes_lbl = tk.Label(
            needed_box,
            text="Pos 1 (Safe)  •  Pos 2 (Mid)  •  Pos 3 (Off)  •  Pos 4 (Roam/Off Sup)  •  Pos 5 (Hard Sup)",
            bg=BG_CARD,
            fg=ACCENT_GREEN,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            wraplength=460,
            justify="left",
        )
        self.needed_lanes_lbl.pack(fill=tk.X, pady=(4, 0))

        # Enemy Picked Heroes Section
        ttk.Label(left_panel, text="Enemy Picked Heroes (Live Counter-Pick Input)", style="SubHeader.TLabel").pack(
            anchor="w", pady=(4, 6)
        )
        enemy_frame = tk.Frame(
            left_panel,
            bg=BG_CARD,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
            padx=8,
            pady=8,
        )
        enemy_frame.pack(fill=tk.X)

        self.enemy_hero_vars: List[tk.StringVar] = []
        for e_idx in range(5):
            erow = tk.Frame(enemy_frame, bg=BG_CARD)
            erow.pack(fill=tk.X, pady=2)
            tk.Label(
                erow,
                text=f"Enemy {e_idx + 1}:",
                bg=BG_CARD,
                fg=ACCENT_RED,
                font=("Segoe UI", 9, "bold"),
                width=9,
                anchor="w",
            ).pack(side=tk.LEFT)
            ev = tk.StringVar(value="-- Unpicked --")
            self.enemy_hero_vars.append(ev)
            ecb = ttk.Combobox(erow, textvariable=ev, values=self._hero_choices_with_none, width=26)
            ecb.pack(side=tk.LEFT, padx=4)
            ecb.bind("<<ComboboxSelected>>", lambda _e: self._on_draft_ui_changed())
            ecb.bind("<Return>", lambda _e: self._on_draft_ui_changed())

        # Banned Hero List Section (Persistent Saved Ban List + Live Match Bans)
        ban_hdr_row = ttk.Frame(left_panel, style="Panel.TFrame")
        ban_hdr_row.pack(fill=tk.X, pady=(8, 4))
        ttk.Label(ban_hdr_row, text="🚫 Banned Hero List (Saved & Match Bans)", style="SubHeader.TLabel").pack(
            side=tk.LEFT
        )
        self.persist_bans_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            ban_hdr_row,
            text="Save to Persistent List",
            variable=self.persist_bans_var,
            bg=BG_PANEL,
            fg=FG_SECONDARY,
            selectcolor=BG_INPUT,
            activebackground=BG_PANEL,
            activeforeground=ACCENT_GOLD,
            font=("Segoe UI", 8, "bold"),
        ).pack(side=tk.RIGHT)

        ban_frame = tk.Frame(
            left_panel,
            bg=BG_CARD,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
            padx=8,
            pady=6,
        )
        ban_frame.pack(fill=tk.BOTH, expand=True)

        ban_ctrl = tk.Frame(ban_frame, bg=BG_CARD)
        ban_ctrl.pack(fill=tk.X, pady=(0, 4))

        self.ban_add_var = tk.StringVar(value=self._hero_names_sorted[0])
        ban_cb = ttk.Combobox(ban_ctrl, textvariable=self.ban_add_var, values=self._hero_names_sorted, width=18)
        ban_cb.pack(side=tk.LEFT, padx=(0, 6))
        ban_cb.bind("<Return>", lambda _e: self._add_ban_from_ui())

        tk.Button(
            ban_ctrl,
            text="+ Ban Hero",
            bg=ACCENT_RED,
            fg="#ffffff",
            activebackground="#ff6b63",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=2,
            command=self._add_ban_from_ui,
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            ban_ctrl,
            text="Remove Selected",
            bg=BG_INPUT,
            fg=FG_PRIMARY,
            activebackground=ACCENT_BLUE,
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 8),
            padx=6,
            pady=2,
            command=self._remove_selected_ban,
        ).pack(side=tk.LEFT, padx=2)

        tk.Button(
            ban_ctrl,
            text="Clear All",
            bg=BG_INPUT,
            fg=FG_SECONDARY,
            activebackground=ACCENT_RED,
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 8),
            padx=6,
            pady=2,
            command=self._clear_all_bans,
        ).pack(side=tk.RIGHT, padx=2)

        list_container = tk.Frame(ban_frame, bg=BG_CARD)
        list_container.pack(fill=tk.BOTH, expand=True)
        self.ban_listbox = tk.Listbox(
            list_container,
            bg=BG_INPUT,
            fg="#ff9492",
            selectbackground=ACCENT_RED,
            selectforeground="#ffffff",
            font=("Segoe UI", 9, "bold"),
            height=4,
            borderwidth=0,
            highlightthickness=0,
        )
        ban_sb = ttk.Scrollbar(list_container, orient="vertical", command=self.ban_listbox.yview)
        self.ban_listbox.configure(yscrollcommand=ban_sb.set)
        self.ban_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        ban_sb.pack(side=tk.RIGHT, fill=tk.Y)

        # Initialize draft_state.banned_heroes from persistent ban list
        self.draft_state.banned_heroes = list(self.data_provider.banned_heroes)
        self._refresh_ban_listbox()

        # --- RIGHT PANEL CONTENTS ---
        header_r = ttk.Frame(right_panel, style="Panel.TFrame")
        header_r.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(
            header_r,
            text="Live Squad Role & Hero Recommendations (Continually Updated as Heroes Are Drafted)",
            style="SubHeader.TLabel",
        ).pack(side=tk.LEFT)

        tk.Button(
            header_r,
            text="📊 How Scoring Works",
            bg=BG_INPUT,
            fg=ACCENT_GOLD,
            activebackground=ACCENT_BLUE,
            activeforeground=FG_PRIMARY,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=2,
            command=lambda: self.notebook.select(self.algo_tab),
        ).pack(side=tk.RIGHT)

        weights_strip = tk.Frame(right_panel, bg="#162130", padx=8, pady=4, highlightbackground=BORDER_COLOR, highlightthickness=1)
        weights_strip.pack(fill=tk.X, pady=(0, 6))
        tk.Label(
            weights_strip,
            text=(
                "WEIGHTED ALGORITHM:   30% Player Turbo Comfort (Dotabuff)   •   "
                "25% Needed Lane Fit (Pos 1-5)   •   25% Team Synergy & Enemy Counters   •   "
                "20% Active Patch Legend Turbo WR"
            ),
            bg="#162130",
            fg=FG_SECONDARY,
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        ).pack(fill=tk.X)

        self.squad_cards_frame = ttk.Frame(right_panel, style="Panel.TFrame")
        self.squad_cards_frame.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(
            right_panel,
            text="Detailed Candidate Breakdown (Double-click a row to lock that hero for the teammate):",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(2, 4))

        tree_frame = ttk.Frame(right_panel, style="Panel.TFrame")
        tree_frame.pack(fill=tk.BOTH, expand=True)

        cols = ("player", "role", "hero", "score", "comfort", "meta_wr", "reasons")
        self.rec_tree = ttk.Treeview(tree_frame, columns=cols, show="headings", selectmode="browse")
        self.rec_tree.heading("player", text="Teammate")
        self.rec_tree.heading("role", text="Needed Lane")
        self.rec_tree.heading("hero", text="Recommended Hero")
        self.rec_tree.heading("score", text="Score")
        self.rec_tree.heading("comfort", text="Player Turbo History")
        self.rec_tree.heading("meta_wr", text="Legend Turbo WR")
        self.rec_tree.heading("reasons", text="Synergy / Complement / Counter Breakdown")

        self.rec_tree.column("player", width=115, anchor="w")
        self.rec_tree.column("role", width=115, anchor="w")
        self.rec_tree.column("hero", width=130, anchor="w")
        self.rec_tree.column("score", width=65, anchor="center")
        self.rec_tree.column("comfort", width=145, anchor="center")
        self.rec_tree.column("meta_wr", width=115, anchor="center")
        self.rec_tree.column("reasons", width=360, anchor="w")

        vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.rec_tree.yview)
        self.rec_tree.configure(yscrollcommand=vsb.set)
        self.rec_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        self.rec_tree.bind("<Double-1>", self._on_tree_double_click)

    def _build_roster_tab(self) -> None:
        top_info = ttk.Frame(self.roster_tab, style="Panel.TFrame", padding=12)
        top_info.pack(fill=tk.X, pady=(6, 6))

        ttk.Label(
            top_info,
            text="Fixed 9-Player Roster & Dotabuff Configuration",
            style="SubHeader.TLabel",
        ).pack(anchor="w")
        ttk.Label(
            top_info,
            text=(
                "Configure your 9 players below. Enter each player's in-game display name, optional OCR aliases, "
                "Dotabuff profile URL (or Steam32 Friend ID), preferred lane positions (1..5), and Turbo hero pool."
            ),
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(2, 6))

        btn_bar = ttk.Frame(top_info, style="Panel.TFrame")
        btn_bar.pack(fill=tk.X)

        ttk.Button(
            btn_bar,
            text="💾 Save All 9 Players",
            style="Gold.TButton",
            command=self.save_roster_from_ui,
        ).pack(side=tk.LEFT, padx=(0, 8))

        ttk.Button(
            btn_bar,
            text="🌐 Sync All Configured Dotabuff / OpenDota Profiles (Turbo)",
            style="Action.TButton",
            command=self.sync_all_players_async,
        ).pack(side=tk.LEFT)

        roster_grid = ttk.Frame(self.roster_tab, style="Panel.TFrame", padding=10)
        roster_grid.pack(fill=tk.BOTH, expand=True)

        self.roster_name_vars: List[tk.StringVar] = []
        self.roster_alias_vars: List[tk.StringVar] = []
        self.roster_url_vars: List[tk.StringVar] = []
        self.roster_roles_vars: List[tk.StringVar] = []
        self.roster_heroes_vars: List[tk.StringVar] = []

        headers = [
            ("Slot", 5),
            ("Player Name (In-Game)", 18),
            ("OCR Aliases (comma-sep)", 18),
            ("Dotabuff URL or Friend ID", 28),
            ("Pref Roles (e.g. 1,2,3)", 14),
            ("Signature Turbo Heroes (Hero:Games:Wins, ...)", 42),
        ]
        hdr_row = ttk.Frame(roster_grid, style="Panel.TFrame")
        hdr_row.pack(fill=tk.X, pady=(0, 4))
        for text, width_ch in headers:
            tk.Label(
                hdr_row,
                text=text,
                bg=BG_PANEL,
                fg=ACCENT_GOLD,
                font=("Segoe UI", 9, "bold"),
                width=width_ch,
                anchor="w",
            ).pack(side=tk.LEFT, padx=4)

        for i in range(MAX_MAPPED_PLAYERS):
            player = self.data_provider.players[i]
            row = tk.Frame(
                roster_grid,
                bg=BG_CARD,
                padx=6,
                pady=6,
                highlightbackground=BORDER_COLOR,
                highlightthickness=1,
            )
            row.pack(fill=tk.X, pady=3)

            tk.Label(
                row,
                text=f"#{player.slot_id}",
                bg=BG_CARD,
                fg=ACCENT_GOLD,
                font=("Segoe UI", 10, "bold"),
                width=4,
                anchor="w",
            ).pack(side=tk.LEFT, padx=4)

            n_var = tk.StringVar(value=player.name)
            self.roster_name_vars.append(n_var)
            tk.Entry(row, textvariable=n_var, bg=BG_INPUT, fg=FG_PRIMARY, insertbackground=FG_PRIMARY, width=20).pack(
                side=tk.LEFT, padx=4
            )

            a_var = tk.StringVar(value=", ".join(player.aliases))
            self.roster_alias_vars.append(a_var)
            tk.Entry(row, textvariable=a_var, bg=BG_INPUT, fg=FG_PRIMARY, insertbackground=FG_PRIMARY, width=20).pack(
                side=tk.LEFT, padx=4
            )

            u_var = tk.StringVar(
                value=player.dotabuff_url_or_id or (str(player.account_id) if player.account_id else "")
            )
            self.roster_url_vars.append(u_var)
            tk.Entry(row, textvariable=u_var, bg=BG_INPUT, fg=FG_PRIMARY, insertbackground=FG_PRIMARY, width=30).pack(
                side=tk.LEFT, padx=4
            )

            r_var = tk.StringVar(value=",".join(str(r) for r in player.preferred_roles))
            self.roster_roles_vars.append(r_var)
            tk.Entry(row, textvariable=r_var, bg=BG_INPUT, fg=FG_PRIMARY, insertbackground=FG_PRIMARY, width=15).pack(
                side=tk.LEFT, padx=4
            )

            hero_summary = ", ".join(
                f"{st.hero_name}:{st.games}:{st.wins}"
                for st in sorted(player.hero_stats.values(), key=lambda s: s.games, reverse=True)[:8]
            )
            h_var = tk.StringVar(value=hero_summary)
            self.roster_heroes_vars.append(h_var)
            tk.Entry(row, textvariable=h_var, bg=BG_INPUT, fg=FG_PRIMARY, insertbackground=FG_PRIMARY, width=48).pack(
                side=tk.LEFT, padx=4, fill=tk.X, expand=True
            )

    def _build_algo_tab(self) -> None:
        """Builds the 'Weighted Algorithm & Scoring Guide' tab inside the tool."""
        container = ttk.Frame(self.algo_tab, style="Panel.TFrame", padding=14)
        container.pack(fill=tk.BOTH, expand=True, pady=6)

        ttk.Label(
            container,
            text="📊 Weighted Hero & Role Recommendation Algorithm (Legend Tier · Turbo Mode)",
            style="SubHeader.TLabel",
        ).pack(anchor="w", pady=(0, 8))

        canvas = tk.Canvas(container, bg=BG_PANEL, highlightthickness=0)
        scrollbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        scroll_frame = ttk.Frame(canvas, style="Panel.TFrame")

        scroll_frame.bind(
            "<Configure>",
            lambda _e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.create_window((0, 0), window=scroll_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        for title, body in self.engine.get_algorithm_guide_sections():
            card = tk.Frame(
                scroll_frame,
                bg=BG_CARD,
                highlightbackground=BORDER_COLOR,
                highlightthickness=1,
                padx=14,
                pady=10,
            )
            card.pack(fill=tk.X, pady=5, padx=4)

            tk.Label(
                card,
                text=title,
                bg=BG_CARD,
                fg=ACCENT_GOLD,
                font=("Segoe UI", 10, "bold"),
                anchor="w",
            ).pack(fill=tk.X, pady=(0, 4))

            tk.Label(
                card,
                text=body,
                bg=BG_CARD,
                fg=FG_PRIMARY,
                font=("Consolas", 9),
                justify="left",
                anchor="w",
            ).pack(fill=tk.X)

    def _get_player_dropdown_choices(self) -> List[str]:
        choices = ["-- Unmapped / Random --"]
        for p in self.data_provider.players:
            choices.append(f"[{p.slot_id}] {p.name}")
        return choices

    def _run_startup_verification_async(self) -> None:
        self.startup_status_var.set(
            "⏳ Verifying Active Patch, Legend-Tier Turbo Win Rates & 9 Player Profiles..."
        )

        def worker() -> None:
            res = self.data_provider.confirm_startup_up_to_date(check_network=True, timeout=3.5)
            self.root.after(0, lambda: self._on_startup_check_complete(res.status_message))

        threading.Thread(target=worker, daemon=True).start()

    def _on_startup_check_complete(self, message: str) -> None:
        self.startup_status_var.set(message)
        for i, p in enumerate(self.data_provider.players):
            self.roster_name_vars[i].set(p.name)
            self.roster_alias_vars[i].set(", ".join(p.aliases))
            self.roster_url_vars[i].set(p.dotabuff_url_or_id)
            self.roster_roles_vars[i].set(",".join(str(r) for r in p.preferred_roles))
            hero_summary = ", ".join(
                f"{st.hero_name}:{st.games}:{st.wins}"
                for st in sorted(p.hero_stats.values(), key=lambda s: s.games, reverse=True)[:8]
            )
            self.roster_heroes_vars[i].set(hero_summary)
        self._sync_draft_state_to_ui()
        self.refresh_recommendations()

    def _sync_ui_to_draft_state(self) -> None:
        """Reads current dropdown selections into self.draft_state."""
        self.draft_state.team_side = self.team_side_var.get()

        for i in range(5):
            slot = self.draft_state.allied_slots[i]
            p_str = self.slot_player_vars[i].get()
            if p_str.startswith("[") and "]" in p_str:
                try:
                    pid = int(p_str.split("]")[0].replace("[", "").strip())
                    slot.player_slot_id = pid
                    matched_p = next((p for p in self.data_provider.players if p.slot_id == pid), None)
                    slot.detected_name = matched_p.name if matched_p else f"Player {pid}"
                except ValueError:
                    slot.player_slot_id = None
            else:
                slot.player_slot_id = None
                slot.detected_name = f"Teammate {i + 1}"

            pos_str = self.slot_pos_vars[i].get()
            if pos_str.startswith("Pos "):
                try:
                    slot.assigned_position = int(pos_str.split(" ")[1])
                except ValueError:
                    slot.assigned_position = None
            else:
                slot.assigned_position = None

            hero_str = self.slot_hero_vars[i].get().strip()
            slot.locked_hero = hero_str if hero_str in HERO_BY_NAME else None

            hov_str = self.slot_hover_vars[i].get().strip()
            slot.hovered_hero = hov_str if hov_str in HERO_BY_NAME else None

        enemies: List[str] = []
        for ev in self.enemy_hero_vars:
            ename = ev.get().strip()
            if ename in HERO_BY_NAME and ename not in enemies:
                enemies.append(ename)
        self.draft_state.enemy_heroes = enemies

    def _sync_draft_state_to_ui(self) -> None:
        """Updates UI dropdowns after a screen scan tick or reset."""
        self.team_side_var.set(self.draft_state.team_side)
        player_choices = self._get_player_dropdown_choices()

        for i, slot in enumerate(self.draft_state.allied_slots):
            self.slot_player_cbs[i]["values"] = player_choices
            if slot.player_slot_id:
                target_prefix = f"[{slot.player_slot_id}]"
                chosen = next((c for c in player_choices if c.startswith(target_prefix)), player_choices[0])
                self.slot_player_vars[i].set(chosen)
            else:
                self.slot_player_vars[i].set(player_choices[0])

            if slot.assigned_position in (1, 2, 3, 4, 5):
                k = slot.assigned_position
                self.slot_pos_vars[i].set(f"Pos {k} ({LANE_POSITIONS[k]['lane']})")
            else:
                self.slot_pos_vars[i].set("Auto")

            self.slot_hero_vars[i].set(slot.locked_hero if slot.locked_hero else "-- Unpicked --")
            self.slot_hover_vars[i].set(slot.hovered_hero if slot.hovered_hero else "-- Unpicked --")

        for i in range(5):
            if i < len(self.draft_state.enemy_heroes):
                self.enemy_hero_vars[i].set(self.draft_state.enemy_heroes[i])
            else:
                self.enemy_hero_vars[i].set("-- Unpicked --")

        self._refresh_ban_listbox()

    def _refresh_ban_listbox(self) -> None:
        """Refreshes the Banned Hero List UI showing both persistent bans and live match bans."""
        self.ban_listbox.delete(0, tk.END)
        combined_bans: List[str] = []
        for h in self.data_provider.banned_heroes:
            if h not in combined_bans:
                combined_bans.append(h)
        for h in self.draft_state.banned_heroes:
            if h not in combined_bans:
                combined_bans.append(h)
        self.draft_state.banned_heroes = combined_bans
        for h in combined_bans:
            tag = "[Saved Ban]" if h in self.data_provider.banned_heroes else "[Match Ban]"
            self.ban_listbox.insert(tk.END, f"🚫 {h}  {tag}")

    def _add_ban_from_ui(self) -> None:
        hero_name = self.ban_add_var.get().strip()
        if hero_name not in HERO_BY_NAME:
            return
        if hero_name not in self.draft_state.banned_heroes:
            self.draft_state.banned_heroes.append(hero_name)
        if bool(self.persist_bans_var.get()):
            self.data_provider.add_banned_hero(hero_name)
        self._refresh_ban_listbox()
        self.refresh_recommendations()
        self.scan_status_var.set(f"🚫 Added {hero_name} to Banned Hero List (excluded from all recommendations).")

    def _remove_selected_ban(self) -> None:
        sel = self.ban_listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        if 0 <= idx < len(self.draft_state.banned_heroes):
            removed_hero = self.draft_state.banned_heroes.pop(idx)
            self.data_provider.remove_banned_hero(removed_hero)
            self._refresh_ban_listbox()
            self.refresh_recommendations()
            self.scan_status_var.set(f"Removed {removed_hero} from Banned Hero List.")

    def _clear_all_bans(self) -> None:
        self.draft_state.banned_heroes = []
        if bool(self.persist_bans_var.get()):
            self.data_provider.clear_banned_heroes()
        self._refresh_ban_listbox()
        self.refresh_recommendations()
        self.scan_status_var.set("Cleared Banned Hero List.")

    def _on_draft_ui_changed(self) -> None:
        self._sync_ui_to_draft_state()
        self.refresh_recommendations()

    def _apply_squad_plan_to_ui(self, squad_plan: List[SquadSlotAssignment]) -> None:
        needed = self.engine.get_still_needed_positions(self.draft_state)
        if needed:
            needed_txt = "  •  ".join(LANE_POSITIONS[p]["short"] for p in needed)
            self.needed_lanes_lbl.configure(text=needed_txt, fg=ACCENT_GREEN)
        else:
            self.needed_lanes_lbl.configure(text="All 5 Lane Positions Filled!", fg=ACCENT_GOLD)
        self._render_squad_cards(squad_plan)
        self._render_detailed_tree(squad_plan)

    def refresh_recommendations(self) -> None:
        """Recomputes optimal squad lane assignments and hero recommendations and updates the UI."""
        squad_plan = self.engine.build_optimal_squad_plan(self.draft_state, top_k_per_player=4)
        self._apply_squad_plan_to_ui(squad_plan)

    def _render_squad_cards(self, squad_plan: List[SquadSlotAssignment]) -> None:
        for child in self.squad_cards_frame.winfo_children():
            child.destroy()

        for assignment in squad_plan:
            card = tk.Frame(
                self.squad_cards_frame,
                bg=BG_CARD,
                highlightbackground=BORDER_COLOR,
                highlightthickness=1,
                padx=10,
                pady=6,
            )
            card.pack(fill=tk.X, pady=3)

            pos_label = LANE_POSITIONS[assignment.recommended_position]["short"]

            left_info = tk.Frame(card, bg=BG_CARD)
            left_info.pack(side=tk.LEFT, fill=tk.Y)

            tk.Label(
                left_info,
                text=f"Slot {assignment.team_slot_index + 1}: {assignment.player_name}",
                bg=BG_CARD,
                fg=FG_PRIMARY,
                font=("Segoe UI", 10, "bold"),
                width=22,
                anchor="w",
            ).pack(anchor="w")

            tk.Label(
                left_info,
                text=f"Assigned Role: {pos_label}",
                bg=BG_CARD,
                fg=ACCENT_GOLD,
                font=("Segoe UI", 9, "bold"),
                anchor="w",
            ).pack(anchor="w")

            right_picks = tk.Frame(card, bg=BG_CARD)
            right_picks.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(12, 0))

            if assignment.is_locked and assignment.locked_hero:
                tk.Label(
                    right_picks,
                    text=f"✔ LOCKED IN: {assignment.locked_hero}",
                    bg="#173322",
                    fg=ACCENT_GREEN,
                    font=("Segoe UI", 10, "bold"),
                    padx=10,
                    pady=4,
                ).pack(side=tk.LEFT)
            else:
                for rank_idx, rec in enumerate(assignment.top_recommendations[:3]):
                    badge_bg = "#1e3a29" if rank_idx == 0 else BG_INPUT
                    badge_fg = "#7ee787" if rank_idx == 0 else FG_PRIMARY
                    btn_text = (
                        f"#{rank_idx + 1} {rec.hero_name} ({rec.total_score:.0f} pts | "
                        f"Meta {rec.legend_turbo_wr:.1f}%)"
                    )
                    slot_i = assignment.team_slot_index
                    hero_n = rec.hero_name
                    pos_n = assignment.recommended_position
                    tk.Button(
                        right_picks,
                        text=btn_text,
                        bg=badge_bg,
                        fg=badge_fg,
                        activebackground=ACCENT_BLUE,
                        activeforeground=FG_PRIMARY,
                        relief="flat",
                        font=("Segoe UI", 9, "bold" if rank_idx == 0 else "normal"),
                        padx=8,
                        pady=4,
                        command=lambda s=slot_i, h=hero_n, p=pos_n: self._lock_hero_for_slot(s, h, p),
                    ).pack(side=tk.LEFT, padx=4)

    def _render_detailed_tree(self, squad_plan: List[SquadSlotAssignment]) -> None:
        for item in self.rec_tree.get_children():
            self.rec_tree.delete(item)

        self._tree_row_metadata: Dict[str, tuple] = {}
        for assignment in squad_plan:
            if assignment.is_locked:
                continue
            pos_short = LANE_POSITIONS[assignment.recommended_position]["short"]
            for rec in assignment.top_recommendations:
                if rec.player_games > 0:
                    comfort_str = f"{rec.player_wr:.0f}% ({rec.player_games}g Turbo)"
                else:
                    comfort_str = "Flex / Role Fit"
                meta_str = f"{rec.legend_turbo_wr:.1f}% WR"
                reasons_str = " • ".join(rec.reasons[:3])
                row_id = self.rec_tree.insert(
                    "",
                    tk.END,
                    values=(
                        assignment.player_name,
                        pos_short,
                        rec.hero_name,
                        f"{rec.total_score:.1f}",
                        comfort_str,
                        meta_str,
                        reasons_str,
                    ),
                )
                self._tree_row_metadata[row_id] = (
                    assignment.team_slot_index,
                    rec.hero_name,
                    assignment.recommended_position,
                )

    def _on_tree_double_click(self, _event: tk.Event) -> None:
        sel = self.rec_tree.selection()
        if not sel:
            return
        meta = self._tree_row_metadata.get(sel[0])
        if meta:
            slot_idx, hero_name, pos = meta
            self._lock_hero_for_slot(slot_idx, hero_name, pos)

    def _lock_hero_for_slot(self, slot_index: int, hero_name: str, position: int) -> None:
        self.draft_state.allied_slots[slot_index].locked_hero = hero_name
        self.draft_state.allied_slots[slot_index].assigned_position = position
        self._sync_draft_state_to_ui()
        self.refresh_recommendations()

    # --- 3-MINUTE CONTINUOUS LIVE SCAN & PROGRESSION ---

    def toggle_live_scan(self) -> None:
        """Starts or stops the 3-minute (180s) live continuous draft scanner."""
        if self.live_session.is_running:
            self.live_session.stop()
            self.live_scan_btn.configure(text="🔍 START 3-MIN LIVE SCAN", style="Scan.TButton")
            return

        mon_idx = self._get_selected_monitor_index()
        self.live_scan_btn.configure(text="⏹ STOP LIVE SCAN (3:00)", style="Stop.TButton")
        self.live_progress_var.set(0.0)
        self.scan_status_var.set(
            "🟢 LIVE SCANNING (3:00 window) — Continually updating recommendations as heroes are drafted..."
        )

        self.live_session.start(
            mapped_players=self.data_provider.players,
            get_draft_state=lambda: self.draft_state,
            on_tick=lambda draft, res: self.root.after(0, lambda: self._on_live_scan_tick(draft, res)),
            on_complete=lambda msg: self.root.after(0, lambda: self._on_live_scan_complete(msg)),
            monitor_index=mon_idx,
            get_recorder=lambda: self._recorder,
        )

    def run_demo_progressive_live_scan(self) -> None:
        """Simulates a live multi-stage draft where allies and enemies pick heroes over time,
        demonstrating the continuous live recommender updates."""
        if self.live_session.is_running:
            self.live_session.stop()

        self.reset_draft()
        self.live_scan_btn.configure(text="⏹ STOP LIVE SCAN", style="Stop.TButton")
        self.live_progress_var.set(0.0)

        # Define progressive draft stages across steps
        stages = [
            # Step 1: Lobby names detected + Slot 1 hovering Juggernaut, Enemy picks Sniper
            ({"locked": {}, "hover": {0: "Juggernaut"}, "enemies": ["Sniper"]}),
            # Step 2: Slot 1 locks Juggernaut, Enemy picks Phantom Lancer
            ({"locked": {0: "Juggernaut"}, "hover": {2: "Axe"}, "enemies": ["Sniper", "Phantom Lancer"]}),
            # Step 3: Slot 3 locks Axe (counters PL!), Enemy picks Huskar
            ({"locked": {0: "Juggernaut", 2: "Axe"}, "hover": {}, "enemies": ["Sniper", "Phantom Lancer", "Huskar"]}),
            # Step 4: Slot 4 locks Spirit Breaker, Enemy picks Zeus
            (
                {
                    "locked": {0: "Juggernaut", 2: "Axe", 3: "Spirit Breaker"},
                    "hover": {},
                    "enemies": ["Sniper", "Phantom Lancer", "Huskar", "Zeus"],
                }
            ),
        ]

        def demo_frame_provider(step: int, _elapsed: float) -> Image.Image:
            stage_idx = min(step - 1, len(stages) - 1)
            st = stages[stage_idx]
            return self.scanner.create_mock_draft_screenshot(
                mapped_players=self.data_provider.players,
                side="Radiant",
                locked_heroes_by_slot=st["locked"],
                hovered_heroes_by_slot=st["hover"],
                enemy_heroes=st["enemies"],
            )

        # Run 4 progressive steps in demo mode
        demo_session = LiveDraftScanSession(
            scanner=self.scanner,
            duration_seconds=20.0,
            interval_seconds=1.5,
            max_steps=4,
        )
        self.live_session = demo_session
        self.live_session.start(
            mapped_players=self.data_provider.players,
            get_draft_state=lambda: self.draft_state,
            on_tick=lambda draft, res: self.root.after(0, lambda: self._on_live_scan_tick(draft, res)),
            on_complete=lambda msg: self.root.after(0, lambda: self._on_live_scan_complete(msg)),
            frame_provider=demo_frame_provider,
            get_recorder=lambda: self._recorder,
        )

    def _on_live_scan_tick(self, updated_draft: DraftState, scan_res: ScanResult) -> None:
        self.draft_state = updated_draft
        self.live_progress_var.set(min(LIVE_SCAN_DURATION_SECONDS, scan_res.elapsed_seconds))

        if getattr(self, "_recording_active", False) and getattr(self, "_recorder", None) is not None:
            self.record_btn.configure(
                text=f"⏹ Stop Recording ({self._recorder.saved_frame_count} frames)"
            )

        rem_m = int(scan_res.remaining_seconds) // 60
        rem_s = int(scan_res.remaining_seconds) % 60
        self.live_timer_var.set(
            f"🟢 Live Scan #{scan_res.step_index} | {rem_m:02d}:{rem_s:02d} left"
        )
        if self.live_session.is_running:
            self.live_scan_btn.configure(text=f"⏹ STOP LIVE SCAN ({rem_m:02d}:{rem_s:02d})")

        if scan_res.new_events:
            events_txt = " | ".join(scan_res.new_events[-2:])
            self.scan_status_var.set(f"⚡ Draft Update: {events_txt}  —  {scan_res.message}")
        else:
            self.scan_status_var.set(f"🟢 Live Monitoring — {scan_res.message}")

        # Gate widget rebuilds & engine recomputation on draft_changed (or initial tick #1)
        if scan_res.draft_changed or scan_res.step_index <= 1:
            t_eng = time.perf_counter()
            squad_plan = self.engine.build_optimal_squad_plan(self.draft_state, top_k_per_player=4)
            scan_res.timings.engine_ms = (time.perf_counter() - t_eng) * 1000.0

            t_ui = time.perf_counter()
            self._sync_draft_state_to_ui()
            self._apply_squad_plan_to_ui(squad_plan)
            scan_res.timings.ui_ms = (time.perf_counter() - t_ui) * 1000.0
        else:
            scan_res.timings.engine_ms = 0.0
            scan_res.timings.ui_ms = 0.0

        scan_res.timings.total_tick_ms = (
            scan_res.timings.capture_ms
            + scan_res.timings.geometry_ms
            + scan_res.timings.banner_ocr_ms
            + scan_res.timings.full_ocr_ms
            + scan_res.timings.portrait_match_ms
            + scan_res.timings.ban_detect_ms
            + scan_res.timings.analyze_ms
            + scan_res.timings.engine_ms
            + scan_res.timings.ui_ms
        )
        self.telemetry_var.set(scan_res.timings.format_compact())

    def _on_live_scan_complete(self, message: str) -> None:
        if self._recording_active and self._recorder is not None:
            self.toggle_recording()
        self.live_scan_btn.configure(text="🔍 START 3-MIN LIVE SCAN", style="Scan.TButton")
        self.live_timer_var.set("Scan Complete (3:00)")
        self.scan_status_var.set(message)
        # Restore standard 3-minute live session configuration
        self.live_session = LiveDraftScanSession(
            scanner=self.scanner,
            duration_seconds=LIVE_SCAN_DURATION_SECONDS,
            interval_seconds=LIVE_SCAN_INTERVAL_SECONDS,
            max_steps=MAX_LIVE_SCAN_STEPS,
        )

    def reset_draft(self) -> None:
        if self.live_session.is_running:
            self.live_session.stop()
        if self._recording_active and self._recorder is not None:
            self.toggle_recording()
        self.scanner.reset_session_state()
        self.draft_state = DraftState(
            team_side=self.team_side_var.get(),
            banned_heroes=list(self.data_provider.banned_heroes),
        )
        for i in range(5):
            if i < len(self.data_provider.players):
                p = self.data_provider.players[i]
                self.draft_state.allied_slots[i].player_slot_id = p.slot_id
                self.draft_state.allied_slots[i].detected_name = p.name
        self.live_progress_var.set(0.0)
        self.live_timer_var.set("Idle (3:00 duration)")
        self._sync_draft_state_to_ui()
        self.scan_status_var.set("Draft reset (saved Ban List preserved). Ready for next 3-minute live Turbo draft scan.")
        self.refresh_recommendations()

    def save_roster_from_ui(self) -> None:
        """Saves all 9 mapped players' names, aliases, Dotabuff IDs, preferred roles, and hero pools."""
        for i in range(MAX_MAPPED_PLAYERS):
            p = self.data_provider.players[i]
            p.name = self.roster_name_vars[i].get().strip() or f"Player {p.slot_id}"
            raw_aliases = self.roster_alias_vars[i].get().strip()
            p.aliases = [a.strip() for a in raw_aliases.split(",") if a.strip()]

            raw_url = self.roster_url_vars[i].get().strip()
            p.dotabuff_url_or_id = raw_url
            p.account_id = parse_steam32_account_id(raw_url)

            raw_roles = self.roster_roles_vars[i].get().strip()
            parsed_roles: List[int] = []
            for part in raw_roles.split(","):
                part = part.strip()
                if part in ("1", "2", "3", "4", "5") and int(part) not in parsed_roles:
                    parsed_roles.append(int(part))
            p.preferred_roles = parsed_roles or [1, 2, 3, 4, 5]

            raw_heroes = self.roster_heroes_vars[i].get().strip()
            if raw_heroes:
                parsed_stats: Dict[str, PlayerHeroStat] = {}
                for token in raw_heroes.split(","):
                    parts = [x.strip() for x in token.split(":")]
                    if len(parts) >= 3:
                        h_name = parts[0]
                        if h_name in HERO_BY_NAME:
                            try:
                                games = max(1, int(parts[1]))
                                wins = max(0, min(games, int(parts[2])))
                                parsed_stats[h_name] = PlayerHeroStat(
                                    hero_name=h_name,
                                    games=games,
                                    wins=wins,
                                    patch_games=games,
                                    patch_wins=wins,
                                )
                            except ValueError:
                                pass
                if parsed_stats:
                    p.hero_stats = parsed_stats

        self.data_provider.save_players()
        self._sync_draft_state_to_ui()
        self.refresh_recommendations()
        self.scan_status_var.set("✔ Saved all 9 mapped players and updated recommendations.")

    def sync_all_players_async(self) -> None:
        self.save_roster_from_ui()
        self.scan_status_var.set("🌐 Syncing Dotabuff / OpenDota Turbo stats for configured players...")

        def worker() -> None:
            synced_count = 0
            for p in self.data_provider.players:
                ok, _ = self.data_provider.sync_player_data(p, timeout=5.0)
                if ok:
                    synced_count += 1
            self.root.after(
                0,
                lambda: self._on_players_synced(
                    f"✔ Sync complete: Updated {synced_count} player profile(s) for Active Patch {self.data_provider.active_patch} (Turbo)."
                ),
            )

        threading.Thread(target=worker, daemon=True).start()

    def _on_players_synced(self, msg: str) -> None:
        for i, p in enumerate(self.data_provider.players):
            hero_summary = ", ".join(
                f"{st.hero_name}:{st.games}:{st.wins}"
                for st in sorted(p.hero_stats.values(), key=lambda s: s.games, reverse=True)[:8]
            )
            self.roster_heroes_vars[i].set(hero_summary)
        self.scan_status_var.set(msg)
        self.refresh_recommendations()


def launch_gui() -> None:
    root = tk.Tk()
    DotaDraftAssistantApp(root)
    root.mainloop()
