"""Modular 3D/1D .cube LUT engine and post-grading filter stage for Duffy_RealTimeGradingProcessor.

This module intentionally has no dependency on the ComfyUI server so it can be
unit-tested in isolation. All mathematical operations are designed for exact
parity with the WebGL2 fragment shader in ``src/RealTimeGradingProcessor.vue``.
"""

from __future__ import annotations

import logging
import math
import os
import struct
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn.functional as F

DEFAULT_LUTS_DIR = Path(__file__).resolve().parent.parent / "luts"
LUT_PLACEMENTS = ("post", "pre")
DIFFUSION_MODES = ("pro_mist", "orton")
MAX_LUT_PATH_LEN = 512
MAX_CACHED_LUTS = 16
MAX_3D_LUT_SIZE = 129
MAX_1D_LUT_SIZE = 65536
DLUT_MAGIC = b"DLUT"
DLUT_VERSION = 1
DLUT_HEADER_STRUCT = struct.Struct("<4sIII3f3f8x")  # 48 bytes


@dataclass(frozen=True)
class CubeLUT:
    """Parsed Adobe .cube 3D or 1D lookup table."""

    relative_id: str
    title: str
    lut_type: str  # "3d" or "1d"
    size: int
    domain_min: tuple[float, float, float]
    domain_max: tuple[float, float, float]
    # For 3D: shape [N, N, N, 3] in [B_idx, G_idx, R_idx, C] (Adobe R-fastest order)
    # For 1D: shape [N, 3]
    table: np.ndarray
    mtime_ns: int
    size_bytes: int


# Bounded thread-safe LRU cache: (resolved_root_str, rel_id, mtime_ns, size_bytes) -> CubeLUT
_LUT_CACHE: OrderedDict[tuple[str, str, int, int], CubeLUT] = OrderedDict()
_LUT_CACHE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Helpers & Parameter Schemas
# ---------------------------------------------------------------------------

def _clamp_float(value: Any, minimum: float, maximum: float, fallback: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(parsed):
        return fallback
    return max(minimum, min(maximum, parsed))


def _normalize_hex_color(hex_str: Any, fallback: str = "#000000") -> str:
    if not isinstance(hex_str, str):
        return fallback
    cleaned = hex_str.strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(c * 2 for c in cleaned)
    if len(cleaned) != 6:
        return fallback
    try:
        int(cleaned, 16)
    except ValueError:
        return fallback
    return f"#{cleaned.lower()}"


def _hex_to_rgb(hex_str: str) -> tuple[float, float, float]:
    normalized = _normalize_hex_color(hex_str, "#808080").lstrip("#")
    return (
        int(normalized[0:2], 16) / 255.0,
        int(normalized[2:4], 16) / 255.0,
        int(normalized[4:6], 16) / 255.0,
    )


def default_lut_params() -> dict[str, Any]:
    return {
        "enabled": False,
        "path": "",
        "strength": 1.0,
        "placement": "post",
    }


def default_filters_params() -> dict[str, Any]:
    """Extensible post-grading filter state (strictly bypassed when neutral)."""
    return {
        "enabled": False,
        "master_strength": 1.0,
        "split_toning": {
            "shadow_color": "#1e3a5f",
            "highlight_color": "#f59e0b",
            "balance": 0.0,
            "strength": 0.0,
        },
        "film_finish": {
            "vintage_fade": 0.0,
            "bleach_bypass": 0.0,
        },
        "halation": {
            "intensity": 0.0,
            "threshold": 0.78,
            "radius_pct": 1.2,
            "warmth": 0.85,
        },
        "diffusion": {
            "intensity": 0.0,
            "radius_pct": 1.5,
            "mode": "pro_mist",
        },
        "detail": {
            "clarity": 0.0,
            "usm_amount": 0.0,
            "usm_radius_pct": 0.25,
            "usm_threshold": 0.02,
        },
        "denoise": {
            "strength": 0.0,
            "radius_pct": 0.45,
            "edge_threshold": 0.12,
        },
    }


def sanitize_lut_id(raw_path: Any) -> str:
    """Normalize a relative LUT identifier to POSIX form, or return '' if invalid/empty."""
    if not isinstance(raw_path, str):
        return ""
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned or len(cleaned) > MAX_LUT_PATH_LEN:
        return ""
    if "\x00" in cleaned or ":" in cleaned or cleaned.startswith("/"):
        return ""
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return ""
    if not parts[-1].lower().endswith(".cube"):
        return ""
    return "/".join(parts)


def validate_lut_params(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return default_lut_params()
    path = sanitize_lut_id(raw.get("path", ""))
    placement = raw.get("placement", "post")
    if placement not in LUT_PLACEMENTS:
        placement = "post"
    return {
        "enabled": bool(raw.get("enabled", False)),
        "path": path,
        "strength": _clamp_float(raw.get("strength", 1.0), 0.0, 1.0, 1.0),
        "placement": placement,
    }


def validate_filters_params(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return default_filters_params()

    raw_st = raw.get("split_toning") if isinstance(raw.get("split_toning"), dict) else {}
    split_toning = {
        "shadow_color": _normalize_hex_color(raw_st.get("shadow_color", "#1e3a5f"), "#1e3a5f"),
        "highlight_color": _normalize_hex_color(raw_st.get("highlight_color", "#f59e0b"), "#f59e0b"),
        "balance": _clamp_float(raw_st.get("balance", 0.0), -1.0, 1.0, 0.0),
        "strength": _clamp_float(raw_st.get("strength", 0.0), 0.0, 1.0, 0.0),
    }

    raw_ff = raw.get("film_finish") if isinstance(raw.get("film_finish"), dict) else {}
    film_finish = {
        "vintage_fade": _clamp_float(raw_ff.get("vintage_fade", 0.0), 0.0, 1.0, 0.0),
        "bleach_bypass": _clamp_float(raw_ff.get("bleach_bypass", 0.0), 0.0, 1.0, 0.0),
    }

    raw_hal = raw.get("halation") if isinstance(raw.get("halation"), dict) else {}
    halation = {
        "intensity": _clamp_float(raw_hal.get("intensity", 0.0), 0.0, 1.5, 0.0),
        "threshold": _clamp_float(raw_hal.get("threshold", 0.78), 0.5, 1.0, 0.78),
        "radius_pct": _clamp_float(raw_hal.get("radius_pct", 1.2), 0.2, 4.0, 1.2),
        "warmth": _clamp_float(raw_hal.get("warmth", 0.85), 0.0, 1.0, 0.85),
    }

    raw_diff = raw.get("diffusion") if isinstance(raw.get("diffusion"), dict) else {}
    diff_mode = raw_diff.get("mode", "pro_mist")
    if diff_mode not in DIFFUSION_MODES:
        diff_mode = "pro_mist"
    diffusion = {
        "intensity": _clamp_float(raw_diff.get("intensity", 0.0), 0.0, 1.0, 0.0),
        "radius_pct": _clamp_float(raw_diff.get("radius_pct", 1.5), 0.3, 5.0, 1.5),
        "mode": diff_mode,
    }

    raw_det = raw.get("detail") if isinstance(raw.get("detail"), dict) else {}
    detail = {
        "clarity": _clamp_float(raw_det.get("clarity", 0.0), -1.0, 1.0, 0.0),
        "usm_amount": _clamp_float(raw_det.get("usm_amount", 0.0), 0.0, 2.0, 0.0),
        "usm_radius_pct": _clamp_float(raw_det.get("usm_radius_pct", 0.25), 0.05, 1.0, 0.25),
        "usm_threshold": _clamp_float(raw_det.get("usm_threshold", 0.02), 0.0, 0.2, 0.02),
    }

    raw_den = raw.get("denoise") if isinstance(raw.get("denoise"), dict) else {}
    denoise = {
        "strength": _clamp_float(raw_den.get("strength", 0.0), 0.0, 1.0, 0.0),
        "radius_pct": _clamp_float(raw_den.get("radius_pct", 0.45), 0.1, 1.5, 0.45),
        "edge_threshold": _clamp_float(raw_den.get("edge_threshold", 0.12), 0.02, 0.5, 0.12),
    }

    return {
        "enabled": bool(raw.get("enabled", False)),
        "master_strength": _clamp_float(raw.get("master_strength", 1.0), 0.0, 1.0, 1.0),
        "split_toning": split_toning,
        "film_finish": film_finish,
        "halation": halation,
        "diffusion": diffusion,
        "detail": detail,
        "denoise": denoise,
    }


def is_identity_lut(lut_params: dict[str, Any] | None) -> bool:
    if not isinstance(lut_params, dict):
        return True
    if not lut_params.get("enabled", False):
        return True
    if not sanitize_lut_id(lut_params.get("path", "")):
        return True
    if float(lut_params.get("strength", 1.0)) <= 1e-6:
        return True
    return False


def is_identity_filters(filters_params: dict[str, Any] | None) -> bool:
    if not isinstance(filters_params, dict):
        return True
    if not filters_params.get("enabled", False):
        return True
    if float(filters_params.get("master_strength", 1.0)) <= 1e-6:
        return True

    st = filters_params.get("split_toning") if isinstance(filters_params.get("split_toning"), dict) else {}
    if float(st.get("strength", 0.0)) > 1e-6:
        return False

    ff = filters_params.get("film_finish") if isinstance(filters_params.get("film_finish"), dict) else {}
    if float(ff.get("vintage_fade", 0.0)) > 1e-6 or float(ff.get("bleach_bypass", 0.0)) > 1e-6:
        return False

    hal = filters_params.get("halation") if isinstance(filters_params.get("halation"), dict) else {}
    if float(hal.get("intensity", 0.0)) > 1e-6:
        return False

    diff = filters_params.get("diffusion") if isinstance(filters_params.get("diffusion"), dict) else {}
    if float(diff.get("intensity", 0.0)) > 1e-6:
        return False

    det = filters_params.get("detail") if isinstance(filters_params.get("detail"), dict) else {}
    if abs(float(det.get("clarity", 0.0))) > 1e-6 or float(det.get("usm_amount", 0.0)) > 1e-6:
        return False

    den = filters_params.get("denoise") if isinstance(filters_params.get("denoise"), dict) else {}
    if float(den.get("strength", 0.0)) > 1e-6:
        return False

    return True


# ---------------------------------------------------------------------------
# Path Validation & Dynamic Folder Discovery
# ---------------------------------------------------------------------------

def resolve_lut_path(relative_id: str, luts_dir: Path | None = None) -> Path:
    """Resolve a relative .cube LUT identifier strictly inside ``luts_dir``.

    Raises ``ValueError`` for any invalid path, path-traversal attempt, or
    non-.cube extension.
    """
    normalized = sanitize_lut_id(relative_id)
    if not normalized:
        raise ValueError(f"Invalid LUT identifier: {relative_id!r}")

    root = (luts_dir or DEFAULT_LUTS_DIR).resolve()
    parts = normalized.split("/")
    candidate = (root.joinpath(*parts)).resolve(strict=False)

    if candidate == root or not candidate.is_relative_to(root):
        raise ValueError(f"LUT path escapes allowlisted LUTs directory: {relative_id!r}")

    return candidate


def resolve_lut_override(override_str: Any, luts_dir: Path | None = None) -> tuple[bool, str]:
    """Resolve an optional ``lut_override`` socket value into ``(enabled, rel_id)``.

    Returns:
      - ``(False, "")`` if ``override_str`` is ``"none"`` (case-insensitive) to explicitly disable LUT.
      - ``(True, normalized_rel_id)`` for a valid relative ``.cube`` path or unique stem match.
    Raises ``ValueError`` for invalid/traversal inputs.
    """
    if not isinstance(override_str, str):
        raise ValueError("lut_override must be a string.")
    trimmed = override_str.strip()
    if not trimmed:
        raise ValueError("Empty lut_override.")
    if trimmed.lower() == "none":
        return False, ""

    # 1. Direct relative .cube path inside luts/
    direct = sanitize_lut_id(trimmed)
    if direct:
        resolve_lut_path(direct, luts_dir=luts_dir)
        return True, direct

    # Reject traversal/absolute patterns before attempting shorthand name lookup
    if any(ch in trimmed for ch in ("\x00", ":", "/", "\\")) or trimmed in (".", ".."):
        raise ValueError(f"Invalid lut_override path: {override_str!r}")

    # 2. Shorthand stem lookup (e.g. "Apple Mono") against discovered catalog
    target_lower = trimmed[:-5].lower() if trimmed.lower().endswith(".cube") else trimmed.lower()
    catalog = discover_luts(luts_dir=luts_dir)
    for item in catalog.get("items", []):
        if item["name"].lower() == target_lower:
            return True, item["id"]

    # Fall back to standard path error (missing file) if caller passed a bare filename
    candidate = f"{trimmed}.cube" if not trimmed.lower().endswith(".cube") else trimmed
    rel = sanitize_lut_id(candidate)
    if not rel:
        raise ValueError(f"Invalid lut_override identifier: {override_str!r}")
    resolve_lut_path(rel, luts_dir=luts_dir)
    return True, rel


def lut_file_signature(
    lut_params: dict[str, Any] | None,
    luts_dir: Path | None = None,
) -> tuple[str, int, int]:
    """Return a cache-invalidation signature ``(rel_id, mtime_ns, size_bytes)``."""
    if is_identity_lut(lut_params):
        return ("", -1, -1)
    assert isinstance(lut_params, dict)
    rel_id = sanitize_lut_id(lut_params.get("path", ""))
    if not rel_id:
        return ("", -1, -1)
    try:
        path = resolve_lut_path(rel_id, luts_dir=luts_dir)
        if not path.is_file():
            return (rel_id, -1, -1)
        st = path.stat()
        return (rel_id, st.st_mtime_ns, st.st_size)
    except (ValueError, OSError):
        return (rel_id, -1, -1)


def discover_luts(luts_dir: Path | None = None) -> dict[str, Any]:
    """Recursively scan ``luts_dir`` for ``.cube`` files using fast metadata walk.

    Supports arbitrary subfolder nesting and immediately sees newly added files
    without requiring a ComfyUI restart.
    """
    root = (luts_dir or DEFAULT_LUTS_DIR).resolve()
    if not root.is_dir():
        return {
            "luts_dir_exists": False,
            "count": 0,
            "categories": [],
            "items": [],
        }

    items: list[dict[str, Any]] = []
    categories_set: set[str] = set()

    def _walk(current: Path, rel_parts: tuple[str, ...]) -> None:
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError as exc:
            logging.debug("[Duffy Grading] Could not scan LUT directory %s: %s", current, exc)
            return

        entries.sort(key=lambda e: e.name.lower())
        for entry in entries:
            name = entry.name
            if not name or name.startswith("."):
                continue
            try:
                resolved_entry = Path(entry.path).resolve(strict=False)
                if not resolved_entry.is_relative_to(root):
                    continue
                if entry.is_dir(follow_symlinks=True):
                    _walk(Path(entry.path), rel_parts + (name,))
                elif entry.is_file(follow_symlinks=True) and name.lower().endswith(".cube"):
                    st = entry.stat(follow_symlinks=True)
                    rel_id = "/".join(rel_parts + (name,))
                    category = "/".join(rel_parts)
                    top_category = rel_parts[0] if rel_parts else ""
                    if category:
                        categories_set.add(category)
                    items.append(
                        {
                            "id": rel_id,
                            "name": name[:-5],
                            "category": category,
                            "top_category": top_category,
                            "size_bytes": int(st.st_size),
                            "mtime_ns": int(st.st_mtime_ns),
                        }
                    )
            except OSError:
                continue

    _walk(root, ())
    items.sort(key=lambda item: (item["category"].lower(), item["name"].lower()))
    categories = sorted(categories_set, key=lambda c: c.lower())

    return {
        "luts_dir_exists": True,
        "count": len(items),
        "categories": categories,
        "items": items,
    }


# ---------------------------------------------------------------------------
# Adobe .cube Parser, Binary Serializer & LRU Cache
# ---------------------------------------------------------------------------

def parse_cube_text(
    text: str,
    relative_id: str = "",
    mtime_ns: int = 0,
    size_bytes: int = 0,
) -> CubeLUT:
    """Parse an Adobe ``.cube`` 3D or 1D LUT text payload into a ``CubeLUT``."""
    title = Path(relative_id).stem if relative_id else "Untitled LUT"
    lut_3d_size: int | None = None
    lut_1d_size: int | None = None
    domain_min = (0.0, 0.0, 0.0)
    domain_max = (1.0, 1.0, 1.0)
    data_chunks: list[str] = []

    for raw_line in text.splitlines():
        # Strip inline or full-line comments
        hash_pos = raw_line.find("#")
        if hash_pos != -1:
            line = raw_line[:hash_pos].strip()
        else:
            line = raw_line.strip()
        if not line:
            continue

        first_char = line[0]
        if first_char.isdigit() or first_char in "+-.":
            data_chunks.append(line)
            continue

        parts = line.split()
        keyword = parts[0].upper()

        if keyword == "TITLE":
            rest = line[len(parts[0]) :].strip()
            if len(rest) >= 2 and rest[0] == '"' and rest[-1] == '"':
                rest = rest[1:-1]
            if rest:
                title = rest
        elif keyword == "LUT_3D_SIZE" and len(parts) >= 2:
            val = int(parts[1])
            if not (2 <= val <= MAX_3D_LUT_SIZE):
                raise ValueError(f"Unsupported LUT_3D_SIZE: {val}")
            lut_3d_size = val
        elif keyword == "LUT_1D_SIZE" and len(parts) >= 2:
            val = int(parts[1])
            if not (2 <= val <= MAX_1D_LUT_SIZE):
                raise ValueError(f"Unsupported LUT_1D_SIZE: {val}")
            lut_1d_size = val
        elif keyword == "DOMAIN_MIN" and len(parts) >= 4:
            domain_min = (float(parts[1]), float(parts[2]), float(parts[3]))
        elif keyword == "DOMAIN_MAX" and len(parts) >= 4:
            domain_max = (float(parts[1]), float(parts[2]), float(parts[3]))
        elif keyword in ("LUT_3D_INPUT_RANGE", "LUT_1D_INPUT_RANGE") and len(parts) >= 3:
            lo, hi = float(parts[1]), float(parts[2])
            domain_min = (lo, lo, lo)
            domain_max = (hi, hi, hi)

    if lut_3d_size is None and lut_1d_size is None:
        raise ValueError("Missing LUT_3D_SIZE or LUT_1D_SIZE header in .cube file.")

    flat = np.fromstring("\n".join(data_chunks), dtype=np.float32, sep=" ")
    if flat.size % 3 != 0:
        raise ValueError(f"Invalid .cube data: float count {flat.size} is not divisible by 3.")
    flat = np.nan_to_num(flat, nan=0.0, posinf=1.0, neginf=0.0)
    num_rows = flat.size // 3

    if lut_3d_size is not None:
        expected = lut_3d_size ** 3
        if num_rows == expected:
            table = flat.reshape((lut_3d_size, lut_3d_size, lut_3d_size, 3))
            return CubeLUT(
                relative_id=relative_id,
                title=title,
                lut_type="3d",
                size=lut_3d_size,
                domain_min=domain_min,
                domain_max=domain_max,
                table=table,
                mtime_ns=mtime_ns,
                size_bytes=size_bytes,
            )
        # Some .cube files include a 1D shaper preceding the 3D table; take the 3D tail if exact.
        if lut_1d_size is not None and num_rows == lut_1d_size + expected:
            table = flat[lut_1d_size * 3 :].reshape((lut_3d_size, lut_3d_size, lut_3d_size, 3))
            return CubeLUT(
                relative_id=relative_id,
                title=title,
                lut_type="3d",
                size=lut_3d_size,
                domain_min=domain_min,
                domain_max=domain_max,
                table=table,
                mtime_ns=mtime_ns,
                size_bytes=size_bytes,
            )
        raise ValueError(
            f"3D .cube row count mismatch: expected {expected} rows for size {lut_3d_size}, got {num_rows}."
        )

    assert lut_1d_size is not None
    if num_rows != lut_1d_size:
        raise ValueError(
            f"1D .cube row count mismatch: expected {lut_1d_size} rows, got {num_rows}."
        )
    table = flat.reshape((lut_1d_size, 3))
    return CubeLUT(
        relative_id=relative_id,
        title=title,
        lut_type="1d",
        size=lut_1d_size,
        domain_min=domain_min,
        domain_max=domain_max,
        table=table,
        mtime_ns=mtime_ns,
        size_bytes=size_bytes,
    )


def load_cube_lut(relative_id: str, luts_dir: Path | None = None) -> CubeLUT:
    """Load and cache a parsed ``.cube`` file from ``luts_dir``."""
    normalized = sanitize_lut_id(relative_id)
    path = resolve_lut_path(normalized, luts_dir=luts_dir)
    if not path.is_file():
        raise FileNotFoundError(f"LUT file not found: {normalized}")

    st = path.stat()
    root_key = str((luts_dir or DEFAULT_LUTS_DIR).resolve())
    cache_key = (root_key, normalized, st.st_mtime_ns, st.st_size)

    with _LUT_CACHE_LOCK:
        cached = _LUT_CACHE.get(cache_key)
        if cached is not None:
            _LUT_CACHE.move_to_end(cache_key)
            return cached

    raw_bytes = path.read_bytes()
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw_bytes.decode("latin-1")

    lut = parse_cube_text(
        text,
        relative_id=normalized,
        mtime_ns=st.st_mtime_ns,
        size_bytes=st.st_size,
    )

    with _LUT_CACHE_LOCK:
        _LUT_CACHE[cache_key] = lut
        _LUT_CACHE.move_to_end(cache_key)
        while len(_LUT_CACHE) > MAX_CACHED_LUTS:
            _LUT_CACHE.popitem(last=False)

    return lut


def clear_lut_cache() -> None:
    """Clear the parsed LUT LRU cache (primarily for tests)."""
    with _LUT_CACHE_LOCK:
        _LUT_CACHE.clear()


def serialize_lut_binary(lut: CubeLUT) -> bytes:
    """Pack a parsed ``CubeLUT`` into the compact 48-byte header + Float32 RGB format."""
    lut_type_code = 3 if lut.lut_type == "3d" else 1
    header = DLUT_HEADER_STRUCT.pack(
        DLUT_MAGIC,
        DLUT_VERSION,
        lut_type_code,
        int(lut.size),
        float(lut.domain_min[0]),
        float(lut.domain_min[1]),
        float(lut.domain_min[2]),
        float(lut.domain_max[0]),
        float(lut.domain_max[1]),
        float(lut.domain_max[2]),
    )
    payload = np.ascontiguousarray(lut.table, dtype="<f4").tobytes()
    return header + payload


# ---------------------------------------------------------------------------
# PyTorch 3D / 1D LUT Application & Filter Stage
# ---------------------------------------------------------------------------

def apply_cube_lut_tensor(
    x_bchw: torch.Tensor,
    lut: CubeLUT,
    strength: float = 1.0,
) -> torch.Tensor:
    """Apply an already-parsed ``CubeLUT`` to a ``[B, 3, H, W]`` float tensor."""
    s = _clamp_float(strength, 0.0, 1.0, 1.0)
    if s <= 1e-6:
        return x_bchw

    batch_size = int(x_bchw.shape[0])
    device = x_bchw.device
    dtype = x_bchw.dtype

    dmin = torch.tensor(lut.domain_min, device=device, dtype=dtype).view(1, 3, 1, 1)
    dmax = torch.tensor(lut.domain_max, device=device, dtype=dtype).view(1, 3, 1, 1)
    denom = torch.clamp(dmax - dmin, min=1e-6)
    norm = ((x_bchw - dmin) / denom).clamp(0.0, 1.0)

    if lut.lut_type == "3d":
        # lut.table is [D=B_idx, H=G_idx, W=R_idx, 3]
        # Permute to [1, 3, D, H, W] so F.grid_sample (x, y, z) indexes (W=R, H=G, D=B).
        lut_5d = (
            torch.from_numpy(lut.table)
            .permute(3, 0, 1, 2)
            .unsqueeze(0)
            .to(device=device, dtype=dtype)
        )
        if batch_size > 1:
            lut_5d = lut_5d.expand(batch_size, -1, -1, -1, -1)

        # grid: [B, 1, H, W, 3] in [-1, 1] with (x=R, y=G, z=B)
        grid = (norm.permute(0, 2, 3, 1) * 2.0 - 1.0).unsqueeze(1)
        mapped = F.grid_sample(
            lut_5d,
            grid,
            mode="bilinear",
            padding_mode="border",
            align_corners=True,
        ).squeeze(2)
    else:
        # 1D LUT: [N, 3]
        lut_1d = torch.from_numpy(lut.table).to(device=device, dtype=dtype)
        n_minus_1 = float(lut.size - 1)
        pos = norm * n_minus_1
        idx0 = pos.floor().long().clamp(0, lut.size - 1)
        idx1 = (idx0 + 1).clamp(0, lut.size - 1)
        frac = pos - idx0.to(dtype=dtype)

        r_out = torch.lerp(lut_1d[idx0[:, 0], 0], lut_1d[idx1[:, 0], 0], frac[:, 0])
        g_out = torch.lerp(lut_1d[idx0[:, 1], 1], lut_1d[idx1[:, 1], 1], frac[:, 1])
        b_out = torch.lerp(lut_1d[idx0[:, 2], 2], lut_1d[idx1[:, 2], 2], frac[:, 2])
        mapped = torch.stack([r_out, g_out, b_out], dim=1)

    if s < 1.0:
        out = torch.lerp(x_bchw, mapped, s)
    else:
        out = mapped

    return torch.nan_to_num(out, nan=0.0, posinf=1.0, neginf=0.0).clamp(0.0, 1.0)


def apply_cube_lut_bchw(
    x_bchw: torch.Tensor,
    lut_params: dict[str, Any] | None,
    luts_dir: Path | None = None,
    warnings_out: list[str] | None = None,
) -> torch.Tensor:
    """Apply configured ``.cube`` LUT with strict zero-cost bypass and graceful fallback."""
    if is_identity_lut(lut_params):
        return x_bchw

    assert isinstance(lut_params, dict)
    rel_id = sanitize_lut_id(lut_params.get("path", ""))
    strength = _clamp_float(lut_params.get("strength", 1.0), 0.0, 1.0, 1.0)

    try:
        lut = load_cube_lut(rel_id, luts_dir=luts_dir)
    except (FileNotFoundError, ValueError, OSError) as exc:
        msg = f"LUT '{rel_id}' could not be loaded ({exc}); bypassed."
        logging.warning("[Duffy Grading] %s", msg)
        if warnings_out is not None and msg not in warnings_out:
            warnings_out.append(msg)
        return x_bchw

    return apply_cube_lut_tensor(x_bchw, lut, strength=strength)


def _rec709_luma_bchw(x_bchw: torch.Tensor) -> torch.Tensor:
    return 0.2126 * x_bchw[:, 0:1] + 0.7152 * x_bchw[:, 1:2] + 0.0722 * x_bchw[:, 2:3]


def _smoothstep(edge0: float, edge1: float, x: torch.Tensor) -> torch.Tensor:
    span = max(edge1 - edge0, 1e-6)
    t = ((x - edge0) / span).clamp(0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _separable_gaussian_blur(x_bchw: torch.Tensor, sigma_px: float) -> torch.Tensor:
    sigma = float(sigma_px)
    if sigma <= 1e-4:
        return x_bchw

    _, channels, h, w = x_bchw.shape
    device = x_bchw.device
    dtype = x_bchw.dtype

    # Downsample for large radii so 4K optical filters stay fast and smooth
    if sigma > 3.0 and h > 4 and w > 4:
        scale = min(8.0, sigma / 2.5)
        small_h = max(2, int(round(h / scale)))
        small_w = max(2, int(round(w / scale)))
        actual_scale = ((h / small_h) + (w / small_w)) * 0.5
        small = F.interpolate(x_bchw, size=(small_h, small_w), mode="area")
        blurred_small = _separable_gaussian_blur(small, sigma / max(actual_scale, 1.0))
        return F.interpolate(blurred_small, size=(h, w), mode="bilinear", align_corners=False)

    radius = max(1, int(math.ceil(sigma * 3.0)))
    coords = torch.arange(-radius, radius + 1, device=device, dtype=dtype)
    kernel_1d = torch.exp(-(coords * coords) / (2.0 * sigma * sigma))
    kernel_1d = kernel_1d / torch.sum(kernel_1d)

    kernel_x = kernel_1d.view(1, 1, 1, -1).repeat(channels, 1, 1, 1)
    kernel_y = kernel_1d.view(1, 1, -1, 1).repeat(channels, 1, 1, 1)

    pad_x = kernel_x.shape[-1] // 2
    pad_y = kernel_y.shape[-2] // 2

    out = F.conv2d(F.pad(x_bchw, (pad_x, pad_x, 0, 0), mode="replicate"), kernel_x, groups=channels)
    out = F.conv2d(F.pad(out, (0, 0, pad_y, pad_y), mode="replicate"), kernel_y, groups=channels)
    return out


def _apply_split_toning(x_bchw: torch.Tensor, st: dict[str, Any]) -> torch.Tensor:
    strength = _clamp_float(st.get("strength", 0.0), 0.0, 1.0, 0.0)
    if strength <= 1e-6:
        return x_bchw

    balance = _clamp_float(st.get("balance", 0.0), -1.0, 1.0, 0.0)
    sh_rgb = torch.tensor(_hex_to_rgb(st.get("shadow_color", "#1e3a5f")), device=x_bchw.device, dtype=x_bchw.dtype).view(1, 3, 1, 1)
    hi_rgb = torch.tensor(_hex_to_rgb(st.get("highlight_color", "#f59e0b")), device=x_bchw.device, dtype=x_bchw.dtype).view(1, 3, 1, 1)

    lum = _rec709_luma_bchw(x_bchw)
    pivot = max(0.1, min(0.9, 0.5 - balance * 0.35))
    hi_w = _smoothstep(pivot - 0.3, pivot + 0.3, lum)
    tint = (1.0 - hi_w) * sh_rgb + hi_w * hi_rgb

    # Soft Light blend naturally preserves pure blacks (0) and pure whites (1)
    soft = (1.0 - 2.0 * tint) * (x_bchw * x_bchw) + 2.0 * tint * x_bchw
    return torch.lerp(x_bchw, soft, strength).clamp(0.0, 1.0)


def _apply_film_finish(x_bchw: torch.Tensor, ff: dict[str, Any]) -> torch.Tensor:
    vintage_fade = _clamp_float(ff.get("vintage_fade", 0.0), 0.0, 1.0, 0.0)
    bleach_bypass = _clamp_float(ff.get("bleach_bypass", 0.0), 0.0, 1.0, 0.0)
    out = x_bchw

    if vintage_fade > 1e-6:
        lift = vintage_fade * 0.14
        ceil = 1.0 - vintage_fade * 0.05
        faded = lift + out * (ceil - lift)
        out = (faded + (1.0 - faded) * (1.0 - faded) * (vintage_fade * 0.04)).clamp(0.0, 1.0)

    if bleach_bypass > 1e-6:
        l3 = _rec709_luma_bchw(out).expand_as(out)
        overlay = torch.where(
            out < 0.5,
            2.0 * out * l3,
            1.0 - 2.0 * (1.0 - out) * (1.0 - l3),
        )
        bleached = torch.lerp(overlay, l3, 0.35)
        out = torch.lerp(out, bleached, bleach_bypass).clamp(0.0, 1.0)

    return out


def _apply_detail_filters(x_bchw: torch.Tensor, det: dict[str, Any], short_edge: float) -> torch.Tensor:
    clarity = _clamp_float(det.get("clarity", 0.0), -1.0, 1.0, 0.0)
    usm_amount = _clamp_float(det.get("usm_amount", 0.0), 0.0, 2.0, 0.0)
    out = x_bchw

    if abs(clarity) > 1e-6:
        sigma_c = max(0.75, 0.022 * short_edge)
        blurred = _separable_gaussian_blur(out, sigma_c)
        detail = out - blurred
        lum = _rec709_luma_bchw(out)
        mid_mask = (4.0 * lum * (1.0 - lum)).clamp(0.0, 1.0)
        out = (out + detail * (clarity * 0.85) * (0.25 + 0.75 * mid_mask)).clamp(0.0, 1.0)

    if usm_amount > 1e-6:
        radius_pct = _clamp_float(det.get("usm_radius_pct", 0.25), 0.05, 1.0, 0.25)
        threshold = _clamp_float(det.get("usm_threshold", 0.02), 0.0, 0.2, 0.02)
        sigma_u = max(0.4, (radius_pct * 0.01) * short_edge)
        blurred = _separable_gaussian_blur(out, sigma_u)
        diff = out - blurred
        if threshold > 1e-5:
            lum_diff = torch.abs(_rec709_luma_bchw(diff))
            edge_w = _smoothstep(threshold, threshold + 0.02, lum_diff)
            out = (out + diff * usm_amount * edge_w).clamp(0.0, 1.0)
        else:
            out = (out + diff * usm_amount).clamp(0.0, 1.0)

    return out


def _apply_halation(x_bchw: torch.Tensor, hal: dict[str, Any], short_edge: float) -> torch.Tensor:
    intensity = _clamp_float(hal.get("intensity", 0.0), 0.0, 1.5, 0.0)
    if intensity <= 1e-6:
        return x_bchw

    threshold = _clamp_float(hal.get("threshold", 0.78), 0.5, 1.0, 0.78)
    radius_pct = _clamp_float(hal.get("radius_pct", 1.2), 0.2, 4.0, 1.2)
    warmth = _clamp_float(hal.get("warmth", 0.85), 0.0, 1.0, 0.85)

    lum = _rec709_luma_bchw(x_bchw)
    denom = max(1e-5, 1.0 - threshold)
    hl_mask = ((lum - threshold) / denom).clamp(0.0, 1.0)
    hl_src = x_bchw * (hl_mask * hl_mask)

    sigma_h = max(0.75, (radius_pct * 0.01) * short_edge)
    hl_blur = _separable_gaussian_blur(hl_src, sigma_h)

    # Interpolate amber-red -> deep cinema emulsion crimson
    tint_amber = torch.tensor([1.0, 0.36, 0.10], device=x_bchw.device, dtype=x_bchw.dtype).view(1, 3, 1, 1)
    tint_crimson = torch.tensor([1.0, 0.14, 0.03], device=x_bchw.device, dtype=x_bchw.dtype).view(1, 3, 1, 1)
    tint = torch.lerp(tint_amber, tint_crimson, warmth)

    glow = (hl_blur * tint * (intensity * 1.4)).clamp(0.0, 1.0)
    # Screen blend avoids harsh clipping in highlights
    return (1.0 - (1.0 - x_bchw) * (1.0 - glow)).clamp(0.0, 1.0)


def _apply_diffusion(x_bchw: torch.Tensor, diff: dict[str, Any], short_edge: float) -> torch.Tensor:
    intensity = _clamp_float(diff.get("intensity", 0.0), 0.0, 1.0, 0.0)
    if intensity <= 1e-6:
        return x_bchw

    radius_pct = _clamp_float(diff.get("radius_pct", 1.5), 0.3, 5.0, 1.5)
    mode = diff.get("mode", "pro_mist")
    sigma_d = max(0.75, (radius_pct * 0.01) * short_edge)
    blurred = _separable_gaussian_blur(x_bchw, sigma_d)

    if mode == "orton":
        bright_blur = (1.0 - (1.0 - blurred) * (1.0 - blurred)).clamp(0.0, 1.0)
        orton = (x_bchw * bright_blur * 1.15 + blurred * 0.12).clamp(0.0, 1.0)
        return torch.lerp(x_bchw, orton, intensity).clamp(0.0, 1.0)

    # Default: Black Pro-Mist highlight & contrast veil
    screened = 1.0 - (1.0 - x_bchw) * (1.0 - blurred * 0.85)
    diffused = torch.lerp(blurred, screened, 0.65)
    return torch.lerp(x_bchw, diffused, intensity * 0.75).clamp(0.0, 1.0)


def _bilateral_1d_pass(
    x_bchw: torch.Tensor,
    axis: int,
    step_px: int,
    edge_threshold: float,
) -> torch.Tensor:
    """9-tap separable edge-preserving bilateral pass along ``axis`` (2=H, 3=W)."""
    _, _, h, w = x_bchw.shape
    inv_two_sigma_r2 = 1.0 / (2.0 * max(edge_threshold, 1e-4) ** 2)
    step = max(1, int(step_px))
    max_shift = 4 * step

    if axis == 3:
        padded = F.pad(x_bchw, (max_shift, max_shift, 0, 0), mode="replicate")
    else:
        padded = F.pad(x_bchw, (0, 0, max_shift, max_shift), mode="replicate")

    accum = x_bchw.clone()
    weight_sum = torch.ones((x_bchw.shape[0], 1, h, w), device=x_bchw.device, dtype=x_bchw.dtype)

    for k in (-4, -3, -2, -1, 1, 2, 3, 4):
        w_spatial = math.exp(-0.5 * ((k / 2.0) ** 2))
        shift = max_shift + k * step
        if axis == 3:
            neighbor = padded[:, :, :, shift : shift + w]
        else:
            neighbor = padded[:, :, shift : shift + h, :]
        diff = neighbor - x_bchw
        dist_sq = (diff * diff).mean(dim=1, keepdim=True)
        weight = w_spatial * torch.exp(-dist_sq * inv_two_sigma_r2)
        accum = accum + neighbor * weight
        weight_sum = weight_sum + weight

    return (accum / torch.clamp(weight_sum, min=1e-6)).clamp(0.0, 1.0)


def _apply_bilateral_denoise(
    x_bchw: torch.Tensor,
    den: dict[str, Any],
    short_edge: float,
) -> torch.Tensor:
    strength = _clamp_float(den.get("strength", 0.0), 0.0, 1.0, 0.0)
    if strength <= 1e-6:
        return x_bchw

    radius_pct = _clamp_float(den.get("radius_pct", 0.45), 0.1, 1.5, 0.45)
    edge_threshold = _clamp_float(den.get("edge_threshold", 0.12), 0.02, 0.5, 0.12)

    sigma_px = max(1.0, (radius_pct * 0.01) * short_edge)
    step_px = max(1, int(round(sigma_px * 0.5)))

    denoised = _bilateral_1d_pass(x_bchw, axis=3, step_px=step_px, edge_threshold=edge_threshold)
    denoised = _bilateral_1d_pass(denoised, axis=2, step_px=step_px, edge_threshold=edge_threshold)

    if strength < 1.0:
        return torch.lerp(x_bchw, denoised, strength).clamp(0.0, 1.0)
    return denoised


def apply_filter_stage_bchw(
    x_bchw: torch.Tensor,
    filters_params: dict[str, Any] | None,
    frame_index: int = 0,
) -> torch.Tensor:
    """Isolated post-grading filter stage behind a strict early-return bypass."""
    del frame_index
    if is_identity_filters(filters_params):
        return x_bchw

    assert isinstance(filters_params, dict)
    master = _clamp_float(filters_params.get("master_strength", 1.0), 0.0, 1.0, 1.0)
    if master <= 1e-6:
        return x_bchw

    _, _, h, w = x_bchw.shape
    short_edge = float(max(1, min(h, w)))
    pre_filters = x_bchw
    out = x_bchw

    # 1. Surface / Bilateral Denoise runs first so downstream detail/optical stages stay clean
    den = filters_params.get("denoise")
    if isinstance(den, dict):
        out = _apply_bilateral_denoise(out, den, short_edge)

    st = filters_params.get("split_toning")
    if isinstance(st, dict):
        out = _apply_split_toning(out, st)

    ff = filters_params.get("film_finish")
    if isinstance(ff, dict):
        out = _apply_film_finish(out, ff)

    det = filters_params.get("detail")
    if isinstance(det, dict):
        out = _apply_detail_filters(out, det, short_edge)

    hal = filters_params.get("halation")
    if isinstance(hal, dict):
        out = _apply_halation(out, hal, short_edge)

    diff = filters_params.get("diffusion")
    if isinstance(diff, dict):
        out = _apply_diffusion(out, diff, short_edge)

    if master < 1.0:
        out = torch.lerp(pre_filters, out, master)

    return torch.nan_to_num(out, nan=0.0, posinf=1.0, neginf=0.0).clamp(0.0, 1.0)
