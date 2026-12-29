"""
Explicit Valve CDN Portrait Matching Tests (Phase 2.3).
Runs directly against synced official hero portraits in data/cache/hero_portraits/
(skips gracefully if portraits have not been downloaded yet via --sync-portraits).
"""

import time
from pathlib import Path

import pytest

from src.data_provider import DataProvider
from src.models import DraftState
from src.screen_scanner import ScreenScanner


def _cdn_portrait_count() -> int:
    pdir = Path(__file__).resolve().parent.parent / "data" / "cache" / "hero_portraits"
    if not pdir.exists():
        return 0
    return len(list(pdir.glob("*.png")))


def test_real_cdn_portraits_locked_hover_enemy_and_bans(tmp_path: Path) -> None:
    if _cdn_portrait_count() < 50:
        pytest.skip("CDN portraits not synced (run: python main.py --sync-portraits)")

    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner()  # Uses workspace data/cache/hero_portraits/ (Valve CDN)
    try:
        assert scanner.portrait_matcher.uses_cdn_portraits is True
        img = scanner.create_mock_draft_screenshot(
            provider.players,
            side="Radiant",
            locked_heroes_by_slot={0: "Juggernaut", 2: "Axe"},
            hovered_heroes_by_slot={3: "Zeus"},
            enemy_heroes=["Sniper", "Phantom Lancer", "Huskar"],
            banned_heroes=["Pudge", "Invoker", "Lion", "Ogre Magi", "Witch Doctor"],
        )
        draft, res = scanner.scan_image(img, provider.players, DraftState())
        assert res.success is True
        assert res.draft_screen_detected is True
        assert res.detected_side == "Radiant"
        assert len(res.matched_players) == 5
        assert draft.allied_slots[0].locked_hero == "Juggernaut"
        assert draft.allied_slots[2].locked_hero == "Axe"
        assert draft.allied_slots[3].hovered_hero == "Zeus"
        assert set(draft.enemy_heroes) == {"Sniper", "Phantom Lancer", "Huskar"}
        assert set(["Pudge", "Invoker", "Lion", "Ogre Magi", "Witch Doctor"]).issubset(
            set(draft.banned_heroes)
        )

        # Verify portrait matching stays well under 20ms SLA on real CDN artwork
        geom = scanner.extract_top_bar_geometry(img)
        assert geom is not None
        t0 = time.perf_counter()
        scanner.portrait_matcher.match_top_bar(img, geom)
        pm_ms = (time.perf_counter() - t0) * 1000.0
        assert pm_ms < 20.0, f"CDN portrait match took {pm_ms:.2f}ms (SLA < 20ms)"
    finally:
        scanner.close()
