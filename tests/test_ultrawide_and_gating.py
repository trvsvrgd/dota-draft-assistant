"""
Ultrawide (3440x1440 / 21:9) Geometry & Non-Draft Screen Gate Tests (Phase 3.1-3.2).
"""

from pathlib import Path

from PIL import Image, ImageDraw

from src.data_provider import DataProvider
from src.models import DraftState
from src.screen_scanner import ScreenScanner


def test_ultrawide_3440x1440_draft_detection_and_geometry_speed(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    try:
        img = scanner.create_mock_draft_screenshot(
            provider.players,
            side="Radiant",
            locked_heroes_by_slot={0: "Juggernaut", 2: "Axe"},
            hovered_heroes_by_slot={3: "Zeus"},
            enemy_heroes=["Sniper", "Phantom Lancer", "Huskar"],
            banned_heroes=["Pudge", "Invoker"],
            canvas_size=(3440, 1440),
        )
        assert img.size == (3440, 1440)
        draft, res = scanner.scan_image(img, provider.players, DraftState())
        assert res.success is True
        assert res.draft_screen_detected is True
        assert res.detected_side == "Radiant"
        assert len(res.matched_players) == 5, res.matched_players
        assert draft.allied_slots[0].locked_hero == "Juggernaut"
        assert draft.allied_slots[2].locked_hero == "Axe"
        assert draft.allied_slots[3].hovered_hero == "Zeus"
        assert set(draft.enemy_heroes) == {"Sniper", "Phantom Lancer", "Huskar"}
        assert "Pudge" in draft.banned_heroes
        assert "Invoker" in draft.banned_heroes
        assert res.timings.geometry_ms < 45.0, f"geometry_ms={res.timings.geometry_ms:.1f}ms"
    finally:
        scanner.close()


def test_non_draft_lobby_screen_skips_ocr_and_prevents_false_match(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    try:
        # Simulate a dark Custom Lobby / Main Menu screen at 3440x1440 with sidebar player text
        lobby = Image.new("RGB", (3440, 1440), color=(20, 24, 30))
        draw = ImageDraw.Draw(lobby)
        draw.rectangle([20, 120, 420, 220], fill=(35, 42, 50))
        draw.text((40, 150), "Globo Gym Purple Cobras", fill=(235, 240, 245))
        draw.rectangle([2500, 120, 3380, 240], fill=(28, 36, 32))
        draw.text((2540, 150), "Tarvish [AOM]", fill=(235, 240, 245))

        draft, res = scanner.scan_image(lobby, provider.players, DraftState())
        assert res.success is True
        assert res.draft_screen_detected is False
        assert res.timings.full_ocr_ms == 0.0
        assert res.timings.banner_ocr_ms == 0.0
        assert len(res.matched_players) == 0
        assert all(s.locked_hero is None for s in draft.allied_slots)
    finally:
        scanner.close()


def test_short_ocr_noise_never_false_matches_friends(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    try:
        assert scanner.match_player_name("34", provider.players) is None
        assert scanner.match_player_name("André", provider.players) is None
        assert scanner.match_player_name("Andr", provider.players) is None
        m = scanner.match_player_name("Rand McNally", provider.players)
        assert m is not None and m[0].slot_id == 8
        m_tarv = scanner.match_player_name("Tarvish [AOM]", provider.players)
        assert m_tarv is not None and m_tarv[0].slot_id == 1
    finally:
        scanner.close()


def test_real_3440x1440_recorded_drafts_calibration() -> None:
    import pytest
    from PIL import Image

    rec_root = Path(__file__).resolve().parent.parent / "data" / "cache" / "recordings"
    expected_runs = [
        (
            "session_20261229_161222",
            ["Kez", "Faceless Void"],
            "Morphling",
            ["Faceless Void"],
            ["Morphling", "Chaos Knight", "Zeus", "Bloodseeker", "Witch Doctor"],
            ["Lina", "Juggernaut", "Crystal Maiden", "Lion", "Bristleback"],
        ),
        (
            "session_20261229_161350",
            ["Shadow Fiend", "Drow Ranger", "Clinkz"],
            "Clinkz",
            ["Shadow Fiend"],
            ["Clinkz", "Death Prophet", "Axe", "Vengeful Spirit"],
            ["Bounty Hunter", "Zeus", "Dazzle", "Kunkka", "Luna"],
        ),
        (
            "session_20261229_161538",
            ["Weaver", "Viper", "Riki", "Razor"],
            "Razor",
            ["Viper"],
            ["Razor", "Oracle", "Chaos Knight", "Lich", "Sven"],
            ["Kunkka", "Shadow Fiend", "Witch Doctor", "Bane", "Bloodseeker"],
        ),
    ]
    if not all((rec_root / name).exists() for name, *_ in expected_runs):
        pytest.skip("Real 3440x1440 recorded sessions not present in data/cache/recordings/")

    provider = DataProvider()
    scanner = ScreenScanner()
    try:
        for s_name, exp_hovers, exp_lock, exp_bans, exp_allies, exp_enemies in expected_runs:
            scanner.reset_session_state()
            draft = DraftState()
            hovers = []
            for fpath in sorted((rec_root / s_name).glob("frame_*.png")):
                img = Image.open(fpath).convert("RGB")
                draft, _res = scanner.scan_image(img, provider.players, draft, incremental=True)
                hv = draft.allied_slots[0].hovered_hero
                if hv and (not hovers or hovers[-1] != hv):
                    hovers.append(hv)
            assert draft.team_side == "Radiant", s_name
            matched = [(s.slot_index, s.detected_name) for s in draft.allied_slots if s.player_slot_id is not None]
            assert len(matched) == 1 and matched[0][0] == 0, f"{s_name}: {matched}"
            for h_exp in exp_hovers:
                assert h_exp in hovers, f"{s_name}: expected hover {h_exp} in {hovers}"
            assert draft.allied_slots[0].locked_hero == exp_lock, f"{s_name}: {draft.allied_slots[0]}"
            for b_exp in exp_bans:
                assert b_exp in draft.banned_heroes, f"{s_name}: bans={draft.banned_heroes}"
            allied_set = {s.locked_hero for s in draft.allied_slots if s.locked_hero}
            assert set(exp_allies).issubset(allied_set), f"{s_name}: allied={allied_set}"
            assert set(exp_enemies) == set(draft.enemy_heroes), f"{s_name}: enemies={draft.enemy_heroes}"
    finally:
        scanner.close()
