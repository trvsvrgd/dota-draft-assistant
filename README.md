# Dota 2 Live Draft Assistant (Borderless Overlay · Sub-Second Vision · Legend Turbo)

A borderless dark-mode desktop draft assistant designed to live on your **secondary monitor** while scanning your **Dota 2 screen** continuously for **3 minutes (180 seconds)** at `0.5s` intervals during the draft, detecting picks, hovers, visual bans, and Turbo Double-Pick Bans in sub-second latency.

![Dota 2 Live Draft Assistant Preview](data/demo_preview.gif)

---

## Pre-Populated 9-Player Roster

The tool comes pre-configured and synced with your 9 fixed players:
1. **Actual Cannibal** — `https://www.dotabuff.com/players/69131618`
2. **Bubbles** — `https://www.dotabuff.com/players/41496613`
3. **PATTY** — `https://www.dotabuff.com/players/132317425`
4. **Gorterlicious** — `https://www.dotabuff.com/players/41829384`
5. **Dominos Delivery Service** — `https://www.dotabuff.com/players/99303768`
6. **Gir** — `https://www.dotabuff.com/players/41782007`
7. **KAAAAHN!** — `https://www.dotabuff.com/players/43653137`
8. **Rand McNally** — `https://www.dotabuff.com/players/101082489`
9. **jeremytodd1** — `https://www.dotabuff.com/players/36346660`

---

## Quick Start & CLI Modes

```bat
:: Double-click or run the GUI launcher
.\start_draft_assistant.bat
```

| Command | Purpose |
| :--- | :--- |
| `python main.py` | Launch borderless dark-mode GUI on secondary monitor. |
| `python main.py --check-only` | Run startup patch / Legend Turbo / 9-player verification and exit. |
| `python main.py --demo` | Run multi-step terminal draft simulation with live millisecond telemetry. |
| `python main.py --demo --debug-vision` | Also save annotated ROI overlay PNGs to `data/cache/debug_vision/`. |
| `python main.py --demo --record [dir]` | Record deduplicated golden keyframes + `telemetry.jsonl` + `manifest.json`. |
| `python main.py --record-live [dir]` | Record deduplicated keyframes directly from a live Dota 2 draft window (hard capped at 400 frames). |
| `python main.py --replay <dir>` | Replay a recorded draft directory through `ReplayVerifier` and report precision/recall, flickers, and latency. |
| `python main.py --sync-portraits` | Download missing official Dota 2 hero portraits from Valve CDN into `data/cache/hero_portraits/`. |
| `python main.py --backtest [--max-matches N]` | Replay historical Turbo drafts and evaluate scoring weights (hard capped at 200 matches / 125 grid steps). |
| `python main.py --verify-live [--offline-fallback]` | Run diagnostic check against a live Dota 2 Custom Practice Lobby (Turbo Mode). |
| `python main.py --gsi-port 3000` | Start optional loopback-only (`127.0.0.1`) Dota 2 Game State Integration listener alongside the GUI. |

---

## Live Verification Workflow (Custom Practice Lobby · Turbo Mode)

1. Launch **Dota 2** (Borderless Window recommended).
2. Create a **Custom Practice Lobby** with Game Mode set to **Turbo**.
3. Enter the **Hero Selection / Draft** screen.
4. Run:
   ```powershell
   python main.py --verify-live
   ```
5. Review the diagnostic PASS/FAIL table (window bbox, resolution/aspect ratio, detected side, matched friends per slot, portraits/hovers, visual bans, and per-stage millisecond timings) and inspect `data/cache/debug_vision/live_verify.png`.

To record a real match draft for offline replay debugging:
- Click **`Record Draft`** in the GUI top bar (auto-starts Live Scan if idle, shows live `Stop Recording (N frames)` counter, warns if `0` frames were saved, and caps at `400` deduplicated keyframes), or run `python main.py --record-live <output_dir> --debug-vision`.
- Replay directories store `frame_XXXX.png`, `telemetry.jsonl`, `manifest.json` (with `portrait_source`), and a `ground_truth.json` template verified by `python main.py --replay <output_dir>`.

**`21:9` Ultrawide (`3440x1440`) & Real Dota 2 Calibration:**
- Automatically detects Dota 2's centered `16:9` HUD inside `21:9`/`32:9` monitors with `h`-scaled ROI math, fast Win32 `BitBlt` capture, and non-draft lobby gating (`Draft Screen Detected: YES/NO`).
- Affine de-skews slanted top-bar parallelogram portraits with per-slot `TOP` (locked) / `BOT` (hovered/unpicked) bar classification and detects pre-draft `"Hero Banned"` card stamps using autocontrasted title OCR with thumbnail caching.

---

## Optional Local-Only Dota 2 GSI Setup

The optional GSI companion (`src/gsi_listener.py`) binds **strictly to `127.0.0.1`**, enforces a 256 KB payload cap and `max_requests` ceiling, and requires **zero Steam credentials**.

To enable automatic hero-selection start/stop detection and instant Radiant/Dire confirmation, manually create `gamestate_integration_draft_assistant.cfg` inside your Dota 2 `game/dota/cfg/gamestate_integration/` directory:

```text
"Dota 2 Live Draft Assistant"
{
    "uri"           "http://127.0.0.1:3000/"
    "timeout"       "5.0"
    "buffer"        "0.1"
    "throttle"      "0.2"
    "heartbeat"     "5.0"
    "data"
    {
        "provider"      "1"
        "map"           "1"
        "player"        "1"
        "hero"          "1"
        "draft"         "1"
    }
    "auth"
    {
        "token"         "dota_draft_assistant_local"
    }
}
```

Then start the app with:
```powershell
python main.py --gsi-port 3000
```

---

## Sub-Second Architecture & Performance SLAs

| Component | Implementation | Target SLA |
| :--- | :--- | :--- |
| **Player Name OCR** | Warm `PersistentWinOcrWorker` (WinRT `Windows.Media.Ocr`) + multi-scale (`64px`/`48px`) 10-slot isolated cell grid + roster locking (`0ms` OCR steady-state) | Cold `< 1500 ms`, steady `0 ms` |
| **Hero Portrait Matching** | Pure `Pillow` + `NumPy` vectorized `(10, D) @ (D, N)` matrix multiply; classifies `EMPTY`, `HOVERED` (desaturated/dimmed), and `LOCKED` | `p95 < 20 ms` |
| **Ban Detection & Rollback** | Translucent crimson-overlay / slash-masked tile matching (`126/126` hero accuracy) + **Turbo Double-Pick Ban rollback** (unlocks slot & forces instant re-rank) | `1` scan tick |
| **Recommendation Engine** | Hungarian squad assignment (`scipy.optimize.linear_sum_assignment`) over `30% Comfort / 25% Lane / 25% Synergy / 20% Meta` | `p95 < 25 ms` |
| **Steady-State Scan Tick** | Vision + ban check + diff-gated GUI (`draft_changed`) at `0.5s` cadence (`MAX_LIVE_SCAN_STEPS = 380`) | `p95 < 150 ms` |

---

## Weighted Hero & Role Recommendation Algorithm

The full algorithm is also built directly into the application under the **`Weighted Algorithm & Scoring Guide`** tab:

$$\text{Total Score} = 0.30 \times S_{\text{Comfort}} + 0.25 \times S_{\text{Lane}} + 0.25 \times S_{\text{Complement}} + 0.20 \times S_{\text{Meta}}$$

1. **Player Hero Comfort — `30%` Weight (`0–30 pts`)** — Active-patch **Turbo (`game_mode=23`, `significant=0`)** history with Bayesian smoothing and logarithmic volume scaling.
2. **Needed Lane Position & Optimal Squad Assignment — `25%` Weight (`0–25 pts`)** — Hungarian algorithm assigning unique `Pos 1..5` lanes and non-duplicate comfort picks.
3. **Team Complement, Pair Synergies & Enemy Counters — `25%` Weight (`0–25 pts`)** — Explicit duo combos, missing stun/frontline/init/push/save/damage mix, melee+ranged lane balance, and direct enemy counters.
4. **Active Patch Legend-Tier Turbo Win Rate — `20%` Weight (`0–20 pts`)** — Active-patch Legend Bracket (`Rank Tier 5`) Turbo win rates centered on `50.0%`.
