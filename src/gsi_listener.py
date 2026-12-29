"""
Optional Local-Only Dota 2 Game State Integration (GSI) Companion Listener.
- Binds strictly to 127.0.0.1 (no external network access, no Steam credentials).
- Enforces hard payload size ceiling (256 KB) and max_requests limit.
- Provides `generate_gsi_config()` to output the exact .cfg text (never writes outside repo).
- Detects hero selection start/end transitions, local player team side, and local locked hero.
"""

import json
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional, Tuple

from src.constants import HERO_BY_ID
from src.portrait_matcher import hero_name_to_cdn_slug

MAX_PAYLOAD_BYTES = 256 * 1024
DEFAULT_GSI_PORT = 3000
DEFAULT_AUTH_TOKEN = "dota_draft_assistant_local"

_SLUG_TO_HERO_NAME: Dict[str, str] = {
    hero_name_to_cdn_slug(h["name"]): h["name"] for h in HERO_BY_ID.values()
}


def generate_gsi_config(
    port: int = DEFAULT_GSI_PORT,
    auth_token: str = DEFAULT_AUTH_TOKEN,
) -> str:
    """Returns the exact contents for `gamestate_integration_draft_assistant.cfg`.
    Place this file manually inside your Dota 2 `game/dota/cfg/gamestate_integration/` folder."""
    return (
        '"Dota 2 Live Draft Assistant"\n'
        "{\n"
        f'    "uri"           "http://127.0.0.1:{int(port)}/"\n'
        '    "timeout"       "5.0"\n'
        '    "buffer"        "0.1"\n'
        '    "throttle"      "0.2"\n'
        '    "heartbeat"     "5.0"\n'
        '    "data"\n'
        "    {\n"
        '        "provider"      "1"\n'
        '        "map"           "1"\n'
        '        "player"        "1"\n'
        '        "hero"          "1"\n'
        '        "draft"         "1"\n'
        "    }\n"
        '    "auth"\n'
        "    {\n"
        f'        "token"         "{auth_token}"\n'
        "    }\n"
        "}\n"
    )


@dataclass
class GsiGameState:
    """Parsed subset of a Dota 2 local GSI JSON payload."""
    game_state: str = ""
    team_side: Optional[str] = None  # "Radiant" | "Dire" | None
    local_hero: Optional[str] = None
    match_id: Optional[str] = None
    in_hero_selection: bool = False
    is_post_draft: bool = False


def _resolve_gsi_hero_name(hero_block: Dict[str, Any]) -> Optional[str]:
    if not isinstance(hero_block, dict):
        return None
    hid = hero_block.get("id")
    if hid is not None:
        try:
            hid_int = int(hid)
            if hid_int in HERO_BY_ID:
                return str(HERO_BY_ID[hid_int]["name"])
        except (ValueError, TypeError):
            pass
    raw_name = str(hero_block.get("name", "")).strip().lower()
    if raw_name.startswith("npc_dota_hero_"):
        slug = raw_name[len("npc_dota_hero_") :]
        return _SLUG_TO_HERO_NAME.get(slug)
    return None


def parse_gsi_payload(payload: Dict[str, Any]) -> GsiGameState:
    """Parses a raw Dota 2 GSI JSON dictionary into a typed GsiGameState."""
    map_block = payload.get("map") or {}
    player_block = payload.get("player") or {}
    hero_block = payload.get("hero") or {}

    game_state = str(map_block.get("game_state", "")).strip()
    match_id_raw = map_block.get("matchid")
    match_id = str(match_id_raw) if match_id_raw is not None else None

    team_raw = str(player_block.get("team_name", "")).strip().lower()
    team_side: Optional[str] = None
    if team_raw == "radiant":
        team_side = "Radiant"
    elif team_raw == "dire":
        team_side = "Dire"

    local_hero = _resolve_gsi_hero_name(hero_block)
    in_hero_selection = game_state in (
        "DOTA_GAMERULES_STATE_HERO_SELECTION",
        "DOTA_GAMERULES_STATE_STRATEGY_TIME",
    )
    is_post_draft = game_state in (
        "DOTA_GAMERULES_STATE_PRE_GAME",
        "DOTA_GAMERULES_STATE_GAME_IN_PROGRESS",
        "DOTA_GAMERULES_STATE_POST_GAME",
    )

    return GsiGameState(
        game_state=game_state,
        team_side=team_side,
        local_hero=local_hero,
        match_id=match_id,
        in_hero_selection=in_hero_selection,
        is_post_draft=is_post_draft,
    )


class LocalGsiListener:
    """Thread-safe HTTP listener bound strictly to 127.0.0.1 for optional Dota 2 GSI updates."""

    def __init__(
        self,
        port: int = DEFAULT_GSI_PORT,
        auth_token: Optional[str] = DEFAULT_AUTH_TOKEN,
        on_hero_selection_start: Optional[Callable[[GsiGameState], None]] = None,
        on_hero_selection_end: Optional[Callable[[GsiGameState], None]] = None,
        on_state_update: Optional[Callable[[GsiGameState], None]] = None,
        max_requests: int = 50000,
    ) -> None:
        self.host = "127.0.0.1"
        self.requested_port = int(port)
        self.auth_token = auth_token
        self.on_hero_selection_start = on_hero_selection_start
        self.on_hero_selection_end = on_hero_selection_end
        self.on_state_update = on_state_update
        self.max_requests = int(max_requests)

        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._request_count: int = 0
        self._was_in_hero_selection: bool = False
        self.latest_state: Optional[GsiGameState] = None

    @property
    def bound_port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self.requested_port

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._thread is not None and self._thread.is_alive()

    def _handle_payload(self, payload: Dict[str, Any]) -> Tuple[int, str]:
        with self._lock:
            if self._request_count >= self.max_requests:
                return 429, "max_requests reached"
            self._request_count += 1

            if self.auth_token:
                sent_token = (payload.get("auth") or {}).get("token")
                if sent_token != self.auth_token:
                    return 403, "invalid token"

            state = parse_gsi_payload(payload)
            self.latest_state = state

            started = state.in_hero_selection and not self._was_in_hero_selection
            ended = state.is_post_draft and self._was_in_hero_selection
            if state.in_hero_selection:
                self._was_in_hero_selection = True
            elif state.is_post_draft:
                self._was_in_hero_selection = False

        if started and self.on_hero_selection_start:
            self.on_hero_selection_start(state)
        if ended and self.on_hero_selection_end:
            self.on_hero_selection_end(state)
        if self.on_state_update:
            self.on_state_update(state)
        return 200, "ok"

    def start(self) -> int:
        """Starts the loopback-only HTTP server and returns the bound port."""
        if self.is_running:
            return self.bound_port

        listener = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                try:
                    raw_len = self.headers.get("Content-Length", "0")
                    content_len = int(raw_len)
                except ValueError:
                    self.send_response(400)
                    self.end_headers()
                    return

                if content_len <= 0 or content_len > MAX_PAYLOAD_BYTES:
                    self.send_response(413 if content_len > MAX_PAYLOAD_BYTES else 400)
                    self.end_headers()
                    return

                try:
                    body = self.rfile.read(content_len)
                    payload = json.loads(body.decode("utf-8"))
                    if not isinstance(payload, dict):
                        self.send_response(400)
                        self.end_headers()
                        return
                except Exception:
                    self.send_response(400)
                    self.end_headers()
                    return

                code, msg = listener._handle_payload(payload)
                self.send_response(code)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(msg.encode("utf-8"))

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer((self.host, self.requested_port), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.bound_port

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        self._thread = None
