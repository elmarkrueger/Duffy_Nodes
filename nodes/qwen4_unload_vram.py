"""Duffy_Qwen4UnloadVRAM — Companion ComfyUI V3 passthrough node for deterministic VRAM teardown."""

from __future__ import annotations

import gc
import logging
from typing import Any

import comfy.model_management
import torch
from comfy_api.latest import io

from ..utils.qwen4 import Qwen4RuntimeManager

logger = logging.getLogger(__name__)


def _query_free_vram_mib() -> float:
    """Return current free GPU VRAM in MiB without hard-coded CUDA literals."""
    try:
        if torch.cuda.is_available():
            free_b, _ = torch.cuda.mem_get_info()
            return round(free_b / (1024 * 1024), 1)
    except Exception:
        pass
    try:
        dev = comfy.model_management.get_torch_device()
        return round(comfy.model_management.get_free_memory(dev) / (1024 * 1024), 1)
    except Exception:
        return 0.0


class DuffyQwen4UnloadVRAM(io.ComfyNode):
    """Any-type passthrough node that deterministically purges Qwen4 (and optionally ComfyUI models) at a graph boundary."""

    @classmethod
    def define_schema(cls) -> io.Schema:
        return io.Schema(
            node_id="Duffy_Qwen4UnloadVRAM",
            display_name="Qwen4 Unload VRAM",
            category="Duffy/LLM",
            description=(
                "Deterministic VRAM/RAM boundary node. Passes any input through untouched while "
                "unloading the cached Qwen4 runtime (and optionally all ComfyUI models) before "
                "downstream diffusion samplers execute."
            ),
            not_idempotent=True,
            inputs=[
                io.AnyType.Input(
                    "passthrough",
                    display_name="Passthrough",
                    tooltip="Any-type input anchoring graph execution order before downstream samplers.",
                ),
                io.Boolean.Input(
                    "unload_qwen4",
                    default=True,
                    display_name="Unload Qwen4",
                    tooltip="Deterministically close the cached Qwen4 Llama + MTMD handles and free GPU VRAM + host RAM.",
                ),
                io.Boolean.Input(
                    "unload_comfy_models",
                    default=False,
                    display_name="Unload Comfy Models",
                    tooltip="Also invoke comfy.model_management.unload_all_models() to evict all loaded ComfyUI models.",
                ),
                io.Boolean.Input(
                    "force_gc_and_empty_cache",
                    default=True,
                    display_name="Force GC & Empty Cache",
                    tooltip="Run gc.collect(), guarded CUDA synchronize/empty_cache, and comfy.model_management.soft_empty_cache().",
                ),
            ],
            outputs=[
                io.AnyType.Output(
                    "passthrough",
                    display_name="Passthrough",
                    tooltip="The original passthrough value returned untouched.",
                ),
                io.String.Output(
                    "status",
                    display_name="Status",
                    tooltip="Summary of teardown actions and freed GPU VRAM in MiB.",
                ),
            ],
            search_aliases=["qwen4 unload", "unload vram", "free vram", "purge llm"],
        )

    @classmethod
    def fingerprint_inputs(cls, **kwargs: Any) -> float:
        """Always return NaN so ComfyUI never skips VRAM teardown on cached graph replays."""
        return float("nan")

    @classmethod
    def execute(
        cls,
        passthrough: Any,
        unload_qwen4: bool = True,
        unload_comfy_models: bool = False,
        force_gc_and_empty_cache: bool = True,
    ) -> io.NodeOutput:
        free_before_mib = _query_free_vram_mib()
        actions: list[str] = []

        if unload_qwen4:
            was_loaded = Qwen4RuntimeManager.is_loaded()
            qwen_freed = Qwen4RuntimeManager.unload(force_gc_and_empty_cache=force_gc_and_empty_cache)
            if was_loaded:
                actions.append(f"unloaded Qwen4 (~{qwen_freed:.1f} MiB)")
            else:
                actions.append("Qwen4 already unloaded")

        if unload_comfy_models:
            try:
                comfy.model_management.unload_all_models()
                actions.append("unloaded ComfyUI models")
            except Exception as exc:
                logger.warning("[Duffy Qwen4] unload_all_models() warning: %s", exc)
                actions.append(f"ComfyUI unload warning: {exc}")

        if force_gc_and_empty_cache:
            gc.collect()
            try:
                if torch.cuda.is_available():
                    torch.cuda.synchronize()
                    torch.cuda.empty_cache()
            except Exception as exc:
                logger.debug("[Duffy Qwen4] CUDA cache flush warning: %s", exc)
            try:
                comfy.model_management.soft_empty_cache()
            except Exception as exc:
                logger.debug("[Duffy Qwen4] soft_empty_cache warning: %s", exc)
            actions.append("flushed GC & GPU cache")

        free_after_mib = _query_free_vram_mib()
        total_freed_mib = max(0.0, round(free_after_mib - free_before_mib, 1))
        summary = (
            f"Freed {total_freed_mib:.1f} MiB VRAM (free: {free_before_mib:.1f} -> {free_after_mib:.1f} MiB) | "
            + (", ".join(actions) if actions else "no-op")
        )
        logger.info("[Duffy Qwen4UnloadVRAM] %s", summary)
        return io.NodeOutput(passthrough, summary)
