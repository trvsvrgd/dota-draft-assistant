"""
Main Entry Point for the Dota 2 Live Draft Assistant.
Run `python main.py` to verify startup updates (Active Patch · Legend Tier · Turbo Mode)
and launch the borderless dark-mode desktop draft assistant on your secondary monitor.
"""

import argparse
import sys
import threading
import time

from src.constants import LANE_POSITIONS
from src.data_provider import DataProvider
from src.gui import launch_gui
from src.models import DraftState
from src.recommendation_engine import RecommendationEngine
from src.screen_scanner import LiveDraftScanSession, ScanResult, ScreenScanner


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        description="Dota 2 Live Draft Assistant (Turbo · Legend Tier · Active Patch)"
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Run the startup update verification check and exit.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run a progressive multi-step live draft scan & continuous recommendation demo in terminal.",
    )
    parser.add_argument(
        "--sync-portraits",
        action="store_true",
        help="Download missing canonical hero portraits from Valve CDN into data/cache/hero_portraits/.",
    )
    parser.add_argument(
        "--record",
        nargs="?",
        const="data/cache/recordings/latest",
        default=None,
        help="Record deduplicated draft keyframes & telemetry.jsonl into the given directory.",
    )
    parser.add_argument(
        "--replay",
        type=str,
        default=None,
        help="Replay a recorded draft session directory via ReplayVerifier and print accuracy/latency.",
    )
    parser.add_argument(
        "--record-live",
        nargs="?",
        const="data/cache/recordings/live_cli",
        default=None,
        help="Record deduplicated keyframes directly from a live Dota 2 draft window (capped at 400 frames).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=0,
        help="Optional step ceiling for --record-live (0 = default MAX_LIVE_SCAN_STEPS).",
    )
    parser.add_argument(
        "--debug-vision",
        action="store_true",
        help="Save annotated debug vision overlay PNGs into data/cache/debug_vision/.",
    )
    parser.add_argument(
        "--backtest",
        action="store_true",
        help="Run the historical Turbo draft backtester and weight evaluator.",
    )
    parser.add_argument(
        "--max-matches",
        type=int,
        default=120,
        help="Maximum historical matches for --backtest (hard capped at 200).",
    )
    parser.add_argument(
        "--verify-live",
        action="store_true",
        help="Run diagnostic verification against a live Dota 2 Custom Practice Lobby (Turbo).",
    )
    parser.add_argument(
        "--offline-fallback",
        action="store_true",
        help="Allow --verify-live to run a synthetic self-diagnostic if Dota 2 is not running.",
    )
    parser.add_argument(
        "--gsi-port",
        type=int,
        default=0,
        help="Optional local-only (127.0.0.1) Dota 2 GSI listener port (0 = disabled).",
    )
    args = parser.parse_args()

    provider = DataProvider()
    startup_res = provider.confirm_startup_up_to_date(check_network=True, timeout=3.5)
    print(startup_res.status_message)

    if args.sync_portraits:
        from src.portrait_matcher import HeroPortraitMatcher

        matcher = HeroPortraitMatcher()
        count = matcher.sync_portraits(timeout=4.0, max_heroes=150)
        print(f"Portrait sync complete: downloaded {count} new hero portrait(s) into {matcher.portraits_dir}")
        if not args.demo:
            return 0

    if args.check_only:
        return 0

    if args.replay:
        from pathlib import Path
        from src.replay_verifier import ReplayVerifier

        verifier = ReplayVerifier()
        try:
            metrics = verifier.run_replay(Path(args.replay), provider.players)
            print(metrics.summary())
            if metrics.mismatches:
                print(f"\nMismatches ({len(metrics.mismatches)}):")
                for mm in metrics.mismatches:
                    print(f"  - {mm}")
                return 1
            print("ZERO MISMATCHES")
            return 0
        finally:
            verifier.close()

    if args.record_live:
        from pathlib import Path
        from src.recorder import DraftSessionRecorder
        from src.screen_scanner import MAX_LIVE_SCAN_STEPS

        out_dir = Path(args.record_live)
        step_cap = args.max_steps if args.max_steps and args.max_steps > 0 else MAX_LIVE_SCAN_STEPS
        scanner = ScreenScanner()
        recorder = DraftSessionRecorder(out_dir, max_frames=400, portrait_source="live_capture")
        debug_dir = Path("data/cache/debug_vision") if args.debug_vision else None
        draft = DraftState()
        done_event = threading.Event()

        def on_live_tick(updated_draft: DraftState, scan_res: ScanResult) -> None:
            ev = f" | {' ; '.join(scan_res.new_events[-2:])}" if scan_res.new_events else ""
            print(
                f"[Step #{scan_res.step_index:03d}] Saved: {recorder.saved_frame_count} | "
                f"{scan_res.timings.format_compact()} | {scan_res.message}{ev}"
            )

        def on_live_done(msg: str) -> None:
            print(f"\n{msg}")
            done_event.set()

        session = LiveDraftScanSession(
            scanner=scanner,
            duration_seconds=180.0,
            interval_seconds=0.5,
            max_steps=step_cap,
        )
        print(f"Recording live Dota 2 draft to {out_dir} (max_steps={step_cap}, max_frames=400). Press Ctrl+C to stop.")
        session.start(
            mapped_players=provider.players,
            get_draft_state=lambda: draft,
            on_tick=on_live_tick,
            on_complete=on_live_done,
            get_recorder=lambda: recorder,
            debug_vision_dir=debug_dir,
        )
        try:
            while not done_event.wait(timeout=0.5):
                pass
        except KeyboardInterrupt:
            print("\nStopping live recording...")
            session.stop()
            done_event.wait(timeout=5.0)
        finally:
            saved_dir = recorder.finalize()
            scanner.close()
        print(f"Saved recording ({recorder.saved_frame_count} keyframes) to {saved_dir}")
        if recorder.saved_frame_count == 0:
            print("WARNING: 0 keyframes captured. Ensure Dota 2 was visible and on-screen.")
        else:
            print(f"Next step — verify with: python main.py --replay {saved_dir}")
        return 0

    if args.backtest:
        from src.model_backtester import ModelBacktester

        bt = ModelBacktester(
            data_provider=provider,
            max_matches=min(200, max(10, args.max_matches)),
            max_grid_steps=125,
        )
        report = bt.run_backtest(n_matches=args.max_matches)
        print(report.format_report())
        return 0

    if args.verify_live:
        from src.live_verifier import run_live_verification

        return run_live_verification(provider=provider, offline_fallback=bool(args.offline_fallback))

    if args.demo:
        from pathlib import Path
        from src.recorder import DraftSessionRecorder

        scanner = ScreenScanner()
        engine = RecommendationEngine(provider)
        draft = DraftState()
        recorder = DraftSessionRecorder(Path(args.record)) if args.record else None
        debug_dir = Path("data/cache/debug_vision") if args.debug_vision else None

        stages = [
            {"locked": {}, "hover": {0: "Juggernaut"}, "enemies": ["Sniper"]},
            {"locked": {0: "Juggernaut"}, "hover": {2: "Axe"}, "enemies": ["Sniper", "Phantom Lancer"]},
            {"locked": {0: "Juggernaut", 2: "Axe"}, "hover": {}, "enemies": ["Sniper", "Phantom Lancer", "Huskar"]},
        ]

        done_event = threading.Event()

        def on_tick(updated_draft: DraftState, scan_res: ScanResult) -> None:
            print(f"\n--- Live Scan Step #{scan_res.step_index} ({scan_res.remaining_seconds:.0f}s remaining) ---")
            if scan_res.new_events:
                print("[New Draft Events] " + " | ".join(scan_res.new_events))
            print(f"[Scan Summary]     {scan_res.message}")
            needed = engine.get_still_needed_positions(updated_draft)
            print("[Needed Lanes]     " + ", ".join(LANE_POSITIONS[p]["short"] for p in needed))
            t_eng = time.perf_counter()
            squad_plan = engine.build_optimal_squad_plan(updated_draft, top_k_per_player=3)
            scan_res.timings.engine_ms = (time.perf_counter() - t_eng) * 1000.0
            scan_res.timings.total_tick_ms += scan_res.timings.engine_ms
            print(f"[Telemetry]        {scan_res.timings.format_compact()}")
            for slot_plan in squad_plan:
                role_str = LANE_POSITIONS[slot_plan.recommended_position]["short"]
                if slot_plan.is_locked:
                    print(
                        f"  Slot {slot_plan.team_slot_index + 1} | {slot_plan.player_name:<16} "
                        f"| {role_str:<22} | LOCKED: {slot_plan.locked_hero}"
                    )
                else:
                    top_str = ", ".join(
                        f"{r.hero_name} ({r.total_score:.1f} pts)"
                        for r in slot_plan.top_recommendations
                    )
                    print(
                        f"  Slot {slot_plan.team_slot_index + 1} | {slot_plan.player_name:<16} "
                        f"| {role_str:<22} | {top_str}"
                    )

        def on_complete(msg: str) -> None:
            print(f"\n{msg}")
            done_event.set()

        session = LiveDraftScanSession(
            scanner=scanner,
            duration_seconds=180.0,
            interval_seconds=0.2,
            max_steps=len(stages),
        )
        session.start(
            mapped_players=provider.players,
            get_draft_state=lambda: draft,
            on_tick=on_tick,
            on_complete=on_complete,
            frame_provider=lambda step, _el: scanner.create_mock_draft_screenshot(
                mapped_players=provider.players,
                side="Radiant",
                locked_heroes_by_slot=stages[min(step - 1, len(stages) - 1)]["locked"],
                hovered_heroes_by_slot=stages[min(step - 1, len(stages) - 1)]["hover"],
                enemy_heroes=stages[min(step - 1, len(stages) - 1)]["enemies"],
            ),
            recorder=recorder,
            debug_vision_dir=debug_dir,
        )
        done_event.wait(timeout=30.0)
        if recorder is not None:
            out_dir = recorder.finalize()
            print(f"Saved recording ({recorder.saved_frame_count} keyframes) to {out_dir}")
        if debug_dir is not None:
            print(f"Saved debug vision overlays to {debug_dir}")
        scanner.close()
        return 0

    if args.gsi_port and args.gsi_port > 0:
        from src.gsi_listener import LocalGsiListener, generate_gsi_config

        gsi = LocalGsiListener(port=args.gsi_port)
        bound = gsi.start()
        print(f"Local GSI listener active on http://127.0.0.1:{bound}/")
        print("Place this file manually in Dota 2's cfg/gamestate_integration/ folder:")
        print(generate_gsi_config(port=bound))
        try:
            launch_gui()
        finally:
            gsi.stop()
        return 0

    launch_gui()
    return 0


if __name__ == "__main__":
    sys.exit(main())
