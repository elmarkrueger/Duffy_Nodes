"""Hardware preset auto-detection, immutable ``LoadConfig``, and sampling presets."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass, replace
from typing import Any, Optional

import comfy.model_management
import torch

from .discovery import file_signature

logger = logging.getLogger(__name__)

_GIB = 1024 ** 3
_VRAM_16GB_THRESHOLD = int(14.5 * _GIB)
_VRAM_8GB_THRESHOLD = int(7.5 * _GIB)

HARDWARE_PRESET_NAMES: tuple[str, ...] = (
    "auto",
    "rtx4060ti_16gb_balanced",
    "rtx4060ti_16gb_all_gpu_32k",
    "rtx4060ti_16gb_long_128k",
    "rtx4060ti_8gb_balanced",
    "rtx4060ti_8gb_fast_vision",
    "rtx4060ti_8gb_static_64k",
    "manual",
)

HARDWARE_PRESETS: dict[str, dict[str, Any]] = {
    "rtx4060ti_16gb_balanced": {
        "n_ctx": 65536,
        "kv_cache_type": "q8_0",
        "flash_attn": True,
        "mmproj_device": "gpu",
        "offload_strategy": "static_n_cpu_moe",
        "cpu_moe": False,
        "n_cpu_moe": 6,
        "moe_cache_mib": 0,
        "moe_cache_cpu_share": 0.0,
        "n_gpu_layers": -1,
        "n_batch": 2048,
        "n_ubatch": 512,
        "load_mode": "none",
        "lazy_mode": "off",
        "ctx_checkpoints": 0,
        "enable_mtp": False,
    },
    "rtx4060ti_16gb_all_gpu_32k": {
        "n_ctx": 32768,
        "kv_cache_type": "q8_0",
        "flash_attn": True,
        "mmproj_device": "cpu",
        "offload_strategy": "static_n_cpu_moe",
        "cpu_moe": False,
        "n_cpu_moe": 0,
        "moe_cache_mib": 0,
        "moe_cache_cpu_share": 0.0,
        "n_gpu_layers": -1,
        "n_batch": 2048,
        "n_ubatch": 512,
        "load_mode": "none",
        "lazy_mode": "off",
        "ctx_checkpoints": 0,
        "enable_mtp": False,
    },
    "rtx4060ti_16gb_long_128k": {
        "n_ctx": 131072,
        "kv_cache_type": "q8_0",
        "flash_attn": True,
        "mmproj_device": "gpu",
        "offload_strategy": "static_n_cpu_moe",
        "cpu_moe": False,
        "n_cpu_moe": 10,
        "moe_cache_mib": 0,
        "moe_cache_cpu_share": 0.0,
        "n_gpu_layers": -1,
        "n_batch": 2048,
        "n_ubatch": 512,
        "load_mode": "none",
        "lazy_mode": "off",
        "ctx_checkpoints": 0,
        "enable_mtp": False,
    },
    "rtx4060ti_8gb_balanced": {
        "n_ctx": 32768,
        "kv_cache_type": "q8_0",
        "flash_attn": True,
        "mmproj_device": "cpu",
        "offload_strategy": "dynamic_moe_cache",
        "cpu_moe": True,
        "n_cpu_moe": 0,
        "moe_cache_mib": 3328,
        "moe_cache_cpu_share": 0.0,
        "n_gpu_layers": -1,
        "n_batch": 1024,
        "n_ubatch": 512,
        "load_mode": "none",
        "lazy_mode": "off",
        "ctx_checkpoints": 0,
        "enable_mtp": False,
    },
    "rtx4060ti_8gb_fast_vision": {
        "n_ctx": 32768,
        "kv_cache_type": "q8_0",
        "flash_attn": True,
        "mmproj_device": "gpu",
        "offload_strategy": "dynamic_moe_cache",
        "cpu_moe": True,
        "n_cpu_moe": 0,
        "moe_cache_mib": 2048,
        "moe_cache_cpu_share": 0.0,
        "n_gpu_layers": -1,
        "n_batch": 1024,
        "n_ubatch": 512,
        "load_mode": "none",
        "lazy_mode": "off",
        "ctx_checkpoints": 0,
        "enable_mtp": False,
    },
    "rtx4060ti_8gb_static_64k": {
        "n_ctx": 65536,
        "kv_cache_type": "q4_0",
        "flash_attn": True,
        "mmproj_device": "cpu",
        "offload_strategy": "static_n_cpu_moe",
        "cpu_moe": False,
        "n_cpu_moe": 28,
        "moe_cache_mib": 0,
        "moe_cache_cpu_share": 0.0,
        "n_gpu_layers": -1,
        "n_batch": 1024,
        "n_ubatch": 512,
        "load_mode": "none",
        "lazy_mode": "off",
        "ctx_checkpoints": 0,
        "enable_mtp": False,
    },
    "cpu_fallback": {
        "n_ctx": 16384,
        "kv_cache_type": "q8_0",
        "flash_attn": False,
        "mmproj_device": "cpu",
        "offload_strategy": "dynamic_moe_cache",
        "cpu_moe": True,
        "n_cpu_moe": 40,
        "moe_cache_mib": 0,
        "moe_cache_cpu_share": 0.0,
        "n_gpu_layers": 0,
        "n_batch": 512,
        "n_ubatch": 256,
        "load_mode": "none",
        "lazy_mode": "off",
        "ctx_checkpoints": 0,
        "enable_mtp": False,
    },
}

SAMPLING_PRESET_NAMES: tuple[str, ...] = (
    "auto_by_thinking",
    "thinking_official",
    "non_thinking_official",
    "precise_reverse_eng",
    "anti_loop_low_quant",
    "custom",
)


@dataclass(frozen=True)
class GPUInfo:
    """Detected GPU identity and VRAM telemetry."""

    device_name: str
    total_vram_bytes: int
    free_vram_bytes: int
    cuda_available: bool

    @property
    def total_vram_mib(self) -> float:
        return round(self.total_vram_bytes / (1024 * 1024), 1)

    @property
    def free_vram_mib(self) -> float:
        return round(self.free_vram_bytes / (1024 * 1024), 1)


def detect_gpu_info() -> GPUInfo:
    """Inspect active ComfyUI device and VRAM via ``comfy.model_management`` + guarded CUDA APIs."""
    cuda_avail = False
    device_name = "CPU"
    total_bytes = 0
    free_bytes = 0

    try:
        device = comfy.model_management.get_torch_device()
    except Exception:
        device = None

    try:
        cuda_avail = bool(torch.cuda.is_available())
    except Exception:
        cuda_avail = False

    if cuda_avail:
        dev_idx = getattr(device, "index", None)
        if dev_idx is None:
            dev_idx = 0
        try:
            device_name = str(torch.cuda.get_device_name(dev_idx))
        except Exception:
            device_name = "CUDA GPU"
        try:
            props = torch.cuda.get_device_properties(dev_idx)
            total_bytes = int(getattr(props, "total_memory", 0))
        except Exception:
            total_bytes = 0
        try:
            free_b, total_b = torch.cuda.mem_get_info(dev_idx)
            free_bytes = int(free_b)
            if total_bytes <= 0:
                total_bytes = int(total_b)
        except Exception:
            free_bytes = 0

    if total_bytes <= 0 and device is not None:
        try:
            total_bytes = int(comfy.model_management.get_total_memory(device))
        except Exception:
            total_bytes = 0
    if free_bytes <= 0 and device is not None:
        try:
            free_bytes = int(comfy.model_management.get_free_memory(device))
        except Exception:
            free_bytes = 0

    return GPUInfo(
        device_name=device_name,
        total_vram_bytes=max(0, total_bytes),
        free_vram_bytes=max(0, free_bytes),
        cuda_available=cuda_avail,
    )


def select_auto_preset(gpu_info: GPUInfo) -> str:
    """Choose the default Qwen4 hardware preset based on detected total VRAM."""
    if not gpu_info.cuda_available or gpu_info.total_vram_bytes < _VRAM_8GB_THRESHOLD:
        return "cpu_fallback"
    if gpu_info.total_vram_bytes >= _VRAM_16GB_THRESHOLD:
        return "rtx4060ti_16gb_balanced"
    return "rtx4060ti_8gb_balanced"


def default_physical_threads() -> int:
    """Estimate physical CPU cores for offloaded MoE compute without SMT thrashing."""
    return max(4, (os.cpu_count() or 8) // 2)


@dataclass(frozen=True)
class LoadConfig:
    """Immutable load-time parameters governing Qwen4 runtime cache identity."""

    model_path: str
    mmproj_path: Optional[str]
    ple_shards: Optional[tuple[str, ...]]
    n_ctx: int
    n_gpu_layers: int
    offload_strategy: str
    cpu_moe: bool
    n_cpu_moe: int
    moe_cache_mib: int
    moe_cache_cpu_share: float
    kv_cache_type_k: str
    kv_cache_type_v: str
    flash_attn: bool
    mmproj_device: str
    image_min_tokens: int
    image_max_tokens: int
    n_batch: int
    n_ubatch: int
    n_threads: int
    load_mode: str
    lazy_mode: str
    ctx_checkpoints: int
    enable_mtp: bool
    mtp_draft_n_max: int

    @property
    def moe_cache_bytes(self) -> int:
        """Return dynamic GPU MoE cache budget in **bytes** (required by llama-cpp-python)."""
        return max(0, int(self.moe_cache_mib)) * 1024 * 1024

    def with_updates(self, **kwargs: Any) -> "LoadConfig":
        """Return a new immutable ``LoadConfig`` with updated fields (e.g. during OOM fallback)."""
        return replace(self, **kwargs)

    def config_hash(self) -> str:
        """Compute deterministic SHA-256 over all load-time settings and artifact file signatures."""
        payload = {
            "model_sig": file_signature(self.model_path),
            "mmproj_sig": file_signature(self.mmproj_path),
            "ple_sigs": [file_signature(p) for p in (self.ple_shards or ())],
            "n_ctx": self.n_ctx,
            "n_gpu_layers": self.n_gpu_layers,
            "offload_strategy": self.offload_strategy,
            "cpu_moe": self.cpu_moe,
            "n_cpu_moe": self.n_cpu_moe,
            "moe_cache_bytes": self.moe_cache_bytes,
            "moe_cache_cpu_share": round(float(self.moe_cache_cpu_share), 4),
            "kv_cache_type_k": self.kv_cache_type_k,
            "kv_cache_type_v": self.kv_cache_type_v,
            "flash_attn": self.flash_attn,
            "mmproj_device": self.mmproj_device,
            "image_min_tokens": self.image_min_tokens,
            "image_max_tokens": self.image_max_tokens,
            "n_batch": self.n_batch,
            "n_ubatch": self.n_ubatch,
            "n_threads": self.n_threads,
            "load_mode": self.load_mode,
            "lazy_mode": self.lazy_mode,
            "ctx_checkpoints": self.ctx_checkpoints,
            "enable_mtp": self.enable_mtp,
            "mtp_draft_n_max": self.mtp_draft_n_max,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


def resolve_load_config(
    *,
    model_path: str,
    mmproj_path: Optional[str],
    ple_shards: Optional[list[str]],
    hardware_preset: str = "auto",
    n_ctx: int = 0,
    mmproj_device: str = "auto",
    image_min_tokens: int = 256,
    image_max_tokens: int = 1536,
    offload_strategy: str = "preset",
    n_cpu_moe: int = 6,
    moe_cache_mib: int = 0,
    moe_cache_cpu_share: float = 0.0,
    kv_cache_type: str = "preset",
    flash_attn: bool = True,
    n_batch: int = 0,
    n_ubatch: int = 0,
    n_threads: int = 0,
    load_mode: str = "preset",
    lazy_mode: str = "preset",
    ctx_checkpoints: int = 0,
    enable_mtp: bool = False,
    mtp_draft_n_max: int = 1,
    gpu_info: Optional[GPUInfo] = None,
) -> tuple[LoadConfig, str, GPUInfo]:
    """Resolve user widgets + GPU detection into a concrete immutable ``LoadConfig``."""
    info = gpu_info if gpu_info is not None else detect_gpu_info()

    if hardware_preset == "auto":
        resolved_preset = select_auto_preset(info)
        base = dict(HARDWARE_PRESETS[resolved_preset])
    elif hardware_preset == "manual":
        resolved_preset = "manual"
        fallback_key = select_auto_preset(info)
        base = dict(HARDWARE_PRESETS[fallback_key])
    elif hardware_preset in HARDWARE_PRESETS:
        resolved_preset = hardware_preset
        base = dict(HARDWARE_PRESETS[hardware_preset])
    else:
        raise ValueError(f"Unknown hardware_preset '{hardware_preset}'.")

    is_manual = resolved_preset == "manual"

    # Context, batch, threads
    resolved_n_ctx = int(n_ctx) if int(n_ctx) > 0 else int(base["n_ctx"])
    resolved_n_batch = int(n_batch) if int(n_batch) > 0 else int(base["n_batch"])
    resolved_n_ubatch = int(n_ubatch) if int(n_ubatch) > 0 else int(base["n_ubatch"])
    if resolved_n_ubatch > resolved_n_batch:
        resolved_n_ubatch = resolved_n_batch
    resolved_threads = int(n_threads) if int(n_threads) > 0 else default_physical_threads()

    # Offload topology
    if offload_strategy != "preset":
        resolved_offload = offload_strategy
        use_manual_offload = True
    elif is_manual:
        resolved_offload = "static_n_cpu_moe"
        use_manual_offload = True
    else:
        resolved_offload = str(base["offload_strategy"])
        use_manual_offload = False

    if use_manual_offload:
        if resolved_offload == "dynamic_moe_cache":
            resolved_cpu_moe = True
            resolved_n_cpu_moe = 0
            resolved_moe_cache_mib = max(0, int(moe_cache_mib))
            resolved_moe_share = float(moe_cache_cpu_share)
        elif resolved_offload == "hybrid_both":
            resolved_cpu_moe = False
            resolved_n_cpu_moe = max(0, int(n_cpu_moe))
            resolved_moe_cache_mib = max(0, int(moe_cache_mib))
            resolved_moe_share = float(moe_cache_cpu_share)
        else:  # static_n_cpu_moe
            resolved_cpu_moe = False
            resolved_n_cpu_moe = max(0, int(n_cpu_moe))
            resolved_moe_cache_mib = 0
            resolved_moe_share = 0.0
    else:
        resolved_cpu_moe = bool(base["cpu_moe"])
        resolved_n_cpu_moe = int(base["n_cpu_moe"])
        resolved_moe_cache_mib = int(base["moe_cache_mib"])
        resolved_moe_share = float(base["moe_cache_cpu_share"])

    # Vision device
    if mmproj_device in ("gpu", "cpu"):
        resolved_mmproj_device = mmproj_device
    else:
        resolved_mmproj_device = str(base["mmproj_device"])
    if not info.cuda_available:
        resolved_mmproj_device = "cpu"

    # KV cache & Flash Attention safety guard
    resolved_kv_k = kv_cache_type if kv_cache_type != "preset" else str(base["kv_cache_type"])
    resolved_kv_v = resolved_kv_k
    resolved_flash_attn = bool(flash_attn) if is_manual or not bool(flash_attn) else bool(base["flash_attn"])
    if not resolved_flash_attn and resolved_kv_v != "f16":
        logger.warning(
            "[Duffy Qwen4] flash_attn=False is incompatible with quantized V-cache (%s); "
            "falling back type_v to 'f16' for safety.",
            resolved_kv_v,
        )
        resolved_kv_v = "f16"

    # Load / Lazy modes
    resolved_load_mode = load_mode if load_mode != "preset" else str(base["load_mode"])
    resolved_lazy_mode = lazy_mode if lazy_mode != "preset" else str(base["lazy_mode"])

    resolved_n_gpu_layers = 0 if not info.cuda_available else int(base["n_gpu_layers"])

    cfg = LoadConfig(
        model_path=str(model_path),
        mmproj_path=str(mmproj_path) if mmproj_path else None,
        ple_shards=tuple(ple_shards) if ple_shards else None,
        n_ctx=resolved_n_ctx,
        n_gpu_layers=resolved_n_gpu_layers,
        offload_strategy=resolved_offload,
        cpu_moe=resolved_cpu_moe,
        n_cpu_moe=resolved_n_cpu_moe,
        moe_cache_mib=resolved_moe_cache_mib,
        moe_cache_cpu_share=resolved_moe_share,
        kv_cache_type_k=resolved_kv_k,
        kv_cache_type_v=resolved_kv_v,
        flash_attn=resolved_flash_attn,
        mmproj_device=resolved_mmproj_device,
        image_min_tokens=int(image_min_tokens),
        image_max_tokens=int(image_max_tokens),
        n_batch=resolved_n_batch,
        n_ubatch=resolved_n_ubatch,
        n_threads=resolved_threads,
        load_mode=resolved_load_mode,
        lazy_mode=resolved_lazy_mode,
        ctx_checkpoints=max(0, int(ctx_checkpoints)),
        enable_mtp=bool(enable_mtp),
        mtp_draft_n_max=max(1, int(mtp_draft_n_max)),
    )
    return cfg, resolved_preset, info


def resolve_sampling_params(
    *,
    sampling_preset: str,
    reasoning_effort: str,
    temperature: float = 1.0,
    top_p: float = 0.95,
    top_k: int = 20,
    min_p: float = 0.0,
    presence_penalty: float = 0.0,
    repeat_penalty: float = 1.0,
) -> dict[str, float | int]:
    """Resolve mode-aware sampling parameters per Qwen4's official model card."""
    thinking_on = (reasoning_effort != "off")
    preset = (sampling_preset or "auto_by_thinking").strip()

    if preset == "auto_by_thinking":
        if thinking_on:
            return {
                "temperature": 1.0,
                "top_p": 0.95,
                "top_k": 20,
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
            }
        return {
            "temperature": 0.7,
            "top_p": 0.80,
            "top_k": 20,
            "min_p": 0.0,
            "presence_penalty": 1.5,
            "repeat_penalty": 1.0,
        }

    if preset == "thinking_official":
        return {
            "temperature": 1.0,
            "top_p": 0.95,
            "top_k": 20,
            "min_p": 0.0,
            "presence_penalty": 0.0,
            "repeat_penalty": 1.0,
        }

    if preset == "non_thinking_official":
        return {
            "temperature": 0.7,
            "top_p": 0.80,
            "top_k": 20,
            "min_p": 0.0,
            "presence_penalty": 1.5,
            "repeat_penalty": 1.0,
        }

    if preset == "precise_reverse_eng":
        if thinking_on:
            return {
                "temperature": 0.5,
                "top_p": 0.90,
                "top_k": 20,
                "min_p": 0.02,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
            }
        return {
            "temperature": 0.4,
            "top_p": 0.80,
            "top_k": 20,
            "min_p": 0.02,
            "presence_penalty": 1.0,
            "repeat_penalty": 1.0,
        }

    if preset == "anti_loop_low_quant":
        return {
            "temperature": 0.8,
            "top_p": 0.90,
            "top_k": 20,
            "min_p": 0.01,
            "presence_penalty": 1.5,
            "repeat_penalty": 1.05,
        }

    if preset == "custom":
        return {
            "temperature": float(temperature),
            "top_p": float(top_p),
            "top_k": int(top_k),
            "min_p": float(min_p),
            "presence_penalty": float(presence_penalty),
            "repeat_penalty": float(repeat_penalty),
        }

    raise ValueError(f"Unknown sampling_preset '{sampling_preset}'.")
