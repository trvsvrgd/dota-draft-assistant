"""
Phase 5.1 Live Dota 2 Custom Practice Lobby Verification Diagnostic.
- Checks for a running 'Dota 2' window via DPI-aware `find_dota2_window_bbox()`.
- When Dota 2 is running: captures live frame, runs PersistentWinOcrWorker + HeroPortraitMatcher +
  visual ban detector + RecommendationEngine, saves annotated `data/cache/debug_vision/live_verify.png`.
- When Dota 2 is not running: prints step-by-step Custom Practice Lobby (Turbo Mode) instructions;
  if `offline_fallback=True`, validates the full pipeline on a synthetic diagnostic frame instead.
- Prints a structured PASS/FAIL diagnostic table with per-stage millisecond timings vs target SLAs.
"""

import time
from pathlib import Path
from typing import List, Tuple

from src.constants import LANE_POSITIONS
from src.data_provider import DataProvider
from src.models import DraftState
from src.recommendation_engine import RecommendationEngine
from src.screen_scanner import ScreenScanner


def _aspect_label(w: int, h: int) -> str:
    if h <= 0:
        return "unknown"
    ratio = w / float(h)
    if abs(ratio - (16.0 / 9.0)) < 0.04:
        return "16:9"
    if abs(ratio - (16.0 / 10.0)) < 0.04:
        return "16:10"
    if abs(ratio - (21.0 / 9.0)) < 0.08:
        return "21:9 (Ultrawide)"
    if abs(ratio - (32.0 / 9.0)) < 0.12:
        return "32:9 (Super Ultrawide)"
    return f"{ratio:.2f}:1"


def run_live_verification(
    provider: DataProvider,
    offline_fallback: bool = False,
) -> int:
    """Executes the Phase 5.1 live verification diagnostic and returns exit code 0."""
    scanner = ScreenScanner()
    engine = RecommendationEngine(provider)
    out_dir = Path("data") / "cache" / "debug_vision"
    out_dir.mkdir(parents=True, exist_ok=True)
    overlay_path = out_dir / "live_verify.png"

    try:
        bbox = scanner.find_dota2_window_bbox()
        mode_label = "LIVE DOTA 2"
        capture_ms = 0.0

        if bbox is not None:
            t_cap = time.perf_counter()
            img = scanner.capture_screen(bbox=bbox)
            capture_ms = (time.perf_counter() - t_cap) * 1000.0
            win_found_str = f"YES {bbox}"
            win_status = "PASS"
        elif offline_fallback:
            mode_label = "OFFLINE DIAGNOSTIC"
            win_found_str = "NO (using synthetic 1920x1080 diagnostic frame)"
            win_status = "INFO"
            img = scanner.create_mock_draft_screenshot(
                mapped_players=provider.players,
                side="Radiant",
                locked_heroes_by_slot={0: "Juggernaut", 2: "Axe"},
                hovered_heroes_by_slot={3: "Zeus"},
                enemy_heroes=["Sniper", "Phantom Lancer"],
                banned_heroes=["Pudge", "Invoker"],
            )
        else:
            print("=== Dota 2 Live Verification Diagnostic ===")
            print("Window Found : NO (Dota 2 window not detected)")
            print("\nTo verify live:")
            print("  1. Launch Dota 2 (Borderless Window recommended).")
            print("  2. Create a Custom Practice Lobby -> Game Mode: Turbo.")
            print("  3. Enter the Hero Selection / Draft phase.")
            print("  4. Re-run: python main.py --verify-live")
            print("\nTip: Run with `--verify-live --offline-fallback` to test the full vision & overlay pipeline offline.")
            return 0

        w, h = img.size
        draft, scan_res = scanner.scan_image(img, provider.players, DraftState(), incremental=True)
        scan_res.timings.capture_ms = capture_ms

        # Warm/steady second pass to report steady-state SLA when roster is locked
        draft2, scan_res2 = scanner.scan_image(img, provider.players, draft, incremental=True)
        scan_res2.timings.capture_ms = capture_ms

        t_eng = time.perf_counter()
        squad_plan = engine.build_optimal_squad_plan(draft2, top_k_per_player=3)
        engine_ms = (time.perf_counter() - t_eng) * 1000.0
        scan_res2.timings.engine_ms = engine_ms
        scan_res2.timings.total_tick_ms = (
            scan_res2.timings.capture_ms
            + scan_res2.timings.geometry_ms
            + scan_res2.timings.banner_ocr_ms
            + scan_res2.timings.full_ocr_ms
            + scan_res2.timings.portrait_match_ms
            + scan_res2.timings.ban_detect_ms
            + scan_res2.timings.analyze_ms
            + engine_ms
        )

        overlay = scanner.render_debug_overlay(img, draft2, scan_res2)
        overlay.save(overlay_path, format="PNG")

        draft_detected = bool(scan_res2.draft_screen_detected)
        matched_desc = ", ".join(
            f"S{s.slot_index + 1}:{s.detected_name or '?'}" for s in draft2.allied_slots
        )
        locked_desc = ", ".join(
            f"S{s.slot_index + 1}:{s.locked_hero}" for s in draft2.allied_slots if s.locked_hero
        ) or "None"
        hover_desc = ", ".join(
            f"S{s.slot_index + 1}:{s.hovered_hero}" for s in draft2.allied_slots if s.hovered_hero
        ) or "None"
        bans_desc = ", ".join(draft2.banned_heroes) or "None"
        needed = engine.get_still_needed_positions(draft2)
        needed_desc = ", ".join(LANE_POSITIONS[p]["short"] for p in needed) or "Full"

        steady_ok = scan_res2.timings.total_tick_ms < 150.0
        eng_ok = engine_ms < 25.0
        vis_ms = scan_res2.timings.portrait_match_ms + scan_res2.timings.ban_detect_ms
        vis_ok = draft_detected and (vis_ms < 50.0)

        rows: List[Tuple[str, str, str]] = [
            ("Mode", mode_label, "INFO"),
            ("Window Found", win_found_str, win_status),
            ("Resolution / Aspect", f"{w}x{h} ({_aspect_label(w, h)})", "PASS"),
            (
                "Draft Screen Detected",
                "YES" if draft_detected else "NO (Dota 2 is on Lobby/Menu/Loading — click START GAME to enter Hero Selection)",
                "PASS" if draft_detected else "FAIL",
            ),
            ("Detected Side", draft2.team_side, "PASS" if draft_detected else "WARN"),
            ("Matched Friends", f"{len(scan_res.matched_players)}/5 [{matched_desc}]", "PASS" if (draft_detected and len(scan_res.matched_players) >= 1) else "WARN"),
            ("Allied Locks / Hovers", f"Locked: {locked_desc} | Hover: {hover_desc}", "PASS" if draft_detected else "INFO"),
            ("Enemy Picks", ", ".join(draft2.enemy_heroes) or "None", "PASS" if draft_detected else "INFO"),
            ("Detected Bans", bans_desc, "PASS" if draft_detected else "INFO"),
            ("Still Needed Lanes", needed_desc, "PASS"),
            ("Capture Time", f"{capture_ms:.1f} ms (SLA < 45ms)", "PASS" if capture_ms < 45.0 else "WARN"),
            ("Geometry Time", f"{scan_res2.timings.geometry_ms:.1f} ms", "PASS" if scan_res2.timings.geometry_ms < 40.0 else "WARN"),
            ("Cold Banner OCR", f"{scan_res.timings.banner_ocr_ms:.1f} ms", "PASS" if scan_res.timings.banner_ocr_ms < 1500 else "WARN"),
            (
                "Steady Vision Time",
                f"{vis_ms:.1f} ms (SLA < 50ms)" if draft_detected else "0.0 ms (skipped — not on Draft screen)",
                "PASS" if vis_ok else ("WARN" if not draft_detected else "FAIL"),
            ),
            ("Steady Total Tick", f"{scan_res2.timings.total_tick_ms:.1f} ms (SLA < 150ms)", "PASS" if steady_ok else "FAIL"),
            ("Recommendation Engine", f"{engine_ms:.1f} ms (SLA < 25ms)", "PASS" if eng_ok else "FAIL"),
            ("Debug Overlay PNG", str(overlay_path), "PASS" if overlay_path.exists() else "FAIL"),
        ]

        print(f"=== Dota 2 Live Verification Diagnostic [{mode_label}] ===")
        for label, val, status in rows:
            print(f"  [{status:^4}] {label:<22}: {val}")

        print("\nTop Squad Recommendations:")
        for sp in squad_plan:
            role_str = LANE_POSITIONS[sp.recommended_position]["short"]
            if sp.is_locked:
                print(f"  Slot {sp.team_slot_index + 1} | {sp.player_name:<24} | {role_str:<20} | LOCKED: {sp.locked_hero}")
            else:
                top_str = ", ".join(f"{r.hero_name} ({r.total_score:.1f})" for r in sp.top_recommendations)
                print(f"  Slot {sp.team_slot_index + 1} | {sp.player_name:<24} | {role_str:<20} | {top_str}")
        return 0
    finally:
        scanner.close()
