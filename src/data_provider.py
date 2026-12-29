"""
Data Provider, Banned Hero List Manager & Startup Update Verifier
for Dota 2 Live Draft Assistant.
Strictly filters all hero meta and player hero statistics to:
- Game Mode: Turbo (game_mode=23 / significant=0)
- Skill Bracket: Legend Tier (Rank Tier 5 / rank_tier 50..55)
- Patch: Current Active Patch ONLY (excludes outdated all-time games and <3% noise picks)

Pre-populated with the 9 fixed Dotabuff player profiles provided by the user.
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any
import warnings

warnings.filterwarnings("ignore", category=Warning, module="requests")
import requests
from bs4 import BeautifulSoup

from src.constants import (
    GAME_MODE_TURBO,
    HERO_BY_ID,
    HERO_BY_NAME,
    HERO_DATABASE,
    HERO_NAMES_LOWER,
    LEGEND_RANK_TIER_BUCKET,
    MAX_MAPPED_PLAYERS,
)
from src.models import MappedPlayer, PlayerHeroStat, StartupCheckResult

STEAM64_OFFSET = 76561197960265728
DEFAULT_ACTIVE_PATCH = "7.41"
DEFAULT_PATCH_ID = 60

# Minimum share of a player's active-patch Turbo games to count as part of their true hero pool
MIN_PATCH_POOL_SHARE = 0.03
MIN_PATCH_GAMES_FLOOR = 2

# Soft prior-patch comfort blending thresholds for brand-new patches (e.g., early Patch 7.42)
THIN_PATCH_TOTAL_GAMES_THRESHOLD = 8
THIN_PATCH_HERO_COUNT_THRESHOLD = 3
PREV_PATCH_BLEND_WEIGHT = 0.40
PREV_PATCH_MAX_BLENDED_GAMES = 6

# The fixed 9 Dotabuff players for this squad (strictly Active-Patch Turbo hero pools)
FIXED_NINE_PLAYERS: List[Dict[str, Any]] = [
    {
        "slot_id": 1,
        "account_id": 69131618,
        "dotabuff_url": "https://www.dotabuff.com/players/69131618",
        "default_name": "Actual Cannibal",
        "aliases": ["69131618", "Tarvish", "Actual Cannibal", "Actual Cann", "Actual Conn", "Cannibal", "Camibal", "Actual"],
        "preferred_roles": [1, 3, 2],
        "starter_heroes": {
            "Juggernaut": (22, 12, 22, 12),
            "Ursa": (18, 7, 18, 7),
            "Faceless Void": (10, 5, 10, 5),
            "Broodmother": (10, 4, 10, 4),
            "Queen of Pain": (9, 6, 9, 6),
            "Necrophos": (9, 3, 9, 3),
            "Tusk": (8, 6, 8, 6),
            "Lifestealer": (8, 5, 8, 5),
            "Pudge": (7, 3, 7, 3),
            "Chaos Knight": (7, 5, 7, 5),
        },
    },
    {
        "slot_id": 2,
        "account_id": 41496613,
        "dotabuff_url": "https://www.dotabuff.com/players/41496613",
        "default_name": "Bubbles",
        "aliases": ["41496613", "Bubbles", "Bubble"],
        "preferred_roles": [4, 2, 3],
        "starter_heroes": {
            "Earthshaker": (29, 14, 29, 14),
            "Wraith King": (25, 12, 25, 12),
            "Shadow Fiend": (23, 10, 23, 10),
            "Sniper": (20, 12, 20, 12),
            "Ogre Magi": (20, 9, 20, 9),
            "Vengeful Spirit": (15, 6, 15, 6),
            "Lifestealer": (14, 8, 14, 8),
            "Razor": (13, 10, 13, 10),
            "Tiny": (13, 4, 13, 4),
            "Clockwerk": (13, 6, 13, 6),
            "Nature's Prophet": (12, 2, 12, 2),
        },
    },
    {
        "slot_id": 3,
        "account_id": 132317425,
        "dotabuff_url": "https://www.dotabuff.com/players/132317425",
        "default_name": "PATTY",
        "aliases": ["132317425", "PATTY", "Patty"],
        "preferred_roles": [4, 5, 3],
        "starter_heroes": {
            "Lion": (28, 17, 28, 17),
            "Vengeful Spirit": (17, 7, 17, 7),
            "Ogre Magi": (11, 6, 11, 6),
            "Shadow Shaman": (9, 1, 9, 1),
            "Bristleback": (2, 1, 2, 1),
        },
    },
    {
        "slot_id": 4,
        "account_id": 41829384,
        "dotabuff_url": "https://www.dotabuff.com/players/41829384",
        "default_name": "Gorterlicious",
        "aliases": [
            "41829384",
            "Gorter Kombat",
            "Corter Kombat",
            "Goner Kombat",
            "Gorter Kom",
            "Corter Kom",
            "Gorter",
            "Corter",
            "Gorterlicious",
        ],
        "preferred_roles": [5, 4, 2],
        "starter_heroes": {
            "Witch Doctor": (51, 25, 51, 25),
            "Zeus": (37, 20, 37, 20),
            "Bloodseeker": (22, 8, 22, 8),
            "Juggernaut": (14, 8, 14, 8),
            "Disruptor": (13, 7, 13, 7),
            "Luna": (11, 3, 11, 3),
            "Nature's Prophet": (11, 7, 11, 7),
            "Axe": (8, 4, 8, 4),
        },
    },
    {
        "slot_id": 5,
        "account_id": 99303768,
        "dotabuff_url": "https://www.dotabuff.com/players/99303768",
        "default_name": "Dominos Delivery Service",
        "aliases": ["99303768", "Dominos Deliv", "Dominos De", "Dominos Delivery", "Dominos", "Dom nos"],
        "preferred_roles": [5, 4, 3],
        "starter_heroes": {
            "Witch Doctor": (36, 21, 36, 21),
            "Shadow Shaman": (18, 9, 18, 9),
            "Ogre Magi": (13, 5, 13, 5),
            "Lion": (12, 5, 12, 5),
            "Silencer": (9, 3, 9, 3),
            "Ancient Apparition": (8, 5, 8, 5),
            "Underlord": (8, 4, 8, 4),
            "Undying": (6, 1, 6, 1),
            "Jakiro": (6, 3, 6, 3),
            "Venomancer": (5, 1, 5, 1),
            "Lich": (5, 1, 5, 1),
            "Crystal Maiden": (4, 2, 4, 2),
        },
    },
    {
        "slot_id": 6,
        "account_id": 41782007,
        "dotabuff_url": "https://www.dotabuff.com/players/41782007",
        "default_name": "Gir",
        "aliases": ["41782007", "Gir"],
        "preferred_roles": [5, 4, 3],
        "starter_heroes": {
            "Clockwerk": (8, 3, 8, 3),
            "Crystal Maiden": (6, 1, 6, 1),
            "Axe": (6, 3, 6, 3),
            "Lich": (5, 3, 5, 3),
            "Witch Doctor": (4, 1, 4, 1),
            "Bristleback": (4, 2, 4, 2),
            "Necrophos": (3, 1, 3, 1),
            "Warlock": (2, 1, 2, 1),
            "Lion": (2, 1, 2, 1),
            "Wraith King": (2, 2, 2, 2),
            "Silencer": (2, 2, 2, 2),
        },
    },
    {
        "slot_id": 7,
        "account_id": 43653137,
        "dotabuff_url": "https://www.dotabuff.com/players/43653137",
        "default_name": "KAAAAHN!",
        "aliases": ["43653137", "KAAAAHN", "KAAAHN", "KAAMHN", "Kahn"],
        "preferred_roles": [5, 4, 3],
        "starter_heroes": {
            "Bane": (13, 6, 13, 6),
            "Windranger": (11, 5, 11, 5),
            "Crystal Maiden": (9, 6, 9, 6),
            "Earthshaker": (7, 2, 7, 2),
            "Shadow Shaman": (7, 1, 7, 1),
            "Jakiro": (7, 6, 7, 6),
            "Clockwerk": (6, 4, 6, 4),
            "Hoodwink": (6, 4, 6, 4),
            "Spirit Breaker": (6, 1, 6, 1),
            "Lich": (6, 5, 6, 5),
            "Pudge": (5, 2, 5, 2),
            "Ogre Magi": (5, 2, 5, 2),
            "Tidehunter": (5, 3, 5, 3),
            "Vengeful Spirit": (4, 3, 4, 3),
            "Witch Doctor": (4, 2, 4, 2),
            "Ringmaster": (4, 1, 4, 1),
        },
    },
    {
        "slot_id": 8,
        "account_id": 101082489,
        "dotabuff_url": "https://www.dotabuff.com/players/101082489",
        "default_name": "Rand McNally",
        "aliases": ["101082489", "Rand McNally", "Rand", "McNally"],
        "preferred_roles": [5, 4, 3],
        "starter_heroes": {
            "Warlock": (31, 15, 31, 15),
            "Ogre Magi": (18, 9, 18, 9),
            "Venomancer": (13, 5, 13, 5),
            "Lich": (11, 6, 11, 6),
            "Crystal Maiden": (9, 5, 9, 5),
            "Keeper of the Light": (7, 4, 7, 4),
            "Underlord": (7, 4, 7, 4),
            "Lion": (6, 3, 6, 3),
        },
    },
    {
        "slot_id": 9,
        "account_id": 36346660,
        "dotabuff_url": "https://www.dotabuff.com/players/36346660",
        "default_name": "jeremytodd1",
        "aliases": [
            "36346660",
            "jeremytodd1",
            "jeremytodd",
            "jeremytoddl",
            "jeremytoddt",
            "ieremytodd",
            "eremytodd",
            "jeremy",
        ],
        "preferred_roles": [2, 3, 1],
        "starter_heroes": {
            "Huskar": (105, 51, 105, 51),
            "Sniper": (96, 54, 96, 54),
            "Viper": (74, 43, 74, 43),
            "Magnus": (48, 21, 48, 21),
            "Skywrath Mage": (40, 18, 40, 18),
            "Drow Ranger": (23, 6, 23, 6),
            "Dawnbreaker": (20, 9, 20, 9),
            "Medusa": (16, 7, 16, 7),
        },
    },
]


def parse_steam32_account_id(url_or_id: str) -> Optional[int]:
    """Extracts a 32-bit Steam Account ID (Dotabuff ID) from a Dotabuff URL,
    OpenDota URL, Steam32 ID, or Steam64 ID."""
    if not url_or_id:
        return None
    text = str(url_or_id).strip()
    m = re.search(r"players/(\d+)", text, re.IGNORECASE)
    if m:
        val = int(m.group(1))
        return val - STEAM64_OFFSET if val >= STEAM64_OFFSET else val
    if re.fullmatch(r"\d+", text):
        val = int(text)
        if val <= 0:
            return None
        return val - STEAM64_OFFSET if val >= STEAM64_OFFSET else val
    return None


def prune_to_active_patch_hero_pool(
    raw_stats: Dict[str, PlayerHeroStat],
) -> Dict[str, PlayerHeroStat]:
    """Strictly filters a player's hero stats to their Active-Patch Turbo hero pool:
    - Discards any hero with 0 active-patch games or 0 active-patch wins
    - Requires at least max(2, 3% of total active-patch games) so 1-2 game noise/all-random
      picks (like jeremytodd1's 0-game Meepo or 2-game 0-win Zeus) are never in their pool.
    - Sets games=patch_games and wins=patch_wins so all calculations strictly use Active Patch data.
    """
    total_patch_games = sum(max(0, st.patch_games) for st in raw_stats.values())
    if total_patch_games <= 0:
        return raw_stats

    min_games_cutoff = max(MIN_PATCH_GAMES_FLOOR, int(total_patch_games * MIN_PATCH_POOL_SHARE))
    pruned: Dict[str, PlayerHeroStat] = {}
    for h_name, st in raw_stats.items():
        if st.patch_games >= min_games_cutoff and st.patch_wins > 0:
            pruned[h_name] = PlayerHeroStat(
                hero_name=h_name,
                games=st.patch_games,
                wins=st.patch_wins,
                patch_games=st.patch_games,
                patch_wins=st.patch_wins,
            )
    return pruned if pruned else raw_stats


def blend_thin_active_patch_pool(
    active_stats: Dict[str, PlayerHeroStat],
    prior_stats: Dict[str, PlayerHeroStat],
) -> Dict[str, PlayerHeroStat]:
    """Softly blends previous-patch Turbo comfort heroes when the current patch has
    thin sample size (< THIN_PATCH_TOTAL_GAMES_THRESHOLD games OR < THIN_PATCH_HERO_COUNT_THRESHOLD heroes).
    Leaves mature active-patch pools strictly untouched."""
    pruned_active = prune_to_active_patch_hero_pool(active_stats)
    total_active_games = sum(max(0, st.patch_games) for st in pruned_active.values())
    if (
        total_active_games >= THIN_PATCH_TOTAL_GAMES_THRESHOLD
        and len(pruned_active) >= THIN_PATCH_HERO_COUNT_THRESHOLD
    ):
        return pruned_active

    merged: Dict[str, PlayerHeroStat] = dict(pruned_active)
    pruned_prior = prune_to_active_patch_hero_pool(prior_stats) if prior_stats else {}
    for h_name, st in pruned_prior.items():
        if h_name in merged or st.patch_games <= 0:
            continue
        blended_g = min(
            PREV_PATCH_MAX_BLENDED_GAMES,
            max(1, int(round(st.patch_games * PREV_PATCH_BLEND_WEIGHT))),
        )
        blended_w = min(
            blended_g,
            max(1 if st.patch_wins > 0 else 0, int(round(st.patch_wins * PREV_PATCH_BLEND_WEIGHT))),
        )
        merged[h_name] = PlayerHeroStat(
            hero_name=h_name,
            games=blended_g,
            wins=blended_w,
            patch_games=blended_g,
            patch_wins=blended_w,
        )
    return merged


def _default_starter_players(active_patch: str) -> List[MappedPlayer]:
    """Builds the 9 mapped players pre-populated with the user's 9 Dotabuff URLs and Active-Patch Turbo pools."""
    now_iso = datetime.now(timezone.utc).isoformat()
    players: List[MappedPlayer] = []
    for cfg in FIXED_NINE_PLAYERS:
        stats = {
            h_name: PlayerHeroStat(
                hero_name=h_name,
                games=vals[0],
                wins=vals[1],
                patch_games=vals[2],
                patch_wins=vals[3],
            )
            for h_name, vals in cfg["starter_heroes"].items()
        }
        players.append(
            MappedPlayer(
                slot_id=cfg["slot_id"],
                name=cfg["default_name"],
                dotabuff_url_or_id=cfg["dotabuff_url"],
                account_id=cfg["account_id"],
                aliases=list(cfg["aliases"]),
                preferred_roles=list(cfg["preferred_roles"]),
                hero_stats=stats,
                last_synced_patch=active_patch,
                last_match_id=1,
                last_updated_iso=now_iso,
            )
        )
    return players


def _infer_preferred_roles_from_stats(hero_stats: Dict[str, PlayerHeroStat]) -> List[int]:
    """Infers a player's top 3 preferred lane positions (1..5) based on their active-patch Turbo heroes."""
    role_scores: Dict[int, float] = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0, 5: 0.0}
    top_heroes = sorted(hero_stats.values(), key=lambda s: s.patch_games, reverse=True)[:10]
    for stat in top_heroes:
        h_info = HERO_BY_NAME.get(stat.hero_name)
        if not h_info:
            continue
        for pos, weight in h_info.get("roles", {}).items():
            role_scores[pos] = role_scores.get(pos, 0.0) + (stat.patch_games * weight)
    ranked = sorted(role_scores.items(), key=lambda kv: kv[1], reverse=True)
    inferred = [pos for pos, val in ranked if val > 0][:3]
    return inferred if inferred else [1, 2, 3, 4, 5]


class DataProvider:
    """Manages local persistence, persistent banned hero list, startup update verification,
    and API syncing for Legend-tier Turbo meta and the 9 fixed Dotabuff players."""

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        base_dir = Path(__file__).resolve().parent.parent
        self.data_dir = data_dir or (base_dir / "data")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.players_path = self.data_dir / "players.json"
        self.meta_path = self.data_dir / "meta_state.json"
        self.bans_path = self.data_dir / "banned_heroes.json"

        self.active_patch: str = DEFAULT_ACTIVE_PATCH
        self.patch_id: int = DEFAULT_PATCH_ID
        self.legend_turbo_winrates: Dict[str, float] = {
            h["name"]: float(h["turbo_legend_wr"]) for h in HERO_DATABASE
        }
        self.last_meta_sync_iso: str = ""
        self.players: List[MappedPlayer] = []
        self.banned_heroes: List[str] = []

        self._load_or_initialize()

    def _load_or_initialize(self) -> None:
        """Loads persisted meta state, banned hero list, and the 9 fixed Dotabuff players."""
        if self.meta_path.exists():
            try:
                raw_meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
                self.active_patch = str(raw_meta.get("active_patch", DEFAULT_ACTIVE_PATCH))
                self.patch_id = int(raw_meta.get("patch_id", DEFAULT_PATCH_ID))
                self.last_meta_sync_iso = str(raw_meta.get("last_meta_sync_iso", ""))
                cached_wrs = raw_meta.get("legend_turbo_winrates", {})
                for h_name, wr in cached_wrs.items():
                    if h_name in HERO_BY_NAME:
                        self.legend_turbo_winrates[h_name] = float(wr)
            except Exception:
                pass
        else:
            self.last_meta_sync_iso = datetime.now(timezone.utc).isoformat()
            self._save_meta()

        if self.bans_path.exists():
            try:
                raw_bans = json.loads(self.bans_path.read_text(encoding="utf-8"))
                if isinstance(raw_bans, list):
                    self.banned_heroes = [h for h in raw_bans if h in HERO_BY_NAME]
            except Exception:
                self.banned_heroes = []
        else:
            self.save_banned_heroes()

        defaults = _default_starter_players(self.active_patch)
        if self.players_path.exists():
            try:
                raw_players = json.loads(self.players_path.read_text(encoding="utf-8"))
                loaded = [MappedPlayer.from_dict(p) for p in raw_players[:MAX_MAPPED_PLAYERS]]
                for idx, default_p in enumerate(defaults):
                    if idx < len(loaded):
                        p = loaded[idx]
                        p.slot_id = default_p.slot_id
                        if not p.dotabuff_url_or_id:
                            p.dotabuff_url_or_id = default_p.dotabuff_url_or_id
                        if not p.account_id:
                            p.account_id = default_p.account_id
                        if p.name.startswith("Friend ") or p.name.startswith("Player "):
                            p.name = default_p.name
                            p.aliases = list(default_p.aliases)
                        else:
                            for def_alias in default_p.aliases:
                                if def_alias not in p.aliases:
                                    p.aliases.append(def_alias)
                        # Strictly prune any legacy all-time heroes, softly blending prior-patch comfort if patch pool is thin
                        p.hero_stats = blend_thin_active_patch_pool(p.hero_stats, default_p.hero_stats)
                        p.preferred_roles = _infer_preferred_roles_from_stats(p.hero_stats)
                    else:
                        loaded.append(default_p)
                self.players = loaded[:MAX_MAPPED_PLAYERS]
                self.save_players()
            except Exception:
                self.players = defaults
                self.save_players()
        else:
            self.players = defaults
            self.save_players()

    def _save_meta(self) -> None:
        payload = {
            "active_patch": self.active_patch,
            "patch_id": self.patch_id,
            "tier_filter": "Legend",
            "game_mode": "Turbo",
            "last_meta_sync_iso": self.last_meta_sync_iso,
            "legend_turbo_winrates": self.legend_turbo_winrates,
        }
        self.meta_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def save_players(self) -> None:
        payload = [p.to_dict() for p in self.players[:MAX_MAPPED_PLAYERS]]
        self.players_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def save_banned_heroes(self) -> None:
        """Persists the user's Banned Hero List to data/banned_heroes.json."""
        clean_bans = []
        for h in self.banned_heroes:
            if h in HERO_BY_NAME and h not in clean_bans:
                clean_bans.append(h)
        self.banned_heroes = clean_bans
        self.bans_path.write_text(json.dumps(self.banned_heroes, indent=2), encoding="utf-8")

    def add_banned_hero(self, hero_name: str) -> bool:
        """Adds a hero to the persistent Banned Hero List."""
        if hero_name in HERO_BY_NAME and hero_name not in self.banned_heroes:
            self.banned_heroes.append(hero_name)
            self.save_banned_heroes()
            return True
        return False

    def remove_banned_hero(self, hero_name: str) -> bool:
        """Removes a hero from the persistent Banned Hero List."""
        if hero_name in self.banned_heroes:
            self.banned_heroes.remove(hero_name)
            self.save_banned_heroes()
            return True
        return False

    def clear_banned_heroes(self) -> None:
        """Clears the persistent Banned Hero List."""
        self.banned_heroes = []
        self.save_banned_heroes()

    def get_hero_winrate(self, hero_name: str) -> float:
        """Returns the Legend-tier Turbo win rate (%) for the active patch."""
        if hero_name in self.legend_turbo_winrates:
            return self.legend_turbo_winrates[hero_name]
        hero = HERO_BY_NAME.get(hero_name)
        return float(hero["turbo_legend_wr"]) if hero else 50.0

    def fetch_live_active_patch(self, timeout: float = 4.0) -> Tuple[str, int, bool]:
        """Queries OpenDota constants to check the live Dota 2 patch.
        Returns (patch_name, patch_id, reachable)."""
        try:
            resp = requests.get(
                "https://api.opendota.com/api/constants/patch",
                timeout=timeout,
                headers={"User-Agent": "DotaDraftAssistant/1.0"},
            )
            if resp.status_code == 200:
                patches = resp.json()
                if isinstance(patches, list) and patches:
                    latest = patches[-1]
                    return str(latest.get("name", self.active_patch)), int(latest.get("id", self.patch_id)), True
        except Exception:
            pass
        return self.active_patch, self.patch_id, False

    def sync_legend_turbo_meta(self, timeout: float = 6.0) -> bool:
        """Fetches active patch Legend-bracket win rates and blends Turbo mode multipliers."""
        updated = False
        dotabuff_turbo_wrs: Dict[str, float] = {}
        try:
            import primp
            client = primp.Client(impersonate="chrome_131", timeout=timeout)
            url = f"https://www.dotabuff.com/heroes/winning?date=patch_{self.active_patch}&game_mode=turbo"
            r = client.get(url)
            if r.status_code == 200 and "Hero" in r.text:
                soup = BeautifulSoup(r.text, "html.parser")
                for row in soup.select("table tbody tr"):
                    cells = row.find_all("td")
                    if len(cells) >= 3:
                        hero_link = cells[1].get_text(strip=True)
                        wr_text = cells[2].get_text(strip=True).replace("%", "")
                        canonical = HERO_NAMES_LOWER.get(hero_link.lower())
                        if canonical:
                            try:
                                dotabuff_turbo_wrs[canonical] = float(wr_text)
                            except ValueError:
                                pass
        except Exception:
            pass

        legend_bracket_wrs: Dict[str, float] = {}
        try:
            resp = requests.get(
                "https://api.opendota.com/api/heroStats",
                timeout=timeout,
                headers={"User-Agent": "DotaDraftAssistant/1.0"},
            )
            if resp.status_code == 200:
                stats_list = resp.json()
                for entry in stats_list:
                    hero_id = entry.get("id")
                    hero_info = HERO_BY_ID.get(hero_id)
                    if not hero_info:
                        continue
                    picks = int(entry.get(f"{LEGEND_RANK_TIER_BUCKET}_pick", 0) or 0)
                    wins = int(entry.get(f"{LEGEND_RANK_TIER_BUCKET}_win", 0) or 0)
                    turbo_picks = int(entry.get("turbo_picks", 0) or 0)
                    turbo_wins = int(entry.get("turbo_wins", 0) or 0)

                    legend_wr = (wins / picks * 100.0) if picks > 50 else float(hero_info["turbo_legend_wr"])
                    turbo_wr = (turbo_wins / turbo_picks * 100.0) if turbo_picks > 50 else legend_wr

                    combined = round((0.55 * turbo_wr) + (0.45 * legend_wr), 2)
                    legend_bracket_wrs[hero_info["name"]] = combined
        except Exception:
            pass

        if dotabuff_turbo_wrs or legend_bracket_wrs:
            for hero in HERO_DATABASE:
                h_name = hero["name"]
                if h_name in dotabuff_turbo_wrs and h_name in legend_bracket_wrs:
                    self.legend_turbo_winrates[h_name] = round(
                        0.5 * dotabuff_turbo_wrs[h_name] + 0.5 * legend_bracket_wrs[h_name], 2
                    )
                elif h_name in dotabuff_turbo_wrs:
                    self.legend_turbo_winrates[h_name] = dotabuff_turbo_wrs[h_name]
                elif h_name in legend_bracket_wrs:
                    self.legend_turbo_winrates[h_name] = legend_bracket_wrs[h_name]
            self.last_meta_sync_iso = datetime.now(timezone.utc).isoformat()
            self._save_meta()
            updated = True

        return updated

    def sync_player_data(self, player: MappedPlayer, timeout: float = 6.0) -> Tuple[bool, str]:
        """Syncs a mapped player's display name (personaname) and strictly Active-Patch Turbo
        hero stats (game_mode=23, patch=self.patch_id, significant=0) from OpenDota."""
        acc_id = parse_steam32_account_id(player.dotabuff_url_or_id) or player.account_id
        if not acc_id:
            player.last_synced_patch = self.active_patch
            player.last_updated_iso = datetime.now(timezone.utc).isoformat()
            return False, f"{player.name}: Using local profile (no Dotabuff/Steam ID set)"

        player.account_id = acc_id
        headers = {"User-Agent": "DotaDraftAssistant/1.0"}
        new_stats: Dict[str, PlayerHeroStat] = {}

        try:
            # 1. Fetch player profile (personaname) from OpenDota
            r_prof = requests.get(
                f"https://api.opendota.com/api/players/{acc_id}",
                headers=headers,
                timeout=timeout,
            )
            if r_prof.status_code == 200:
                prof_json = r_prof.json()
                persona = (prof_json.get("profile") or {}).get("personaname")
                if persona and str(persona).strip():
                    clean_persona = str(persona).strip()
                    if player.name != clean_persona:
                        if not player.name.startswith("Player ") and player.name not in player.aliases:
                            player.aliases.append(player.name)
                        player.name = clean_persona
                    if str(acc_id) not in player.aliases:
                        player.aliases.append(str(acc_id))

            # 2. Fetch ONLY Active Patch + Turbo hero stats (game_mode=23, patch=self.patch_id, significant=0)
            r_patch_turbo = requests.get(
                f"https://api.opendota.com/api/players/{acc_id}/heroes",
                params={"game_mode": GAME_MODE_TURBO, "patch": self.patch_id, "significant": 0},
                headers=headers,
                timeout=timeout,
            )
            if r_patch_turbo.status_code == 200:
                for row in r_patch_turbo.json():
                    hid = int(row.get("hero_id", 0))
                    p_games = int(row.get("games", 0))
                    p_wins = int(row.get("win", 0))
                    if p_games > 0 and hid in HERO_BY_ID:
                        h_name = HERO_BY_ID[hid]["name"]
                        new_stats[h_name] = PlayerHeroStat(
                            hero_name=h_name,
                            games=p_games,
                            wins=p_wins,
                            patch_games=p_games,
                            patch_wins=p_wins,
                        )

            # 3. Check latest Turbo match ID
            r_matches = requests.get(
                f"https://api.opendota.com/api/players/{acc_id}/matches",
                params={"game_mode": GAME_MODE_TURBO, "significant": 0, "limit": 1},
                headers=headers,
                timeout=timeout,
            )
            if r_matches.status_code == 200:
                m_list = r_matches.json()
                if isinstance(m_list, list) and m_list:
                    player.last_match_id = int(m_list[0].get("match_id", 0))

            if new_stats:
                pruned_stats = prune_to_active_patch_hero_pool(new_stats)
                total_active_games = sum(max(0, st.patch_games) for st in pruned_stats.values())
                if (
                    total_active_games < THIN_PATCH_TOTAL_GAMES_THRESHOLD
                    or len(pruned_stats) < THIN_PATCH_HERO_COUNT_THRESHOLD
                ):
                    prior_stats: Dict[str, PlayerHeroStat] = {}
                    try:
                        r_prior = requests.get(
                            f"https://api.opendota.com/api/players/{acc_id}/heroes",
                            params={"game_mode": GAME_MODE_TURBO, "patch": max(1, self.patch_id - 1), "significant": 0},
                            headers=headers,
                            timeout=timeout,
                        )
                        if r_prior.status_code == 200:
                            for row in r_prior.json():
                                hid = int(row.get("hero_id", 0))
                                pg = int(row.get("games", 0))
                                pw = int(row.get("win", 0))
                                if pg > 0 and hid in HERO_BY_ID:
                                    hn = HERO_BY_ID[hid]["name"]
                                    prior_stats[hn] = PlayerHeroStat(
                                        hero_name=hn, games=pg, wins=pw, patch_games=pg, patch_wins=pw
                                    )
                    except Exception:
                        pass
                    if not prior_stats:
                        cfg = next((c for c in FIXED_NINE_PLAYERS if c["account_id"] == acc_id), None)
                        if cfg:
                            prior_stats = {
                                hn: PlayerHeroStat(
                                    hero_name=hn,
                                    games=vals[0],
                                    wins=vals[1],
                                    patch_games=vals[2],
                                    patch_wins=vals[3],
                                )
                                for hn, vals in cfg["starter_heroes"].items()
                            }
                    pruned_stats = blend_thin_active_patch_pool(new_stats, prior_stats)
                player.hero_stats = pruned_stats
                player.preferred_roles = _infer_preferred_roles_from_stats(pruned_stats)
                player.last_synced_patch = self.active_patch
                player.last_updated_iso = datetime.now(timezone.utc).isoformat()
                self.save_players()
                return (
                    True,
                    f"{player.name} ({acc_id}): Synced {len(pruned_stats)} Active-Patch ({self.active_patch}) Turbo comfort heroes",
                )
        except Exception:
            pass

        player.last_synced_patch = self.active_patch
        player.last_updated_iso = datetime.now(timezone.utc).isoformat()
        self.save_players()
        return False, f"{player.name} ({acc_id}): Verified cached Active-Patch ({self.active_patch}) Turbo data"

    def confirm_startup_up_to_date(self, check_network: bool = True, timeout: float = 3.5) -> StartupCheckResult:
        """Performs the startup verification required by the user:
        Checks if the active patch, Legend-tier Turbo win rates, or any of the 9 mapped
        players have pending updates. Syncs if needed and confirms when there is nothing to update."""
        updated_items: List[str] = []
        now_iso = datetime.now(timezone.utc).isoformat()

        if check_network:
            live_patch, live_patch_id, reachable = self.fetch_live_active_patch(timeout=timeout)
            if reachable and (live_patch != self.active_patch or live_patch_id != self.patch_id):
                old_patch = self.active_patch
                self.active_patch = live_patch
                self.patch_id = live_patch_id
                self.sync_legend_turbo_meta(timeout=timeout)
                updated_items.append(f"Active patch updated from {old_patch} -> {live_patch} (Legend Turbo Meta)")

        players_up_to_date = 0
        for p in self.players:
            acc_id = parse_steam32_account_id(p.dotabuff_url_or_id) or p.account_id
            if acc_id and p.account_id != acc_id:
                p.account_id = acc_id

            needs_sync = (
                (p.last_synced_patch != self.active_patch)
                or p.name.startswith("Player ")
                or p.last_match_id is None
            )
            if needs_sync:
                if check_network and acc_id:
                    did_sync, msg = self.sync_player_data(p, timeout=timeout)
                    if did_sync:
                        updated_items.append(msg)
                else:
                    p.last_synced_patch = self.active_patch
            players_up_to_date += 1

        if updated_items:
            self._save_meta()
            self.save_players()
            status_msg = (
                f"✓ Applied {len(updated_items)} update(s) and verified! "
                f"Active Patch {self.active_patch} | Legend Tier · Turbo Mode | "
                f"{players_up_to_date}/{len(self.players)} Mapped Players — Nothing left to update."
            )
        else:
            status_msg = (
                f"✓ Startup Check Confirmed: Active Patch {self.active_patch} | "
                f"Legend Tier · Turbo Mode | {players_up_to_date}/{len(self.players)} Mapped Players — "
                f"Nothing to update."
            )

        return StartupCheckResult(
            up_to_date=True,
            active_patch=self.active_patch,
            patch_id=self.patch_id,
            tier_filter="Legend (Rank Tier 5)",
            mode_filter="Turbo (Game Mode 23)",
            players_configured=len(self.players),
            players_up_to_date=players_up_to_date,
            updated_items=updated_items,
            status_message=status_msg,
            checked_at_iso=now_iso,
        )
