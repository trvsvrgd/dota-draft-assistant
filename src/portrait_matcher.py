"""
Hero Portrait Matcher for Dota 2 Live Draft Assistant (Pure Pillow + NumPy).
- Manages cached canonical hero top-bar portraits in data/cache/hero_portraits/<hero_id>.png
  (syncable from Valve's official CDN via `sync_portraits()`, with deterministic procedural
  fallback templates for offline / sandboxed testing).
- Precomputes L2-normalized compact RGB + Sobel-gradient + color-histogram feature vectors
  into a single (N_heroes, D) float32 matrix so matching all 10 top-bar slots executes in
  one vectorized matrix multiply (< 5 ms).
- Distinguishes EMPTY, HOVERED (desaturated/dimmed), and LOCKED (full saturation) slot states.
- Supports red-slash/red-tint masked matching for Turbo banned hero portrait tiles.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import requests
from PIL import Image, ImageDraw

from src.constants import HERO_BY_NAME, HERO_DATABASE

STEAM_CDN_BASE = "https://cdn.cloudflare.steamstatic.com/apps/dota2/images/dota_react/heroes"

# Explicit overrides where Dota 2 internal CDN slugs differ from lower-snake hero names
HERO_CDN_SLUGS: Dict[str, str] = {
    "Anti-Mage": "antimage",
    "Centaur Warrunner": "centaur",
    "Clockwerk": "rattletrap",
    "Doom": "doom_bringer",
    "Io": "wisp",
    "Lifestealer": "life_stealer",
    "Magnus": "magnataur",
    "Nature's Prophet": "furion",
    "Necrophos": "necrolyte",
    "Outworld Destroyer": "obsidian_destroyer",
    "Queen of Pain": "queenofpain",
    "Shadow Fiend": "nevermore",
    "Timbersaw": "shredder",
    "Treant Protector": "treant",
    "Underlord": "abyssal_underlord",
    "Vengeful Spirit": "vengefulspirit",
    "Windranger": "windrunner",
    "Wraith King": "skeleton_king",
    "Zeus": "zuus",
}

ATTR_BASE_PALETTES: Dict[str, Tuple[Tuple[int, int, int], Tuple[int, int, int]]] = {
    "str": ((168, 52, 46), (235, 138, 72)),
    "agi": ((44, 152, 92), (120, 224, 165)),
    "int": ((48, 108, 188), (112, 198, 245)),
    "all": ((132, 76, 178), (222, 178, 92)),
}

FEATURE_W = 32
FEATURE_H = 18


def hero_name_to_cdn_slug(hero_name: str) -> str:
    """Converts a canonical Dota 2 hero name to its Valve CDN image slug."""
    if hero_name in HERO_CDN_SLUGS:
        return HERO_CDN_SLUGS[hero_name]
    slug = hero_name.lower().replace("'", "").replace("-", "_").replace(" ", "_")
    while "__" in slug:
        slug = slug.replace("__", "_")
    return slug.strip("_")


@dataclass
class PortraitSlotDetection:
    """Visual classification result for one top-bar draft hero portrait slot."""
    side: str  # "Radiant" | "Dire"
    slot_index: int  # 0..4
    state: str  # "EMPTY" | "HOVERED" | "LOCKED"
    hero_name: Optional[str]
    confidence: float
    bbox: Tuple[int, int, int, int]  # (x0, y0, x1, y1) in image pixels
    sat_ratio: float = 0.0
    lum_ratio: float = 0.0
    mean_sat: float = 0.0
    lum_std: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "side": self.side,
            "slot_index": self.slot_index,
            "state": self.state,
            "hero_name": self.hero_name,
            "confidence": round(self.confidence, 4),
            "bbox": list(self.bbox),
            "sat_ratio": round(self.sat_ratio, 3),
            "lum_ratio": round(self.lum_ratio, 3),
            "mean_sat": round(self.mean_sat, 2),
            "lum_std": round(self.lum_std, 2),
        }


def _compute_image_stats(arr_rgb: np.ndarray) -> Tuple[float, float, float]:
    """Returns (mean_saturation, mean_luminance, luminance_std) for an uint8/float RGB crop."""
    f = arr_rgb.astype(np.float32)
    lum = 0.299 * f[:, :, 0] + 0.587 * f[:, :, 1] + 0.114 * f[:, :, 2]
    sat = np.max(f, axis=2) - np.min(f, axis=2)
    return float(np.mean(sat)), float(np.mean(lum)), float(np.std(lum))


def _inpaint_red_slash(arr: np.ndarray) -> np.ndarray:
    """Replaces pure bright crimson diagonal ban-slash pixels with local channel median and
    softens global red tint so banned portrait tiles match clean hero templates."""
    f = arr.astype(np.float32).copy()
    r = f[:, :, 0]
    g = f[:, :, 1]
    b = f[:, :, 2]
    max_gb = np.maximum(g, b)
    # Only mask pure bright crimson slash/border strokes (a diagonal slash covers < 20% of pixels)
    slash_mask = (r > 185.0) & (g < 90.0) & (b < 90.0) & ((r - max_gb) > 110.0)
    if np.any(slash_mask) and np.mean(slash_mask) < 0.22:
        valid = ~slash_mask
        for ch in range(3):
            med = float(np.median(f[:, :, ch][valid]))
            f[:, :, ch][slash_mask] = med
    # Undo uniform red tint by balancing per-channel scale around global luminance range
    global_mean = float(np.mean(f))
    global_std = max(float(np.std(f)), 1.0)
    for ch in range(3):
        c = f[:, :, ch]
        c_std = float(np.std(c))
        if c_std > 2.0:
            f[:, :, ch] = ((c - float(np.mean(c))) / c_std) * global_std + global_mean
    return np.clip(f, 0.0, 255.0).astype(np.float32)


def _extract_feature_parts(
    img: Image.Image,
    crop_inner: bool = True,
    red_slash_mask: bool = False,
) -> Tuple[np.ndarray, np.ndarray, float, float, float]:
    """Extracts (full_vec, lum_grad_vec, mean_sat, mean_lum, lum_std) from a portrait ROI."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    if crop_inner and w >= 20 and h >= 12:
        dx = max(1, int(round(w * 0.08)))
        dy = max(1, int(round(h * 0.08)))
        if w - 2 * dx >= 8 and h - 2 * dy >= 6:
            rgb = rgb.crop((dx, dy, w - dx, h - dy))

    resized = rgb.resize((FEATURE_W, FEATURE_H), Image.Resampling.BILINEAR)
    raw_arr = np.asarray(resized, dtype=np.float32)
    mean_sat, mean_lum, lum_std = _compute_image_stats(raw_arr)

    if red_slash_mask:
        arr = _inpaint_red_slash(raw_arr)
    else:
        arr = raw_arr

    # 1. Luminance (zero-mean unit-norm)
    lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    lum_zm = lum - float(np.mean(lum))
    lum_norm = float(np.linalg.norm(lum_zm))
    lum_vec = (lum_zm / max(lum_norm, 1e-6)).reshape(-1)

    # 2. Spatial luminance gradients (Sobel-like differences)
    gx = lum[:, 1:] - lum[:, :-1]
    gy = lum[1:, :] - lum[:-1, :]
    gx_flat = gx.reshape(-1)
    gy_flat = gy.reshape(-1)
    gx_vec = gx_flat / max(float(np.linalg.norm(gx_flat)), 1e-6)
    gy_vec = gy_flat / max(float(np.linalg.norm(gy_flat)), 1e-6)

    # 3. Zero-mean normalized RGB vector
    rgb_zm = arr - np.mean(arr, axis=(0, 1), keepdims=True)
    rgb_flat = rgb_zm.reshape(-1)
    rgb_vec = rgb_flat / max(float(np.linalg.norm(rgb_flat)), 1e-6)

    # 4. 8-bin per-channel color histogram (24 dims)
    hist_parts: List[np.ndarray] = []
    for ch in range(3):
        h_counts, _ = np.histogram(arr[:, :, ch], bins=8, range=(0.0, 256.0))
        h_f = h_counts.astype(np.float32)
        h_f /= max(float(np.sum(h_f)), 1e-6)
        hist_parts.append(h_f)
    hist_vec = np.concatenate(hist_parts)
    hist_vec = hist_vec / max(float(np.linalg.norm(hist_vec)), 1e-6)

    lum_grad = np.concatenate([lum_vec, gx_vec * 0.9, gy_vec * 0.9]).astype(np.float32)
    lum_grad /= max(float(np.linalg.norm(lum_grad)), 1e-6)

    full_vec = np.concatenate([
        lum_vec * 0.9,
        gx_vec * 0.85,
        gy_vec * 0.85,
        rgb_vec * 0.70,
        hist_vec * 0.30,
    ]).astype(np.float32)
    full_vec /= max(float(np.linalg.norm(full_vec)), 1e-6)

    return full_vec, lum_grad, mean_sat, mean_lum, lum_std


class HeroPortraitMatcher:
    """Fast vectorized matcher for Dota 2 top-bar hero portraits and ban tiles."""

    EMPTY_LUM_STD_THRESHOLD = 5.5
    MATCH_SCORE_THRESHOLD = 0.54
    BAN_MATCH_SCORE_THRESHOLD = 0.36
    HOVER_SAT_RATIO_THRESHOLD = 0.62
    HOVER_LUM_RATIO_THRESHOLD = 0.74
    HOVER_MEAN_SAT_FLOOR = 28.0
    # Calibrated thresholds for real Dota 2 slanted parallelogram portraits (3440x1440 verified)
    REAL_LOCKED_SCORE_THRESHOLD = 0.44
    REAL_HOVER_SCORE_THRESHOLD = 0.42
    REAL_HOVER_LUM_STD_FLOOR = 7.5

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        force_procedural: bool = False,
    ) -> None:
        base_dir = Path(__file__).resolve().parent.parent
        self.cache_dir = cache_dir or (base_dir / "data" / "cache")
        self.portraits_dir = self.cache_dir / "hero_portraits"
        self.portraits_dir.mkdir(parents=True, exist_ok=True)
        self.force_procedural = bool(force_procedural)
        self._cdn_portraits_loaded: int = 0

        self._hero_names: List[str] = []
        self._hero_ids: List[int] = []
        self._template_images: Dict[str, Image.Image] = {}
        self._template_matrix: np.ndarray = np.zeros((0, 1), dtype=np.float32)
        self._lum_grad_matrix: np.ndarray = np.zeros((0, 1), dtype=np.float32)
        self._ref_sat: np.ndarray = np.zeros((0,), dtype=np.float32)
        self._ref_lum: np.ndarray = np.zeros((0,), dtype=np.float32)

        self.rebuild_index()

    @property
    def uses_cdn_portraits(self) -> bool:
        return (not self.force_procedural) and (self._cdn_portraits_loaded > 0)

    def _portrait_path(self, hero_id: int) -> Path:
        return self.portraits_dir / f"{hero_id}.png"

    def sync_portraits(self, timeout: float = 4.0, max_heroes: int = 150) -> int:
        """Downloads missing official hero portraits from Valve CDN with a hard max_heroes cap.
        Returns count of newly downloaded portraits."""
        downloaded = 0
        headers = {"User-Agent": "DotaDraftAssistant/1.0"}
        for idx, hero in enumerate(HERO_DATABASE):
            if idx >= max_heroes:
                break
            hid = int(hero["id"])
            hname = hero["name"]
            out_path = self._portrait_path(hid)
            if out_path.exists() and out_path.stat().st_size > 200:
                continue
            slug = hero_name_to_cdn_slug(hname)
            url = f"{STEAM_CDN_BASE}/{slug}.png"
            try:
                resp = requests.get(url, headers=headers, timeout=timeout)
                if resp.status_code == 200 and len(resp.content) > 500:
                    out_path.write_bytes(resp.content)
                    downloaded += 1
            except Exception:
                continue
        if downloaded > 0:
            self.rebuild_index()
        return downloaded

    @staticmethod
    def generate_procedural_portrait(
        hero_id: int,
        hero_name: str,
        size: Tuple[int, int] = (64, 36),
    ) -> Image.Image:
        """Generates a deterministic, high-contrast, visually distinct procedural portrait
        for offline/sandbox testing when Valve CDN artwork is not cached locally."""
        w, h = size
        hero_info = HERO_BY_NAME.get(hero_name, {})
        attr = str(hero_info.get("attr", "all"))
        base_c1, base_c2 = ATTR_BASE_PALETTES.get(attr, ATTR_BASE_PALETTES["all"])

        rng = np.random.default_rng(seed=hero_id * 9973 + 137)

        # Pick hero-specific accent tint so same-attribute heroes stay orthogonal
        c1 = np.array([
            int(rng.integers(25, 240)),
            int(rng.integers(25, 240)),
            int(rng.integers(25, 240)),
        ], dtype=np.float32)
        c2 = np.array(base_c1, dtype=np.float32) * 0.45 + np.array([
            int(rng.integers(20, 245)),
            int(rng.integers(20, 245)),
            int(rng.integers(20, 245)),
        ], dtype=np.float32) * 0.55
        c3 = np.array(base_c2, dtype=np.float32) * 0.35 + np.array([
            int(rng.integers(30, 250)),
            int(rng.integers(30, 250)),
            int(rng.integers(30, 250)),
        ], dtype=np.float32) * 0.65

        # Directional background gradient with unique angle per hero
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        xn = xx / max(1.0, float(w - 1))
        yn = yy / max(1.0, float(h - 1))
        theta = float(rng.uniform(0.0, np.pi * 2.0))
        grad = np.clip(0.5 + 0.5 * ((xn - 0.5) * np.cos(theta) + (yn - 0.5) * np.sin(theta)) * 2.0, 0.0, 1.0)
        bg = (c1[None, None, :] * (1.0 - grad[:, :, None]) + c2[None, None, :] * grad[:, :, None])
        img = Image.fromarray(np.clip(bg, 0, 255).astype(np.uint8))
        draw = ImageDraw.Draw(img)

        # Draw 4 deterministic high-contrast geometric emblems (unique spatial layout per hero)
        for shape_idx in range(4):
            color_raw = c3 if shape_idx % 2 == 0 else (255.0 - c1 * 0.6)
            col = tuple(int(np.clip(v, 15, 250)) for v in color_raw)
            if shape_idx == 2:
                col = tuple(int(rng.integers(20, 250)) for _ in range(3))
            cx = int(rng.integers(int(w * 0.12), int(w * 0.88)))
            cy = int(rng.integers(int(h * 0.14), int(h * 0.86)))
            rw = int(rng.integers(max(4, w // 10), max(8, w // 3)))
            rh = int(rng.integers(max(4, h // 8), max(7, h // 2)))
            mode = (hero_id + shape_idx) % 4
            if mode == 0:
                draw.ellipse([cx - rw, cy - rh, cx + rw, cy + rh], fill=col)
            elif mode == 1:
                draw.rectangle([cx - rw, cy - rh, cx + rw, cy + rh], fill=col)
            elif mode == 2:
                pts = [(cx, cy - rh), (cx + rw, cy), (cx, cy + rh), (cx - rw, cy)]
                draw.polygon(pts, fill=col)
            else:
                pts = [(cx - rw, cy + rh), (cx, cy - rh), (cx + rw, cy + rh)]
                draw.polygon(pts, fill=col)

        # Unique bold diagonal/horizontal accent bar to boost gradient orthogonality
        bar_col = tuple(int(rng.integers(180, 255)) if i == int(hero_id % 3) else int(rng.integers(20, 120)) for i in range(3))
        if hero_id % 2 == 0:
            y_bar = int(rng.integers(4, max(6, h - 6)))
            draw.line([(0, y_bar), (w, int(h - y_bar))], fill=bar_col, width=max(2, h // 12))
        else:
            x_bar = int(rng.integers(6, max(8, w - 6)))
            draw.line([(x_bar, 0), (int(w - x_bar), h)], fill=bar_col, width=max(2, w // 18))

        return img

    def get_hero_portrait_image(
        self,
        hero_name: str,
        size: Tuple[int, int] = (64, 36),
    ) -> Image.Image:
        """Returns the cached Valve CDN portrait if available, otherwise the deterministic procedural portrait."""
        base = self._template_images.get(hero_name)
        if base is None:
            info = HERO_BY_NAME.get(hero_name)
            hid = int(info["id"]) if info else abs(hash(hero_name)) % 1000
            p_path = self._portrait_path(hid)
            if (not self.force_procedural) and p_path.exists() and p_path.stat().st_size > 200:
                try:
                    base = Image.open(p_path).convert("RGB")
                except Exception:
                    base = None
            if base is None:
                base = self.generate_procedural_portrait(hid, hero_name, size=(96, 54))
            self._template_images[hero_name] = base
        if base.size != size:
            return base.resize(size, Image.Resampling.BILINEAR)
        return base.copy()

    def rebuild_index(self) -> None:
        """Builds the (N_heroes, D) float32 template matrices for single-matmul top-bar matching."""
        hero_names: List[str] = []
        hero_ids: List[int] = []
        full_vecs: List[np.ndarray] = []
        lg_vecs: List[np.ndarray] = []
        ref_sats: List[float] = []
        ref_lums: List[float] = []

        self._cdn_portraits_loaded = 0
        self._template_images.clear()
        for hero in HERO_DATABASE:
            hid = int(hero["id"])
            hname = hero["name"]
            p_path = self._portrait_path(hid)
            img: Optional[Image.Image] = None
            if (not self.force_procedural) and p_path.exists() and p_path.stat().st_size > 200:
                try:
                    img = Image.open(p_path).convert("RGB")
                    self._cdn_portraits_loaded += 1
                except Exception:
                    img = None
            if img is None:
                img = self.generate_procedural_portrait(hid, hname, size=(96, 54))
            self._template_images[hname] = img

            full_v, lg_v, mean_sat, mean_lum, _lum_std = _extract_feature_parts(
                img, crop_inner=True, red_slash_mask=False
            )
            hero_names.append(hname)
            hero_ids.append(hid)
            full_vecs.append(full_v)
            lg_vecs.append(lg_v)
            ref_sats.append(max(mean_sat, 1.0))
            ref_lums.append(max(mean_lum, 1.0))

        self._hero_names = hero_names
        self._hero_ids = hero_ids
        if full_vecs:
            self._template_matrix = np.vstack(full_vecs).astype(np.float32)
            self._lum_grad_matrix = np.vstack(lg_vecs).astype(np.float32)
            self._ref_sat = np.array(ref_sats, dtype=np.float32)
            self._ref_lum = np.array(ref_lums, dtype=np.float32)

    @staticmethod
    def _deskew_parallelogram(
        band_rgb: Image.Image,
        x0_top: float,
        x1_top: float,
        y0: int,
        y1: int,
        shear_px: float,
    ) -> Image.Image:
        """Extracts a slanted Dota 2 top-bar parallelogram portrait into an upright rectangle.
        At top edge y=y0, left edge is x0_top; at bottom edge y=y1, left edge is x0_top + shear_px."""
        w_slot = max(8, int(round(x1_top - x0_top)))
        h_slot = max(8, int(round(y1 - y0)))
        slope = float(shear_px) / max(1.0, float(h_slot))
        return band_rgb.transform(
            (w_slot, h_slot),
            Image.Transform.AFFINE,
            (1.0, slope, float(x0_top), 0.0, 1.0, float(y0)),
            resample=Image.Resampling.BILINEAR,
        )

    def _match_top_bar_slanted(
        self,
        image: Image.Image,
        geometry: Dict[str, Any],
    ) -> Dict[str, List[PortraitSlotDetection]]:
        """De-skewed matcher for real Dota 2 top-bar portraits with per-slot TOP/BOT bar detection."""
        result: Dict[str, List[PortraitSlotDetection]] = {"Radiant": [], "Dire": []}
        w = int(geometry["width"])
        h = int(geometry["height"])
        shear_px = float(geometry.get("shear_px", 0.0))
        locked_y0 = max(0, int(geometry.get("locked_portrait_y0", int(round(0.0056 * h)))))
        locked_y1 = min(h, max(locked_y0 + 8, int(geometry.get("locked_portrait_y1", int(round(0.0660 * h))))))
        hover_y0 = max(0, int(geometry.get("hover_portrait_y0", 0)))
        hover_y1 = min(h, max(hover_y0 + 8, int(geometry.get("hover_portrait_y1", int(round(0.0604 * h))))))
        band_h = min(h, max(locked_y1, hover_y1) + 2)
        band_rgb = image.crop((0, 0, w, band_h)).convert("RGB")

        bar_pos_map = geometry.get("slot_bar_pos", {})
        rad_top = geometry.get("rad_top_bounds", geometry["rad_bounds"])
        dire_top = geometry.get("dire_top_bounds", geometry["dire_bounds"])

        locked_items: List[Tuple[str, int, Tuple[int, int, int, int], np.ndarray, float, float, float]] = []
        hover_items: List[Tuple[str, int, Tuple[int, int, int, int], np.ndarray, np.ndarray, float, float, float]] = []
        out_by_side_slot: Dict[Tuple[str, int], PortraitSlotDetection] = {}

        for side, bounds, side_shear in (("Radiant", rad_top, +shear_px), ("Dire", dire_top, -shear_px)):
            side_bars = bar_pos_map.get(side, ["NONE"] * 5)
            for s_idx, (x_lo, x_hi) in enumerate(bounds):
                bar_pos = side_bars[s_idx] if s_idx < len(side_bars) else "NONE"
                x0_top = float(w * x_lo)
                x1_top = float(w * x_hi)
                if bar_pos == "TOP":
                    bbox = (
                        max(0, int(round(min(x0_top, x0_top + side_shear)))),
                        locked_y0,
                        min(w, int(round(max(x1_top, x1_top + side_shear)))),
                        locked_y1,
                    )
                    crop = self._deskew_parallelogram(band_rgb, x0_top, x1_top, locked_y0, locked_y1, side_shear)
                    f_vec, _lg_vec, mean_sat, mean_lum, lum_std = _extract_feature_parts(
                        crop, crop_inner=True, red_slash_mask=False
                    )
                    locked_items.append((side, s_idx, bbox, f_vec, mean_sat, mean_lum, lum_std))
                elif bar_pos == "BOT":
                    bbox = (
                        max(0, int(round(min(x0_top, x0_top + side_shear)))),
                        hover_y0,
                        min(w, int(round(max(x1_top, x1_top + side_shear)))),
                        hover_y1,
                    )
                    crop = self._deskew_parallelogram(band_rgb, x0_top, x1_top, hover_y0, hover_y1, side_shear)
                    f_vec, lg_vec, mean_sat, mean_lum, lum_std = _extract_feature_parts(
                        crop, crop_inner=True, red_slash_mask=False
                    )
                    hover_items.append((side, s_idx, bbox, f_vec, lg_vec, mean_sat, mean_lum, lum_std))
                else:
                    bbox = (max(0, int(round(x0_top))), hover_y0, min(w, int(round(x1_top))), locked_y1)
                    out_by_side_slot[(side, s_idx)] = PortraitSlotDetection(
                        side=side, slot_index=s_idx, state="EMPTY", hero_name=None, confidence=0.0, bbox=bbox
                    )

        if locked_items:
            q_mat = np.vstack([it[3] for it in locked_items]).astype(np.float32)
            sim_mat = q_mat @ self._template_matrix.T
            for row_i, (side, s_idx, bbox, _fv, mean_sat, mean_lum, lum_std) in enumerate(locked_items):
                scores = sim_mat[row_i]
                bi = int(np.argmax(scores))
                bs = float(scores[bi])
                hero = self._hero_names[bi]
                sat_r = mean_sat / float(self._ref_sat[bi])
                lum_r = mean_lum / float(self._ref_lum[bi])
                if lum_std >= self.EMPTY_LUM_STD_THRESHOLD and bs >= self.REAL_LOCKED_SCORE_THRESHOLD:
                    state, matched = "LOCKED", hero
                else:
                    state, matched = "EMPTY", None
                out_by_side_slot[(side, s_idx)] = PortraitSlotDetection(
                    side=side, slot_index=s_idx, state=state, hero_name=matched,
                    confidence=bs, bbox=bbox, sat_ratio=sat_r, lum_ratio=lum_r,
                    mean_sat=mean_sat, lum_std=lum_std,
                )

        if hover_items:
            q_full = np.vstack([it[3] for it in hover_items]).astype(np.float32)
            q_lg = np.vstack([it[4] for it in hover_items]).astype(np.float32)
            # Grayscale/gradient-heavy scoring for desaturated Dota 2 hovered portraits
            sim_mat = 0.25 * (q_full @ self._template_matrix.T) + 0.75 * (q_lg @ self._lum_grad_matrix.T)
            for row_i, (side, s_idx, bbox, _fv, _lg, mean_sat, mean_lum, lum_std) in enumerate(hover_items):
                scores = sim_mat[row_i]
                bi = int(np.argmax(scores))
                bs = float(scores[bi])
                hero = self._hero_names[bi]
                sat_r = mean_sat / float(self._ref_sat[bi])
                lum_r = mean_lum / float(self._ref_lum[bi])
                if lum_std >= self.REAL_HOVER_LUM_STD_FLOOR and bs >= self.REAL_HOVER_SCORE_THRESHOLD:
                    state, matched = "HOVERED", hero
                else:
                    state, matched = "EMPTY", None
                out_by_side_slot[(side, s_idx)] = PortraitSlotDetection(
                    side=side, slot_index=s_idx, state=state, hero_name=matched,
                    confidence=bs, bbox=bbox, sat_ratio=sat_r, lum_ratio=lum_r,
                    mean_sat=mean_sat, lum_std=lum_std,
                )

        for side in ("Radiant", "Dire"):
            for s_idx in range(5):
                if (side, s_idx) in out_by_side_slot:
                    result[side].append(out_by_side_slot[(side, s_idx)])
        return result

    def match_top_bar(
        self,
        image: Image.Image,
        geometry: Dict[str, Any],
    ) -> Dict[str, List[PortraitSlotDetection]]:
        """Matches all 5 Radiant + 5 Dire top-bar hero portrait slots in one vectorized matmul.
        Automatically uses affine de-skewed matching for real Dota 2 slanted portraits."""
        result: Dict[str, List[PortraitSlotDetection]] = {"Radiant": [], "Dire": []}
        if self._template_matrix.shape[0] == 0:
            return result

        if geometry.get("slanted", False):
            return self._match_top_bar_slanted(image, geometry)

        w = int(geometry["width"])
        h = int(geometry["height"])
        py0 = max(0, min(h - 2, int(geometry["portrait_y0"])))
        py1 = max(py0 + 2, min(h, int(geometry["portrait_y1"])))
        # Crop only the portrait row before RGB conversion (avoids full 1080p copy)
        band_rgb = image.crop((0, py0, w, py1)).convert("RGB")

        rois: List[Tuple[str, int, Tuple[int, int, int, int]]] = []
        vecs: List[np.ndarray] = []
        stats: List[Tuple[float, float, float]] = []

        for side, bounds in (("Radiant", geometry["rad_bounds"]), ("Dire", geometry["dire_bounds"])):
            for s_idx, (x_lo, x_hi) in enumerate(bounds):
                px0 = max(0, min(w - 2, int(w * x_lo) + 4))
                px1 = max(px0 + 2, min(w, int(w * x_hi) - 4))
                bbox = (px0, py0, px1, py1)
                crop = band_rgb.crop((px0, 0, px1, py1 - py0))
                f_vec, _lg_vec, mean_sat, mean_lum, lum_std = _extract_feature_parts(
                    crop, crop_inner=True, red_slash_mask=False
                )
                rois.append((side, s_idx, bbox))
                vecs.append(f_vec)
                stats.append((mean_sat, mean_lum, lum_std))

        query_mat = np.vstack(vecs).astype(np.float32)
        # Single vectorized matrix multiply: (10, D) @ (D, N_heroes) -> (10, N_heroes)
        sim_mat = query_mat @ self._template_matrix.T

        for row_idx, (side, s_idx, bbox) in enumerate(rois):
            mean_sat, mean_lum, lum_std = stats[row_idx]
            scores = sim_mat[row_idx]
            best_i = int(np.argmax(scores))
            best_score = float(scores[best_i])
            best_hero = self._hero_names[best_i]
            sat_ratio = mean_sat / float(self._ref_sat[best_i])
            lum_ratio = mean_lum / float(self._ref_lum[best_i])

            if lum_std < self.EMPTY_LUM_STD_THRESHOLD or best_score < self.MATCH_SCORE_THRESHOLD:
                state = "EMPTY"
                matched_hero: Optional[str] = None
            elif (
                sat_ratio < self.HOVER_SAT_RATIO_THRESHOLD
                or lum_ratio < self.HOVER_LUM_RATIO_THRESHOLD
                or mean_sat < self.HOVER_MEAN_SAT_FLOOR
            ):
                state = "HOVERED"
                matched_hero = best_hero
            else:
                state = "LOCKED"
                matched_hero = best_hero

            result[side].append(
                PortraitSlotDetection(
                    side=side,
                    slot_index=s_idx,
                    state=state,
                    hero_name=matched_hero,
                    confidence=best_score,
                    bbox=bbox,
                    sat_ratio=sat_ratio,
                    lum_ratio=lum_ratio,
                    mean_sat=mean_sat,
                    lum_std=lum_std,
                )
            )
        return result

    def match_banned_crop(self, crop: Image.Image) -> Optional[Tuple[str, float]]:
        """Matches a red-slashed/red-tinted Turbo ban tile against canonical hero templates.
        Compares both red-slash-masked and raw normalized views so all 126 heroes (including
        warm/crimson hero palettes) match reliably."""
        if self._template_matrix.shape[0] == 0:
            return None
        best_hero: Optional[str] = None
        best_score: float = -1.0
        for use_mask in (True, False):
            full_v, lg_v, _ms, _ml, lum_std = _extract_feature_parts(
                crop, crop_inner=True, red_slash_mask=use_mask
            )
            if lum_std < 6.0:
                continue
            # Blend full masked similarity with luminance+gradient similarity (robust to red tint)
            sim_full = self._template_matrix @ full_v
            sim_lg = self._lum_grad_matrix @ lg_v
            blended = 0.45 * sim_full + 0.55 * sim_lg
            bi = int(np.argmax(blended))
            bs = float(blended[bi])
            if bs > best_score:
                best_score = bs
                best_hero = self._hero_names[bi]
        if best_hero is not None and best_score >= self.BAN_MATCH_SCORE_THRESHOLD:
            return best_hero, best_score
        return None
