"""
Data models for the Dota 2 Live Draft Assistant.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any


@dataclass
class PlayerHeroStat:
    """Represents a player's Dotabuff / OpenDota performance on a specific hero
    filtered to Turbo games in the active patch (with lifetime Turbo fallback)."""
    hero_name: str
    games: int = 0
    wins: int = 0
    patch_games: int = 0
    patch_wins: int = 0

    @property
    def win_rate(self) -> float:
        if self.games <= 0:
            return 0.0
        return round((self.wins / self.games) * 100.0, 1)

    @property
    def patch_win_rate(self) -> float:
        if self.patch_games <= 0:
            return self.win_rate
        return round((self.patch_wins / self.patch_games) * 100.0, 1)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hero_name": self.hero_name,
            "games": self.games,
            "wins": self.wins,
            "patch_games": self.patch_games,
            "patch_wins": self.patch_wins,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PlayerHeroStat":
        return cls(
            hero_name=data["hero_name"],
            games=int(data.get("games", 0)),
            wins=int(data.get("wins", 0)),
            patch_games=int(data.get("patch_games", 0)),
            patch_wins=int(data.get("patch_wins", 0)),
        )


@dataclass
class MappedPlayer:
    """One of the 9 fixed mapped players in the user's friend group."""
    slot_id: int  # 1..9
    name: str
    dotabuff_url_or_id: str = ""
    account_id: Optional[int] = None
    aliases: List[str] = field(default_factory=list)
    preferred_roles: List[int] = field(default_factory=lambda: [1, 2, 3, 4, 5])
    hero_stats: Dict[str, PlayerHeroStat] = field(default_factory=dict)
    last_synced_patch: str = ""
    last_match_id: Optional[int] = None
    last_updated_iso: str = ""

    def all_match_names(self) -> List[str]:
        """Returns normalized lower-case names and aliases for OCR matching."""
        names = [self.name.strip()] + [a.strip() for a in self.aliases if a.strip()]
        return [n for n in names if n]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "name": self.name,
            "dotabuff_url_or_id": self.dotabuff_url_or_id,
            "account_id": self.account_id,
            "aliases": self.aliases,
            "preferred_roles": self.preferred_roles,
            "hero_stats": {k: v.to_dict() for k, v in self.hero_stats.items()},
            "last_synced_patch": self.last_synced_patch,
            "last_match_id": self.last_match_id,
            "last_updated_iso": self.last_updated_iso,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MappedPlayer":
        raw_stats = data.get("hero_stats", {})
        stats = {
            k: PlayerHeroStat.from_dict(v) if isinstance(v, dict) else v
            for k, v in raw_stats.items()
        }
        return cls(
            slot_id=int(data.get("slot_id", 1)),
            name=str(data.get("name", f"Player {data.get('slot_id', 1)}")),
            dotabuff_url_or_id=str(data.get("dotabuff_url_or_id", "")),
            account_id=data.get("account_id"),
            aliases=list(data.get("aliases", [])),
            preferred_roles=[int(r) for r in data.get("preferred_roles", [1, 2, 3, 4, 5])],
            hero_stats=stats,
            last_synced_patch=str(data.get("last_synced_patch", "")),
            last_match_id=data.get("last_match_id"),
            last_updated_iso=str(data.get("last_updated_iso", "")),
        )


@dataclass
class TeamSlot:
    """Represents one of the 5 allied team slots on the draft screen."""
    slot_index: int  # 0..4
    player_slot_id: Optional[int] = None  # 1..9 mapped player ID, or None if random/unmapped
    detected_name: str = ""
    assigned_position: Optional[int] = None  # 1..5 lane position if locked/selected
    locked_hero: Optional[str] = None
    hovered_hero: Optional[str] = None


@dataclass
class DraftState:
    """Current live state of the Dota 2 draft."""
    team_side: str = "Radiant"  # "Radiant" or "Dire"
    allied_slots: List[TeamSlot] = field(
        default_factory=lambda: [TeamSlot(slot_index=i) for i in range(5)]
    )
    enemy_heroes: List[str] = field(default_factory=list)
    banned_heroes: List[str] = field(default_factory=list)

    def unavailable_heroes(self) -> set:
        used = set(self.enemy_heroes) | set(self.banned_heroes)
        for slot in self.allied_slots:
            if slot.locked_hero:
                used.add(slot.locked_hero)
        return used

    def locked_allied_heroes(self) -> List[str]:
        return [s.locked_hero for s in self.allied_slots if s.locked_hero]

    def filled_positions(self) -> set:
        """Returns lane positions (1..5) that are already filled by a locked hero or explicit lock."""
        filled = set()
        for slot in self.allied_slots:
            if slot.locked_hero and slot.assigned_position in (1, 2, 3, 4, 5):
                filled.add(slot.assigned_position)
        return filled

    def needed_positions(self) -> List[int]:
        filled = self.filled_positions()
        return [pos for pos in (1, 2, 3, 4, 5) if pos not in filled]


@dataclass
class StartupCheckResult:
    """Result of the startup patch & data freshness check."""
    up_to_date: bool
    active_patch: str
    patch_id: int
    tier_filter: str = "Legend (Rank Tier 5)"
    mode_filter: str = "Turbo (Game Mode 23)"
    players_configured: int = 0
    players_up_to_date: int = 0
    updated_items: List[str] = field(default_factory=list)
    status_message: str = ""
    checked_at_iso: str = ""


@dataclass
class HeroRecommendation:
    """A single scored hero recommendation for a specific player & lane position."""
    hero_name: str
    position: int
    player_slot_id: Optional[int]
    player_name: str
    total_score: float
    lane_fit_score: float
    player_comfort_score: float
    synergy_score: float
    meta_wr_score: float
    legend_turbo_wr: float
    player_games: int
    player_wr: float
    player_patch_games: int
    player_patch_wr: float
    reasons: List[str] = field(default_factory=list)


@dataclass
class ScanTimings:
    """Per-stage latency telemetry (in milliseconds) for a single scan tick."""
    capture_ms: float = 0.0
    geometry_ms: float = 0.0
    banner_ocr_ms: float = 0.0
    full_ocr_ms: float = 0.0
    portrait_match_ms: float = 0.0
    ban_detect_ms: float = 0.0
    analyze_ms: float = 0.0
    engine_ms: float = 0.0
    ui_ms: float = 0.0
    total_tick_ms: float = 0.0
    roster_locked: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "capture_ms": round(self.capture_ms, 2),
            "geometry_ms": round(self.geometry_ms, 2),
            "banner_ocr_ms": round(self.banner_ocr_ms, 2),
            "full_ocr_ms": round(self.full_ocr_ms, 2),
            "portrait_match_ms": round(self.portrait_match_ms, 2),
            "ban_detect_ms": round(self.ban_detect_ms, 2),
            "analyze_ms": round(self.analyze_ms, 2),
            "engine_ms": round(self.engine_ms, 2),
            "ui_ms": round(self.ui_ms, 2),
            "total_tick_ms": round(self.total_tick_ms, 2),
            "roster_locked": bool(self.roster_locked),
        }

    def format_compact(self) -> str:
        ocr_total = self.banner_ocr_ms + self.full_ocr_ms
        vision_total = self.portrait_match_ms + self.ban_detect_ms
        lock_tag = " (locked)" if self.roster_locked else ""
        return (
            f"Tick: {self.total_tick_ms:.0f}ms "
            f"[Cap {self.capture_ms:.0f}ms | Geo {self.geometry_ms:.0f}ms | "
            f"Vision {vision_total:.0f}ms | OCR {ocr_total:.0f}ms{lock_tag} | "
            f"Calc {self.engine_ms:.0f}ms]"
        )


@dataclass
class SquadSlotAssignment:
    """Recommended lane & top heroes for one allied player in the optimal squad plan."""
    team_slot_index: int
    player_slot_id: Optional[int]
    player_name: str
    recommended_position: int
    is_locked: bool = False
    locked_hero: Optional[str] = None
    top_recommendations: List[HeroRecommendation] = field(default_factory=list)
