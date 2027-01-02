"""Duffy_Qwen4VisionPrompt — ComfyUI V3 node for Qwen4-35B-A3B Vision & Prompt (GGUF)."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Optional

import torch
from comfy_api.latest import io

from ..utils.qwen4 import (
    AUTO_OPTION,
    DISABLED_OPTION,
    EMPTY_MODEL_PLACEHOLDER,
    HARDWARE_PRESET_NAMES,
    MEMORY_MODES,
    NONE_OPTION,
    SAMPLING_PRESET_NAMES,
    VALID_REASONING_EFFORTS,
    Qwen4RuntimeManager,
    build_multimodal_messages,
    collect_images,
    discover_qwen4_artifacts,
    file_signature,
    is_safe_relpath,
    resolve_load_config,
    resolve_mmproj_path,
    resolve_ple_shards,
    resolve_safe_llm_path,
    resolve_sampling_params,
    tensor_to_png_data_uri,
)

logger = logging.getLogger(__name__)


def _tensor_fingerprint(tensor: Optional[torch.Tensor]) -> Any:
    """Return a fast deterministic digest for an optional IMAGE tensor without full-frame copies."""
    if tensor is None:
        return None
    if not isinstance(tensor, torch.Tensor):
        return str(type(tensor))
    shape = tuple(int(d) for d in tensor.shape)
    dtype = str(tensor.dtype)
    if tensor.numel() == 0:
        return (shape, dtype, "empty")
    flat = tensor.detach().reshape(-1)
    step = max(1, flat.numel() // 64)
    sample = flat[::step][:64].to(device="cpu", dtype=torch.float32).numpy().tobytes()
    digest = hashlib.sha256(sample).hexdigest()[:16]
    return (shape, dtype, digest)


class DuffyQwen4VisionPrompt(io.ComfyNode):
    """All-in-one ComfyUI V3 node for Qwen4-35B-A3B multimodal visual reverse engineering & prompting."""

    @classmethod
    def define_schema(cls) -> io.Schema:
        models, mmprojs, ple_shards = discover_qwen4_artifacts()
        return io.Schema(
            node_id="Duffy_Qwen4VisionPrompt",
            display_name="Qwen4 35B-A3B Vision & Prompt (GGUF)",
            category="Duffy/LLM",
            description=(
                "Runs Qwen4-35B-A3B GGUF checkpoints (with automatic model_shards/ PLE n-gram "
                "and BF16 mmproj resolution) for 0-4 image visual reverse engineering and "
                "prompt synthesis with automatic RTX 4060 Ti 16 GB / 8 GB VRAM budgeting."
            ),
            inputs=[
                # --- Visible Inputs (Default Canvas View) ---
                io.Combo.Input(
                    "model_name",
                    options=models,
                    default=models[0],
                    display_name="Model Name",
                    tooltip="Primary Qwen4 GGUF checkpoint inside models/LLM (split -00001-of- primary shards supported).",
                ),
                io.Combo.Input(
                    "hardware_preset",
                    options=list(HARDWARE_PRESET_NAMES),
                    default="auto",
                    display_name="Hardware Preset",
                    tooltip=(
                        "Auto-detects 16 GB vs 8 GB VRAM and selects optimal MoE offload, KV cache, "
                        "and vision placement, or choose a specific preset / manual override."
                    ),
                ),
                io.Combo.Input(
                    "memory_mode",
                    options=list(MEMORY_MODES),
                    default="unload_after_run",
                    display_name="Memory Mode",
                    tooltip=(
                        "unload_after_run: frees 100% Qwen4 VRAM+RAM immediately after run; "
                        "unload_after_workflow: keeps Qwen4 hot across nodes and unloads on workflow end; "
                        "unload_all_after_workflow: unloads Qwen4 after run AND evicts all ComfyUI models on workflow end; "
                        "keep_in_vram_auto_evict: stays cached until ComfyUI unloads models; "
                        "keep_in_vram: stays resident until explicitly unloaded."
                    ),
                ),
                io.Combo.Input(
                    "reasoning_effort",
                    options=list(VALID_REASONING_EFFORTS),
                    default="high",
                    display_name="Reasoning Effort",
                    tooltip="Qwen4 Jinja thinking depth (strictly off, low, high, or xhigh). Switches with zero model reload.",
                ),
                io.Int.Input(
                    "n_ctx",
                    default=0,
                    min=0,
                    max=262144,
                    step=1024,
                    display_name="Context Size (n_ctx)",
                    tooltip="Context window override in tokens (0 = inherit hardware preset: 65536 on 16 GB, 32768 on 8 GB).",
                ),
                io.Int.Input(
                    "max_tokens",
                    default=4096,
                    min=64,
                    max=65536,
                    step=64,
                    display_name="Max Tokens",
                    tooltip="Maximum total generated tokens covering both reasoning trace and final prompt response.",
                ),
                io.String.Input(
                    "system_prompt",
                    default="",
                    multiline=True,
                    display_name="System Prompt",
                    tooltip="System instructions for visual reverse engineering or prompt synthesis (inline or via string socket).",
                ),
                io.String.Input(
                    "user_prompt",
                    default="",
                    multiline=True,
                    display_name="User Prompt",
                    tooltip=(
                        "Task instruction for the model. If left blank while images are connected, "
                        "defaults to analyzing the provided image(s) per your system instructions."
                    ),
                ),
                io.Int.Input(
                    "seed",
                    default=0,
                    min=0,
                    max=0xFFFFFFFFFFFFFFFF,
                    step=1,
                    control_after_generate=io.ControlAfterGenerate.randomize,
                    display_name="Seed",
                    tooltip="Deterministic sampling seed.",
                ),
                io.Image.Input(
                    "image_1",
                    optional=True,
                    display_name="Image 1",
                    tooltip="Optional Image Slot 1 (primary target image for visual reverse engineering).",
                ),
                io.Image.Input(
                    "image_2",
                    optional=True,
                    display_name="Image 2",
                    tooltip="Optional Image Slot 2 (e.g., lighting or style reference).",
                ),
                io.Image.Input(
                    "image_3",
                    optional=True,
                    display_name="Image 3",
                    tooltip="Optional Image Slot 3 (e.g., subject or costume reference).",
                ),
                io.Image.Input(
                    "image_4",
                    optional=True,
                    display_name="Image 4",
                    tooltip="Optional Image Slot 4 (e.g., environment or detail reference).",
                ),
                # --- Advanced Inputs: Artifacts ---
                io.Combo.Input(
                    "mmproj_name",
                    options=mmprojs,
                    default=AUTO_OPTION,
                    advanced=True,
                    display_name="MMProj Projector",
                    tooltip="Override automatic BF16 mmproj pairing, or select 'disabled' for pure text-only mode.",
                ),
                io.Combo.Input(
                    "ple_shard_name",
                    options=ple_shards,
                    default=AUTO_OPTION,
                    advanced=True,
                    display_name="PLE N-Gram Shard",
                    tooltip="Override automatic model_shards/ n-gram PLE resolution, or 'none' for standalone checkpoints.",
                ),
                # --- Advanced Inputs: Vision ---
                io.Combo.Input(
                    "mmproj_device",
                    options=["auto", "gpu", "cpu"],
                    default="auto",
                    advanced=True,
                    display_name="MMProj Device",
                    tooltip="Vision projector compute placement (auto = GPU on 16 GB presets, CPU on 8 GB balanced).",
                ),
                io.Int.Input(
                    "image_max_tokens",
                    default=1536,
                    min=256,
                    max=4096,
                    step=64,
                    advanced=True,
                    display_name="Image Max Tokens",
                    tooltip="Maximum Qwen4 ViT visual tokens per image (32x32 px per token; 1536-2048 recommended for detail).",
                ),
                io.Int.Input(
                    "image_min_tokens",
                    default=256,
                    min=64,
                    max=1024,
                    step=64,
                    advanced=True,
                    display_name="Image Min Tokens",
                    tooltip="Minimum Qwen4 ViT visual tokens per image (raise to 1024 for fine OCR/signage).",
                ),
                io.Combo.Input(
                    "batch_image_policy",
                    options=["first_frame_only", "expand_up_to_4_slots"],
                    default="first_frame_only",
                    advanced=True,
                    display_name="Batch Image Policy",
                    tooltip="How to handle batched IMAGE tensors (B > 1): take first frame only or unpack up to 4 images total.",
                ),
                io.Boolean.Input(
                    "label_multiple_images",
                    default=True,
                    advanced=True,
                    display_name="Label Multiple Images",
                    tooltip="Prepends [Image 1]..[Image 4] text markers whenever 2 to 4 images are attached.",
                ),
                # --- Advanced Inputs: Thinking ---
                io.Int.Input(
                    "reasoning_budget",
                    default=2048,
                    min=-1,
                    max=32768,
                    step=1,
                    advanced=True,
                    display_name="Reasoning Budget",
                    tooltip="Hard cap on internal thinking tokens (-1 = unlimited, 0 = disable, 64-32768 = budget cap).",
                ),
                # --- Advanced Inputs: Sampling ---
                io.Combo.Input(
                    "sampling_preset",
                    options=list(SAMPLING_PRESET_NAMES),
                    default="auto_by_thinking",
                    advanced=True,
                    display_name="Sampling Preset",
                    tooltip="Official Qwen4 mode-aware sampling presets (auto_by_thinking mirrors reasoning_effort).",
                ),
                io.Float.Input(
                    "temperature",
                    default=1.0,
                    min=0.0,
                    max=2.0,
                    step=0.05,
                    advanced=True,
                    display_name="Temperature",
                    tooltip="Sampling temperature (active when sampling_preset == 'custom').",
                ),
                io.Float.Input(
                    "top_p",
                    default=0.95,
                    min=0.0,
                    max=1.0,
                    step=0.01,
                    advanced=True,
                    display_name="Top-P",
                    tooltip="Nucleus sampling probability cutoff (active when sampling_preset == 'custom').",
                ),
                io.Int.Input(
                    "top_k",
                    default=20,
                    min=0,
                    max=200,
                    step=1,
                    advanced=True,
                    display_name="Top-K",
                    tooltip="Top-K token shortlist (active when sampling_preset == 'custom').",
                ),
                io.Float.Input(
                    "min_p",
                    default=0.0,
                    min=0.0,
                    max=1.0,
                    step=0.01,
                    advanced=True,
                    display_name="Min-P",
                    tooltip="Minimum relative token probability floor (active when sampling_preset == 'custom').",
                ),
                io.Float.Input(
                    "presence_penalty",
                    default=0.0,
                    min=0.0,
                    max=2.0,
                    step=0.05,
                    advanced=True,
                    display_name="Presence Penalty",
                    tooltip="Presence penalty (0.0 for thinking, 1.5 for non-thinking; active in 'custom' preset).",
                ),
                io.Float.Input(
                    "repeat_penalty",
                    default=1.0,
                    min=1.0,
                    max=1.5,
                    step=0.01,
                    advanced=True,
                    display_name="Repeat Penalty",
                    tooltip="Repetition penalty (active when sampling_preset == 'custom').",
                ),
                # --- Advanced Inputs: Hardware ---
                io.Combo.Input(
                    "offload_strategy",
                    options=["preset", "static_n_cpu_moe", "dynamic_moe_cache", "hybrid_both"],
                    default="preset",
                    advanced=True,
                    display_name="Offload Strategy",
                    tooltip="MoE offload strategy (preset = follow hardware_preset; static_n_cpu_moe or dynamic_moe_cache).",
                ),
                io.Int.Input(
                    "n_cpu_moe",
                    default=6,
                    min=0,
                    max=40,
                    step=1,
                    advanced=True,
                    display_name="CPU MoE Layers (n_cpu_moe)",
                    tooltip="Number of leading routed MoE layers placed on CPU in static_n_cpu_moe / hybrid_both mode.",
                ),
                io.Int.Input(
                    "moe_cache_mib",
                    default=0,
                    min=0,
                    max=14336,
                    step=256,
                    advanced=True,
                    display_name="MoE GPU Cache (MiB)",
                    tooltip="Dynamic GPU hot-expert cache budget in MiB (converted internally to bytes).",
                ),
                io.Float.Input(
                    "moe_cache_cpu_share",
                    default=0.0,
                    min=0.0,
                    max=1.0,
                    step=0.05,
                    advanced=True,
                    display_name="MoE Cache CPU Share",
                    tooltip="CPU share fraction for dynamic MoE cache (0.0 recommended default).",
                ),
                io.Combo.Input(
                    "kv_cache_type",
                    options=["preset", "q8_0", "q4_0", "f16"],
                    default="preset",
                    advanced=True,
                    display_name="KV Cache Type",
                    tooltip="KV cache quantization type applied to K/V (q8_0 recommended with Flash Attention).",
                ),
                io.Boolean.Input(
                    "flash_attn",
                    default=True,
                    advanced=True,
                    display_name="Flash Attention",
                    tooltip="Enable CUDA Sparse Flash Attention (mandatory for q8_0/q4_0 V-cache quantization).",
                ),
                io.Int.Input(
                    "n_batch",
                    default=0,
                    min=0,
                    max=4096,
                    step=128,
                    advanced=True,
                    display_name="Batch Size (n_batch)",
                    tooltip="Logical prompt processing batch size (0 = inherit preset: 2048 on 16 GB, 1024 on 8 GB).",
                ),
                io.Int.Input(
                    "n_ubatch",
                    default=0,
                    min=0,
                    max=4096,
                    step=128,
                    advanced=True,
                    display_name="Micro-Batch Size (n_ubatch)",
                    tooltip="Physical prompt micro-batch size (0 = inherit preset: 512).",
                ),
                io.Int.Input(
                    "n_threads",
                    default=0,
                    min=0,
                    max=64,
                    step=1,
                    advanced=True,
                    display_name="CPU Threads",
                    tooltip="CPU threads for offloaded MoE compute (0 = auto-estimate physical CPU cores).",
                ),
                io.Combo.Input(
                    "load_mode",
                    options=["preset", "none", "auto", "mmap", "dio"],
                    default="preset",
                    advanced=True,
                    display_name="Load Mode",
                    tooltip="GGUF memory loading mode (preset = NONE for host-RAM pinning on 128 GB DDR4).",
                ),
                io.Combo.Input(
                    "lazy_mode",
                    options=["preset", "off", "auto", "on"],
                    default="preset",
                    advanced=True,
                    display_name="Lazy Mode",
                    tooltip="Lazy tensor loading mode (preset = OFF for RAM-resident PLE n-gram table; AUTO/ON speeds reloads).",
                ),
                io.Int.Input(
                    "ctx_checkpoints",
                    default=0,
                    min=0,
                    max=16,
                    step=1,
                    advanced=True,
                    display_name="Context Checkpoints",
                    tooltip="DeltaNet recurrent state prompt checkpoint count (0 avoids ~1 GiB snapshot overhead).",
                ),
                # --- Advanced Inputs: Speculative ---
                io.Boolean.Input(
                    "enable_mtp",
                    default=False,
                    advanced=True,
                    display_name="Enable MTP Speculation",
                    tooltip="Opt-in embedded blk.40 DRAFT_MTP speculative decoding (recommended only for 16 GB all-GPU text runs).",
                ),
                io.Int.Input(
                    "mtp_draft_n_max",
                    default=1,
                    min=1,
                    max=3,
                    step=1,
                    advanced=True,
                    display_name="MTP Draft Max",
                    tooltip="Speculative draft depth (1 is safe; WARNING: values >= 2 can trigger CUDA illegal memory access in llama.cpp#33673).",
                ),
                # --- Advanced Inputs: Lifecycle & Diagnostics ---
                io.Boolean.Input(
                    "unload_comfy_models_first",
                    default=True,
                    advanced=True,
                    display_name="Unload Comfy Models First",
                    tooltip="Evict loaded ComfyUI diffusion models via comfy.model_management.unload_all_models() before loading Qwen4.",
                ),
                io.Boolean.Input(
                    "verbose_native_logs",
                    default=False,
                    advanced=True,
                    display_name="Verbose Native Logs",
                    tooltip="Enable native llama.cpp / MTMD load and offload diagnostics in the console.",
                ),
            ],
            outputs=[
                io.String.Output(
                    "response",
                    display_name="Response",
                    tooltip="Clean final prompt text with all Qwen4 thinking blocks stripped (wires into CLIP/T5 text encoders).",
                ),
                io.String.Output(
                    "reasoning",
                    display_name="Reasoning",
                    tooltip="Extracted internal Qwen4 reasoning trace (empty when reasoning_effort == 'off').",
                ),
                io.String.Output(
                    "telemetry",
                    display_name="Telemetry (JSON)",
                    tooltip="Structured JSON diagnostics: preset, GPU VRAM stats, token counts, prefill/decode tok/s, and fallback notes.",
                ),
            ],
            search_aliases=["qwen4", "qwen4-35b", "vlm", "vision prompt", "gguf"],
        )

    @classmethod
    def validate_inputs(
        cls,
        model_name: Optional[str] = None,
        mmproj_name: Optional[str] = None,
        ple_shard_name: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        image_min_tokens: Optional[int] = None,
        image_max_tokens: Optional[int] = None,
        **kwargs: Any,
    ) -> bool | str:
        if model_name is not None:
            if model_name == EMPTY_MODEL_PLACEHOLDER:
                return "No .gguf checkpoints found inside models/LLM."
            if not is_safe_relpath(model_name):
                return f"Invalid model_name path '{model_name}': path traversal or absolute paths are forbidden."
            if resolve_safe_llm_path(model_name) is None:
                return f"Model file not found inside models/LLM: '{model_name}'."

        if mmproj_name is not None and mmproj_name not in (AUTO_OPTION, DISABLED_OPTION):
            if not is_safe_relpath(mmproj_name):
                return f"Invalid mmproj_name path '{mmproj_name}': path traversal or absolute paths are forbidden."
            if resolve_safe_llm_path(mmproj_name) is None:
                return f"MMProj file not found inside models/LLM: '{mmproj_name}'."

        if ple_shard_name is not None and ple_shard_name not in (AUTO_OPTION, NONE_OPTION):
            if not is_safe_relpath(ple_shard_name):
                return f"Invalid ple_shard_name path '{ple_shard_name}': path traversal or absolute paths are forbidden."
            if resolve_safe_llm_path(ple_shard_name) is None:
                return f"PLE shard file not found inside models/LLM: '{ple_shard_name}'."

        if reasoning_effort is not None:
            if not isinstance(reasoning_effort, str) or reasoning_effort.strip().lower() not in VALID_REASONING_EFFORTS:
                return (
                    f"Invalid reasoning_effort '{reasoning_effort}'. "
                    f"Must be one of: {', '.join(VALID_REASONING_EFFORTS)}."
                )

        if image_min_tokens is not None and image_max_tokens is not None:
            if int(image_max_tokens) < int(image_min_tokens):
                return (
                    f"image_max_tokens ({image_max_tokens}) cannot be less than "
                    f"image_min_tokens ({image_min_tokens})."
                )

        return True

    @classmethod
    def fingerprint_inputs(
        cls,
        model_name: str,
        hardware_preset: str,
        memory_mode: str,
        reasoning_effort: str,
        n_ctx: int,
        max_tokens: int,
        system_prompt: str,
        user_prompt: str,
        seed: int,
        image_1: Optional[torch.Tensor] = None,
        image_2: Optional[torch.Tensor] = None,
        image_3: Optional[torch.Tensor] = None,
        image_4: Optional[torch.Tensor] = None,
        mmproj_name: str = AUTO_OPTION,
        ple_shard_name: str = AUTO_OPTION,
        mmproj_device: str = "auto",
        image_max_tokens: int = 1536,
        image_min_tokens: int = 256,
        batch_image_policy: str = "first_frame_only",
        label_multiple_images: bool = True,
        reasoning_budget: int = 2048,
        sampling_preset: str = "auto_by_thinking",
        temperature: float = 1.0,
        top_p: float = 0.95,
        top_k: int = 20,
        min_p: float = 0.0,
        presence_penalty: float = 0.0,
        repeat_penalty: float = 1.0,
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
        unload_comfy_models_first: bool = True,
        verbose_native_logs: bool = False,
    ) -> str:
        """Return a deterministic SHA-256 hex digest over widgets, artifact mtimes, and image tensors."""
        resolved_model = resolve_safe_llm_path(model_name)
        resolved_mmproj = None
        resolved_ples: list[tuple[str, int, int]] = []
        if resolved_model:
            try:
                resolved_mmproj = resolve_mmproj_path(resolved_model, mmproj_name)
            except Exception:
                resolved_mmproj = None
            try:
                ple_list = resolve_ple_shards(resolved_model, ple_shard_name)
                if ple_list:
                    resolved_ples = [file_signature(p) for p in ple_list]
            except Exception:
                resolved_ples = []

        payload = {
            "model_name": model_name,
            "model_sig": file_signature(resolved_model),
            "mmproj_name": mmproj_name,
            "mmproj_sig": file_signature(resolved_mmproj),
            "ple_shard_name": ple_shard_name,
            "ple_sigs": resolved_ples,
            "hardware_preset": hardware_preset,
            "memory_mode": memory_mode,
            "reasoning_effort": reasoning_effort,
            "n_ctx": n_ctx,
            "max_tokens": max_tokens,
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "seed": seed,
            "images": [
                _tensor_fingerprint(image_1),
                _tensor_fingerprint(image_2),
                _tensor_fingerprint(image_3),
                _tensor_fingerprint(image_4),
            ],
            "mmproj_device": mmproj_device,
            "image_max_tokens": image_max_tokens,
            "image_min_tokens": image_min_tokens,
            "batch_image_policy": batch_image_policy,
            "label_multiple_images": label_multiple_images,
            "reasoning_budget": reasoning_budget,
            "sampling_preset": sampling_preset,
            "temperature": temperature,
            "top_p": top_p,
            "top_k": top_k,
            "min_p": min_p,
            "presence_penalty": presence_penalty,
            "repeat_penalty": repeat_penalty,
            "offload_strategy": offload_strategy,
            "n_cpu_moe": n_cpu_moe,
            "moe_cache_mib": moe_cache_mib,
            "moe_cache_cpu_share": moe_cache_cpu_share,
            "kv_cache_type": kv_cache_type,
            "flash_attn": flash_attn,
            "n_batch": n_batch,
            "n_ubatch": n_ubatch,
            "n_threads": n_threads,
            "load_mode": load_mode,
            "lazy_mode": lazy_mode,
            "ctx_checkpoints": ctx_checkpoints,
            "enable_mtp": enable_mtp,
            "mtp_draft_n_max": mtp_draft_n_max,
            "unload_comfy_models_first": unload_comfy_models_first,
            "verbose_native_logs": verbose_native_logs,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @classmethod
    def execute(
        cls,
        model_name: str,
        hardware_preset: str,
        memory_mode: str,
        reasoning_effort: str,
        n_ctx: int,
        max_tokens: int,
        system_prompt: str,
        user_prompt: str,
        seed: int,
        image_1: Optional[torch.Tensor] = None,
        image_2: Optional[torch.Tensor] = None,
        image_3: Optional[torch.Tensor] = None,
        image_4: Optional[torch.Tensor] = None,
        mmproj_name: str = AUTO_OPTION,
        ple_shard_name: str = AUTO_OPTION,
        mmproj_device: str = "auto",
        image_max_tokens: int = 1536,
        image_min_tokens: int = 256,
        batch_image_policy: str = "first_frame_only",
        label_multiple_images: bool = True,
        reasoning_budget: int = 2048,
        sampling_preset: str = "auto_by_thinking",
        temperature: float = 1.0,
        top_p: float = 0.95,
        top_k: int = 20,
        min_p: float = 0.0,
        presence_penalty: float = 0.0,
        repeat_penalty: float = 1.0,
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
        unload_comfy_models_first: bool = True,
        verbose_native_logs: bool = False,
    ) -> io.NodeOutput:
        # 1. Resolve artifacts safely
        model_path = resolve_safe_llm_path(model_name)
        if model_path is None:
            raise FileNotFoundError(
                f"Selected model '{model_name}' could not be resolved safely inside models/LLM."
            )

        ple_shards = resolve_ple_shards(model_path, ple_shard_name)
        mmproj_path = resolve_mmproj_path(model_path, mmproj_name)

        # 2. Collect and encode optional images in memory
        frames = collect_images(
            image_1=image_1,
            image_2=image_2,
            image_3=image_3,
            image_4=image_4,
            batch_image_policy=batch_image_policy,
        )
        if frames and mmproj_path is None:
            raise ValueError(
                "Images are connected to Duffy_Qwen4VisionPrompt, but mmproj is disabled or not found. "
                "Set mmproj_name to 'auto' (with mmproj-Qwen4-35B-A3B-BF16.gguf in the model folder) "
                "or disconnect image inputs for text-only generation."
            )
        if not frames and not (user_prompt or "").strip() and not (system_prompt or "").strip():
            raise ValueError(
                "Provide at least one connected image or a non-empty user_prompt / system_prompt."
            )

        encoded_images = [tensor_to_png_data_uri(frame) for frame in frames]
        image_dims = [(w, h) for (_uri, w, h) in encoded_images]

        messages = build_multimodal_messages(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            encoded_images=encoded_images,
            label_multiple_images=label_multiple_images,
        )

        # 3. Resolve hardware load config & mode-aware sampling
        load_config, resolved_preset, gpu_info = resolve_load_config(
            model_path=model_path,
            mmproj_path=mmproj_path,
            ple_shards=ple_shards,
            hardware_preset=hardware_preset,
            n_ctx=n_ctx,
            mmproj_device=mmproj_device,
            image_min_tokens=image_min_tokens,
            image_max_tokens=image_max_tokens,
            offload_strategy=offload_strategy,
            n_cpu_moe=n_cpu_moe,
            moe_cache_mib=moe_cache_mib,
            moe_cache_cpu_share=moe_cache_cpu_share,
            kv_cache_type=kv_cache_type,
            flash_attn=flash_attn,
            n_batch=n_batch,
            n_ubatch=n_ubatch,
            n_threads=n_threads,
            load_mode=load_mode,
            lazy_mode=lazy_mode,
            ctx_checkpoints=ctx_checkpoints,
            enable_mtp=enable_mtp,
            mtp_draft_n_max=mtp_draft_n_max,
        )

        sampling_params = resolve_sampling_params(
            sampling_preset=sampling_preset,
            reasoning_effort=reasoning_effort,
            temperature=temperature,
            top_p=top_p,
            top_k=top_k,
            min_p=min_p,
            presence_penalty=presence_penalty,
            repeat_penalty=repeat_penalty,
        )

        # 4. Run streaming interruptible generation with deterministic teardown
        parsed, telemetry = Qwen4RuntimeManager.generate(
            load_config=load_config,
            hardware_preset=hardware_preset,
            resolved_preset=resolved_preset,
            gpu_info=gpu_info,
            memory_mode=memory_mode,
            messages=messages,
            image_dims=image_dims,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            reasoning_effort=reasoning_effort,
            reasoning_budget=reasoning_budget,
            max_tokens=max_tokens,
            sampling_params=sampling_params,
            seed=seed,
            unload_comfy_models_first=unload_comfy_models_first,
            verbose_native_logs=verbose_native_logs,
        )

        telemetry_json = json.dumps(telemetry, indent=2, sort_keys=True)
        return io.NodeOutput(parsed.response, parsed.reasoning, telemetry_json)
