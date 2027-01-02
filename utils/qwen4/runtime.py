"""Thread-safe Qwen4 runtime manager, streaming cancellation, OOM ladder, and ComfyUI lifecycle hooks."""

from __future__ import annotations

import contextlib
import gc
import logging
import threading
import time
from typing import Any, Iterator, Optional

import comfy.model_management
import torch

from .bootstrap import (
    callable_accepts_kwarg,
    filter_kwargs_for_callable,
    import_llama_cpp,
    import_mtmd_handler,
    import_speculative_types,
    resolve_flash_attn_type,
    resolve_ggml_type,
    resolve_lazy_mode_enum,
    resolve_load_mode_enum,
)
from .parser import ParsedQwen4Output, build_template_args, parse_qwen4_output
from .presets import GPUInfo, LoadConfig, detect_gpu_info
from .vision import compute_safe_max_tokens

logger = logging.getLogger(__name__)

MEMORY_MODES: tuple[str, ...] = (
    "unload_after_run",
    "unload_after_workflow",
    "unload_all_after_workflow",
    "keep_in_vram_auto_evict",
    "keep_in_vram",
)

_DEFAULT_REASONING_BUDGET_MSG = (
    "\n\nI have completed my analysis. I will now write the final prompt.\n"
)


def _get_free_vram_bytes() -> int:
    """Safely query current free GPU VRAM in bytes without hard-coded device literals."""
    try:
        if torch.cuda.is_available():
            free_b, _total_b = torch.cuda.mem_get_info()
            return int(free_b)
    except Exception:
        pass
    try:
        dev = comfy.model_management.get_torch_device()
        return int(comfy.model_management.get_free_memory(dev))
    except Exception:
        return 0


def _flush_gpu_and_gc(force_gc_and_empty_cache: bool = True) -> None:
    """Release Python objects and flush GPU allocator caches safely."""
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


def _is_probable_oom(exc: BaseException) -> bool:
    """Heuristic check for CUDA/ggml out-of-memory allocation failures."""
    if isinstance(exc, MemoryError):
        return True
    oom_cls = getattr(comfy.model_management, "OOM_EXCEPTION", None)
    if oom_cls is not None and isinstance(exc, oom_cls):
        return True
    msg = str(exc).lower()
    markers = (
        "out of memory",
        "cuda_error_out_of_memory",
        "failed to allocate",
        "ggml_backend_cuda_buffer_type_alloc_buffer",
        "not enough memory",
        "alloc_buffer",
        "vram",
        "oom",
    )
    return any(m in msg for m in markers)


def _is_probable_split_error(exc: BaseException) -> bool:
    """Heuristic check for GGUF split-shard header or missing split failures."""
    msg = str(exc).lower()
    return any(k in msg for k in ("split", "shard", "00002-of-", "failed to load model"))


class _TextOnlyTemplateHandler:
    """Lightweight chat handler used when ``mmproj_name == 'disabled'``.

    Wraps ``llama_cpp.llama_chat_format.Jinja2ChatFormatter`` and forwards
    ``extra_template_arguments`` (``reasoning_effort``, ``enable_thinking``,
    ``preserve_thinking``) into Qwen4's embedded GGUF Jinja template so text-only
    runs without mmproj obey all four ``reasoning_effort`` levels.
    """

    def __init__(self, extra_template_arguments: dict[str, Any]) -> None:
        self.extra_template_arguments: dict[str, Any] = dict(extra_template_arguments)
        self._formatter: Any = None
        self._cached_template: Optional[str] = None

    def _get_formatter(self, llama: Any) -> Any:
        from llama_cpp import llama_chat_format  # noqa: PLC0415

        metadata = getattr(llama, "metadata", None) or {}
        template = metadata.get("tokenizer.chat_template")
        if not template:
            return None
        if self._formatter is not None and self._cached_template == template:
            return self._formatter

        eos_token = ""
        bos_token = ""
        try:
            eos_id = llama.token_eos()
            if eos_id is not None and eos_id >= 0:
                eos_token = llama.detokenize([eos_id], special=True).decode("utf-8", errors="ignore")
        except Exception:
            pass
        try:
            bos_id = llama.token_bos()
            if bos_id is not None and bos_id >= 0:
                bos_token = llama.detokenize([bos_id], special=True).decode("utf-8", errors="ignore")
        except Exception:
            pass

        self._formatter = llama_chat_format.Jinja2ChatFormatter(
            template=template,
            eos_token=eos_token,
            bos_token=bos_token,
        )
        self._cached_template = template
        return self._formatter

    def __call__(self, *, llama: Any, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        from llama_cpp import llama_chat_format  # noqa: PLC0415

        formatter = self._get_formatter(llama)
        if formatter is None:
            fallback = llama_chat_format.get_chat_completion_handler("chatml")
            return fallback(llama=llama, messages=messages, **kwargs)

        extra_args = dict(self.extra_template_arguments)

        def _bound_formatter(**fmt_kwargs: Any) -> Any:
            merged = dict(extra_args)
            merged.update(fmt_kwargs)
            return formatter(**merged)

        handler = llama_chat_format._convert_text_completion_to_chat_completion_handler(
            _bound_formatter
        )
        return handler(llama=llama, messages=messages, **kwargs)

    def close(self) -> None:
        self._formatter = None
        self._cached_template = None


def _read_perf_timings(llama_cpp_mod: Any, llm: Any) -> tuple[Optional[float], Optional[float]]:
    """Extract ``(prefill_tok_s, decode_tok_s)`` from ``llama_perf_context`` if available."""
    try:
        inner = getattr(llama_cpp_mod, "llama_cpp", None)
        perf_fn = getattr(inner, "llama_perf_context", None)
        ctx = getattr(getattr(llm, "_ctx", None), "ctx", None)
        if perf_fn is None or ctx is None:
            return None, None
        perf = perf_fn(ctx)
        n_p_eval = int(getattr(perf, "n_p_eval", 0))
        t_p_eval_ms = float(getattr(perf, "t_p_eval_ms", 0.0))
        n_eval = int(getattr(perf, "n_eval", 0))
        t_eval_ms = float(getattr(perf, "t_eval_ms", 0.0))
        prefill_tps = (n_p_eval / (t_p_eval_ms / 1000.0)) if (n_p_eval > 0 and t_p_eval_ms > 0.0) else None
        decode_tps = (n_eval / (t_eval_ms / 1000.0)) if (n_eval > 0 and t_eval_ms > 0.0) else None
        return prefill_tps, decode_tps
    except Exception:
        return None, None


def _reset_perf_timings(llama_cpp_mod: Any, llm: Any) -> None:
    """Reset per-turn ``llama_perf_context`` counters before generation."""
    try:
        inner = getattr(llama_cpp_mod, "llama_cpp", None)
        reset_fn = getattr(inner, "llama_perf_context_reset", None)
        ctx = getattr(getattr(llm, "_ctx", None), "ctx", None)
        if reset_fn is not None and ctx is not None:
            reset_fn(ctx)
    except Exception:
        pass


@contextlib.contextmanager
def _preserve_qwen4_think_tokens(llm: Any) -> Iterator[None]:
    """Preserve Qwen4's special ``<think>`` / ``</think>`` tokens during detokenization.

    In Qwen4-35B-A3B GGUF vocabularies, ``<think>`` (248068) and ``</think>``
    (248069) are marked as special tokens, so ``llama_cpp``'s default
    ``token_to_piece(..., special=False)`` / ``detokenize(..., special=False)``
    silently strips them to ``b""`` and glues thinking onto the final response.
    This context manager narrowly enables ``special=True`` ONLY for those two
    token IDs on the active ``llm._model`` instance and restores the original
    methods unconditionally on exit.
    """
    model = getattr(llm, "_model", None)
    tokenize_fn = getattr(llm, "tokenize", None)
    if model is None or not callable(tokenize_fn):
        yield
        return

    orig_t2p = getattr(model, "token_to_piece", None)
    orig_detok = getattr(model, "detokenize", None)
    if not callable(orig_t2p) or not callable(orig_detok):
        yield
        return

    think_token_ids: set[int] = set()
    for tag in (b"<think>", b"</think>"):
        try:
            toks = tokenize_fn(tag, add_bos=False, special=True)
            if isinstance(toks, (list, tuple)) and len(toks) == 1:
                tid = int(toks[0])
                if orig_t2p(tid, special=False) == b"" and orig_t2p(tid, special=True) == tag:
                    think_token_ids.add(tid)
        except Exception:
            continue

    if not think_token_ids:
        yield
        return

    def _wrapped_token_to_piece(token: int, special: bool = False) -> bytes:
        if not special and int(token) in think_token_ids:
            return orig_t2p(token, special=True)
        return orig_t2p(token, special=special)

    def _wrapped_detokenize(tokens: list[int], special: bool = False) -> bytes:
        if special or not any(int(t) in think_token_ids for t in tokens):
            return orig_detok(tokens, special=special)
        parts: list[bytes] = []
        normal_run: list[int] = []
        for t in tokens:
            if int(t) in think_token_ids:
                if normal_run:
                    parts.append(orig_detok(normal_run, special=False))
                    normal_run = []
                parts.append(orig_t2p(int(t), special=True))
            else:
                normal_run.append(t)
        if normal_run:
            parts.append(orig_detok(normal_run, special=False))
        return b"".join(parts)

    model.token_to_piece = _wrapped_token_to_piece
    model.detokenize = _wrapped_detokenize
    try:
        yield
    finally:
        model.token_to_piece = orig_t2p
        model.detokenize = orig_detok


class Qwen4RuntimeManager:
    """Thread-safe singleton owning the active Qwen4 ``Llama`` + ``MTMD`` handle."""

    _lock = threading.RLock()
    _llm: Any = None
    _chat_handler: Any = None
    _config_hash: Optional[str] = None
    _load_config: Optional[LoadConfig] = None
    _resolved_preset: str = ""
    _auto_evict_enabled: bool = True
    _unload_on_workflow_end: bool = False
    _unload_all_comfy_on_workflow_end: bool = False
    _fallback_notes: list[str] = []

    @classmethod
    def is_loaded(cls) -> bool:
        with cls._lock:
            return cls._llm is not None

    @classmethod
    def _close_handles_locked(cls, llm: Any, chat_handler: Any) -> None:
        """Close ``chat_handler`` strictly before ``llm`` (deterministically freeing VRAM & file handles)."""
        if chat_handler is not None:
            close_fn = getattr(chat_handler, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as exc:
                    logger.warning("[Duffy Qwen4] chat_handler.close() warning: %s", exc)
        if llm is not None:
            close_fn = getattr(llm, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as exc:
                    logger.warning("[Duffy Qwen4] llm.close() warning: %s", exc)

    @classmethod
    def unload(cls, force_gc_and_empty_cache: bool = True) -> float:
        """Deterministically close Qwen4 handles and return freed VRAM delta in MiB."""
        with cls._lock:
            free_before = _get_free_vram_bytes()
            had_model = cls._llm is not None or cls._chat_handler is not None

            handler = cls._chat_handler
            llm = cls._llm
            cls._chat_handler = None
            cls._llm = None
            cls._config_hash = None
            cls._load_config = None
            cls._resolved_preset = ""
            cls._fallback_notes = []

            cls._close_handles_locked(llm, handler)
            del handler, llm

            if had_model or force_gc_and_empty_cache:
                _flush_gpu_and_gc(force_gc_and_empty_cache=force_gc_and_empty_cache)

            free_after = _get_free_vram_bytes()
            freed_mib = max(0.0, (free_after - free_before) / (1024 * 1024))
            if had_model:
                logger.info("[Duffy Qwen4] Unloaded model cleanly (freed ~%.1f MiB VRAM).", freed_mib)
            return round(freed_mib, 1)

    @classmethod
    def unload_if_auto_evict(cls) -> float:
        """Unload Qwen4 when ComfyUI requests global eviction and auto-evict is permitted."""
        with cls._lock:
            if cls._llm is None:
                return 0.0
            if not cls._auto_evict_enabled:
                logger.debug("[Duffy Qwen4] Skipping auto-evict because memory_mode='keep_in_vram'.")
                return 0.0
            return cls.unload(force_gc_and_empty_cache=True)

    @classmethod
    def handle_workflow_end(cls) -> None:
        """Triggered by ComfyUI's V3 ``CacheProvider.on_prompt_end()`` at workflow completion."""
        unload_qwen4 = False
        unload_comfy = False
        with cls._lock:
            unload_qwen4 = cls._unload_on_workflow_end
            unload_comfy = cls._unload_all_comfy_on_workflow_end
            cls._unload_on_workflow_end = False
            cls._unload_all_comfy_on_workflow_end = False

            if unload_qwen4 and cls._llm is not None:
                cls.unload(force_gc_and_empty_cache=True)

        if unload_comfy:
            logger.info(
                "[Duffy Qwen4] Workflow complete (unload_all_after_workflow): "
                "evicting all ComfyUI models and flushing caches."
            )
            try:
                comfy.model_management.unload_all_models()
            except Exception as exc:
                logger.warning("[Duffy Qwen4] unload_all_models() during workflow end failed: %s", exc)
            _flush_gpu_and_gc(force_gc_and_empty_cache=True)

    @classmethod
    def _build_single_instance_locked(
        cls,
        cfg: LoadConfig,
        template_args: dict[str, Any],
        verbose_native_logs: bool,
    ) -> tuple[Any, Any]:
        """Instantiate ``chat_handler`` (when enabled) and ``Llama`` with signature filtering."""
        llama_cpp_mod = import_llama_cpp()
        handler: Any = None
        llm: Any = None

        try:
            if cfg.mmproj_path:
                handler_cls = import_mtmd_handler()
                raw_handler_kwargs: dict[str, Any] = {
                    "mmproj_path": str(cfg.mmproj_path),
                    "chat_format": None,
                    "use_gpu": (cfg.mmproj_device == "gpu"),
                    "flash_attn": bool(cfg.flash_attn),
                    "image_min_tokens": int(cfg.image_min_tokens),
                    "image_max_tokens": int(cfg.image_max_tokens),
                    "extra_template_arguments": dict(template_args),
                    "verbose": bool(verbose_native_logs),
                }
                handler_kwargs = filter_kwargs_for_callable(
                    handler_cls, raw_handler_kwargs, logger_tag="GenericMTMDChatHandler"
                )
                handler = handler_cls(**handler_kwargs)
            else:
                handler = _TextOnlyTemplateHandler(extra_template_arguments=template_args)

            raw_llama_kwargs: dict[str, Any] = {
                "model_path": str(cfg.model_path),
                "n_gpu_layers": int(cfg.n_gpu_layers),
                "n_ctx": int(cfg.n_ctx),
                "n_seq_max": 1,
                "n_batch": int(cfg.n_batch),
                "n_ubatch": int(cfg.n_ubatch),
                "flash_attn_type": resolve_flash_attn_type(llama_cpp_mod, cfg.flash_attn),
                "type_k": resolve_ggml_type(llama_cpp_mod, cfg.kv_cache_type_k),
                "type_v": resolve_ggml_type(llama_cpp_mod, cfg.kv_cache_type_v),
                "load_mode": resolve_load_mode_enum(llama_cpp_mod, cfg.load_mode),
                "lazy_mode": resolve_lazy_mode_enum(llama_cpp_mod, cfg.lazy_mode),
                "ctx_checkpoints": int(cfg.ctx_checkpoints),
                "n_threads": int(cfg.n_threads),
                "verbose": bool(verbose_native_logs),
            }

            if cfg.ple_shards:
                raw_llama_kwargs["model_shards"] = list(cfg.ple_shards)

            if handler is not None:
                raw_llama_kwargs["chat_handler"] = handler

            # Offload topology
            if cfg.offload_strategy == "dynamic_moe_cache":
                raw_llama_kwargs["cpu_moe"] = True
                raw_llama_kwargs["moe_cache_size"] = int(cfg.moe_cache_bytes)
                raw_llama_kwargs["moe_cache_cpu_share"] = float(cfg.moe_cache_cpu_share)
            elif cfg.offload_strategy == "hybrid_both":
                raw_llama_kwargs["cpu_moe"] = False
                raw_llama_kwargs["n_cpu_moe"] = int(cfg.n_cpu_moe)
                raw_llama_kwargs["moe_cache_size"] = int(cfg.moe_cache_bytes)
                raw_llama_kwargs["moe_cache_cpu_share"] = float(cfg.moe_cache_cpu_share)
            else:  # static_n_cpu_moe
                raw_llama_kwargs["cpu_moe"] = False
                raw_llama_kwargs["n_cpu_moe"] = int(cfg.n_cpu_moe)

            # Optional embedded blk.40 MTP speculative decoding
            if cfg.enable_mtp:
                SpecConfig, SpeculativeType = import_speculative_types()
                raw_llama_kwargs["load_mtp"] = True
                raw_llama_kwargs["speculative"] = SpecConfig(
                    spec_type=SpeculativeType.DRAFT_MTP,
                    draft_model_path=None,
                    draft_n_max=int(cfg.mtp_draft_n_max),
                )

            llama_cls = llama_cpp_mod.Llama
            llama_kwargs = filter_kwargs_for_callable(llama_cls, raw_llama_kwargs, logger_tag="Llama")
            llm = llama_cls(**llama_kwargs)
            return llm, handler
        except Exception as exc:
            cls._close_handles_locked(llm, handler)
            _flush_gpu_and_gc(force_gc_and_empty_cache=True)
            if cfg.ple_shards and _is_probable_split_error(exc):
                raise RuntimeError(
                    f"Failed to load split Qwen4 checkpoint '{cfg.model_path}' with "
                    f"model_shards={list(cfg.ple_shards)}: {exc}. "
                    "If llama_model_load_from_splits rejected this header combination, "
                    "create a zero-copy NTFS hardlink (`mklink /H`) naming the PLE shard as "
                    "the sibling `-00002-of-00002.gguf` file in the primary model folder."
                ) from exc
            raise

    @classmethod
    def _ensure_loaded_locked(
        cls,
        cfg: LoadConfig,
        hardware_preset: str,
        resolved_preset: str,
        template_args: dict[str, Any],
        unload_comfy_models_first: bool,
        verbose_native_logs: bool,
    ) -> tuple[Any, Any, LoadConfig, float, list[str]]:
        """Load or reuse the cached Qwen4 model, applying the 2-step OOM recovery ladder if needed."""
        desired_hash = cfg.config_hash()
        if cls._llm is not None and cls._config_hash == desired_hash:
            return cls._llm, cls._chat_handler, cls._load_config or cfg, 0.0, list(cls._fallback_notes)

        # Config changed or cold load: unload previous Qwen4 first
        if cls._llm is not None or cls._chat_handler is not None:
            cls.unload(force_gc_and_empty_cache=True)

        # Pre-load ComfyUI model eviction
        if unload_comfy_models_first:
            logger.info("[Duffy Qwen4] Evicting ComfyUI diffusion models before loading Qwen4...")
            try:
                comfy.model_management.unload_all_models()
            except Exception as exc:
                logger.warning("[Duffy Qwen4] Pre-load unload_all_models() warning: %s", exc)
            _flush_gpu_and_gc(force_gc_and_empty_cache=True)

        llama_cpp_mod = import_llama_cpp()
        gpu_info = detect_gpu_info()
        logger.info(
            "[Duffy Qwen4] Loading model=%s | preset=%s | gpu=%s (%.0f MiB free / %.0f MiB total) "
            "| torch_cuda=%s | llama_cpp=%s",
            cfg.model_path,
            resolved_preset,
            gpu_info.device_name,
            gpu_info.free_vram_mib,
            gpu_info.total_vram_mib,
            torch.version.cuda,
            getattr(llama_cpp_mod, "__version__", "unknown"),
        )

        t0 = time.perf_counter()
        active_cfg = cfg
        fallback_notes: list[str] = []
        allow_oom_ladder = (hardware_preset == "auto")

        # Attempt 0: primary configuration
        try:
            llm, handler = cls._build_single_instance_locked(active_cfg, template_args, verbose_native_logs)
        except Exception as exc0:
            if not allow_oom_ladder or not _is_probable_oom(exc0):
                raise

            last_exc: BaseException = exc0
            llm = None
            handler = None

            # OOM Step 1: Demote mmproj_device GPU -> CPU (~1.32 GiB freed)
            if active_cfg.mmproj_path and active_cfg.mmproj_device == "gpu":
                note1 = "OOM step 1: demoted mmproj_device from gpu to cpu"
                logger.warning("[Duffy Qwen4] %s after error: %s", note1, last_exc)
                fallback_notes.append(note1)
                active_cfg = active_cfg.with_updates(mmproj_device="cpu")
                try:
                    llm, handler = cls._build_single_instance_locked(
                        active_cfg, template_args, verbose_native_logs
                    )
                except Exception as exc1:
                    if not _is_probable_oom(exc1):
                        raise
                    last_exc = exc1

            # OOM Step 2: Shift more MoE layers to CPU (+6 static or -1024 MiB dynamic cache)
            if llm is None:
                if active_cfg.offload_strategy == "dynamic_moe_cache":
                    new_cache = max(0, active_cfg.moe_cache_mib - 1024)
                    note2 = (
                        f"OOM step 2: reduced moe_cache_mib from {active_cfg.moe_cache_mib} "
                        f"to {new_cache} MiB"
                    )
                    logger.warning("[Duffy Qwen4] %s after error: %s", note2, last_exc)
                    fallback_notes.append(note2)
                    active_cfg = active_cfg.with_updates(moe_cache_mib=new_cache)
                else:
                    new_n_cpu = min(40, active_cfg.n_cpu_moe + 6)
                    note2 = (
                        f"OOM step 2: increased n_cpu_moe from {active_cfg.n_cpu_moe} "
                        f"to {new_n_cpu}"
                    )
                    logger.warning("[Duffy Qwen4] %s after error: %s", note2, last_exc)
                    fallback_notes.append(note2)
                    active_cfg = active_cfg.with_updates(n_cpu_moe=new_n_cpu)

                llm, handler = cls._build_single_instance_locked(
                    active_cfg, template_args, verbose_native_logs
                )

        load_time_s = time.perf_counter() - t0
        cls._llm = llm
        cls._chat_handler = handler
        # Store desired_hash so subsequent identical requests reuse the fallback-loaded handle
        cls._config_hash = desired_hash
        cls._load_config = active_cfg
        cls._resolved_preset = resolved_preset
        cls._fallback_notes = list(fallback_notes)
        return llm, handler, active_cfg, load_time_s, fallback_notes

    @classmethod
    def generate(
        cls,
        *,
        load_config: LoadConfig,
        hardware_preset: str,
        resolved_preset: str,
        gpu_info: GPUInfo,
        memory_mode: str,
        messages: list[dict[str, Any]],
        image_dims: list[tuple[int, int]],
        system_prompt: str,
        user_prompt: str,
        reasoning_effort: str,
        reasoning_budget: int,
        max_tokens: int,
        sampling_params: dict[str, float | int],
        seed: int,
        unload_comfy_models_first: bool,
        verbose_native_logs: bool,
    ) -> tuple[ParsedQwen4Output, dict[str, Any]]:
        """Run a full Qwen4 inference turn with streaming cancellation and deterministic teardown."""
        if memory_mode not in MEMORY_MODES:
            raise ValueError(f"Unsupported memory_mode '{memory_mode}'. Expected one of {MEMORY_MODES}.")

        template_args = build_template_args(reasoning_effort)

        with cls._lock:
            vram_free_before_mib = round(_get_free_vram_bytes() / (1024 * 1024), 1)
            load_time_s = 0.0
            fallback_notes: list[str] = []

            try:
                llm, handler, active_cfg, load_time_s, fallback_notes = cls._ensure_loaded_locked(
                    cfg=load_config,
                    hardware_preset=hardware_preset,
                    resolved_preset=resolved_preset,
                    template_args=template_args,
                    unload_comfy_models_first=unload_comfy_models_first,
                    verbose_native_logs=verbose_native_logs,
                )

                # Zero-reload template sync for reasoning_effort / enable_thinking
                if handler is not None and hasattr(handler, "extra_template_arguments"):
                    handler.extra_template_arguments = dict(template_args)
                llm_handler = getattr(llm, "chat_handler", None)
                if llm_handler is not None and hasattr(llm_handler, "extra_template_arguments"):
                    llm_handler.extra_template_arguments = dict(template_args)

                # Compute effective n_ctx and clamp max_tokens for vision/text headroom
                n_ctx_actual = active_cfg.n_ctx
                n_ctx_seq_fn = getattr(llm, "n_ctx_seq", None)
                if callable(n_ctx_seq_fn):
                    try:
                        val = int(n_ctx_seq_fn())
                        if val > 0:
                            n_ctx_actual = val
                    except Exception:
                        pass

                effective_max_tokens = compute_safe_max_tokens(
                    n_ctx=n_ctx_actual,
                    requested_max_tokens=max_tokens,
                    image_dims=image_dims,
                    image_max_tokens=active_cfg.image_max_tokens,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                )

                llama_cpp_mod = import_llama_cpp()
                _reset_perf_timings(llama_cpp_mod, llm)

                # Build create_chat_completion kwargs defensively
                comp_fn = llm.create_chat_completion
                raw_comp_kwargs: dict[str, Any] = {
                    "messages": messages,
                    "max_tokens": int(effective_max_tokens),
                    "temperature": float(sampling_params["temperature"]),
                    "top_p": float(sampling_params["top_p"]),
                    "top_k": int(sampling_params["top_k"]),
                    "min_p": float(sampling_params["min_p"]),
                    "repeat_penalty": float(sampling_params["repeat_penalty"]),
                    "seed": int(seed),
                    "stream": True,
                }

                pres_pen = float(sampling_params["presence_penalty"])
                if callable_accepts_kwarg(comp_fn, "presence_penalty"):
                    raw_comp_kwargs["presence_penalty"] = pres_pen
                elif callable_accepts_kwarg(comp_fn, "present_penalty"):
                    raw_comp_kwargs["present_penalty"] = pres_pen

                if callable_accepts_kwarg(comp_fn, "chat_template_kwargs"):
                    raw_comp_kwargs["chat_template_kwargs"] = dict(template_args)

                if reasoning_effort == "off":
                    if callable_accepts_kwarg(comp_fn, "reasoning_budget"):
                        raw_comp_kwargs["reasoning_budget"] = 0
                elif int(reasoning_budget) >= 0:
                    if callable_accepts_kwarg(comp_fn, "reasoning_budget"):
                        raw_comp_kwargs["reasoning_budget"] = int(reasoning_budget)
                    if callable_accepts_kwarg(comp_fn, "reasoning_start_in_prompt"):
                        raw_comp_kwargs["reasoning_start_in_prompt"] = True
                    if int(reasoning_budget) > 0 and callable_accepts_kwarg(comp_fn, "reasoning_budget_message"):
                        raw_comp_kwargs["reasoning_budget_message"] = _DEFAULT_REASONING_BUDGET_MSG

                comp_kwargs = filter_kwargs_for_callable(
                    comp_fn, raw_comp_kwargs, logger_tag="create_chat_completion"
                )

                # Stream tokens with immediate ComfyUI cancellation checks and Qwen4 </think> preservation
                gen_t0 = time.perf_counter()
                first_token_t: Optional[float] = None
                content_chunks: list[str] = []
                reasoning_chunks: list[str] = []
                finish_reason: Optional[str] = None
                usage: dict[str, Any] = {}
                streamed_token_chunks = 0

                vram_free_min_bytes = _get_free_vram_bytes()

                with _preserve_qwen4_think_tokens(llm):
                    stream_iter = comp_fn(**comp_kwargs)
                    if isinstance(stream_iter, dict):
                        # Defensive fallback if a mock/override returned a non-streaming dict
                        choices = stream_iter.get("choices") or []
                        if choices:
                            msg = choices[0].get("message") or {}
                            if msg.get("content"):
                                content_chunks.append(str(msg["content"]))
                            if msg.get("reasoning_content"):
                                reasoning_chunks.append(str(msg["reasoning_content"]))
                            finish_reason = choices[0].get("finish_reason")
                        usage = dict(stream_iter.get("usage") or {})
                    else:
                        for chunk in stream_iter:
                            comfy.model_management.throw_exception_if_processing_interrupted()
                            if not isinstance(chunk, dict):
                                continue
                            if chunk.get("usage"):
                                usage = dict(chunk["usage"])
                            choices = chunk.get("choices") or []
                            if not choices:
                                continue
                            choice0 = choices[0]
                            if choice0.get("finish_reason"):
                                finish_reason = choice0["finish_reason"]
                            delta = choice0.get("delta") or {}
                            r_tok = delta.get("reasoning_content")
                            c_tok = delta.get("content")
                            if r_tok:
                                if first_token_t is None:
                                    first_token_t = time.perf_counter()
                                reasoning_chunks.append(str(r_tok))
                                streamed_token_chunks += 1
                            if c_tok:
                                if first_token_t is None:
                                    first_token_t = time.perf_counter()
                                content_chunks.append(str(c_tok))
                                streamed_token_chunks += 1

                gen_time_s = time.perf_counter() - gen_t0
                vram_free_after_gen = _get_free_vram_bytes()
                vram_free_min_bytes = min(vram_free_min_bytes, vram_free_after_gen) if vram_free_min_bytes > 0 else vram_free_after_gen

                full_content = "".join(content_chunks)
                full_reasoning = "".join(reasoning_chunks)

                parsed = parse_qwen4_output(
                    content=full_content,
                    reasoning_content=full_reasoning,
                    reasoning_effort=reasoning_effort,
                    finish_reason=finish_reason,
                )

                # Extract token counts and timings
                prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
                completion_tokens = int(usage.get("completion_tokens", 0) or 0)
                if completion_tokens <= 0 and streamed_token_chunks > 0:
                    completion_tokens = streamed_token_chunks
                if prompt_tokens <= 0:
                    total_ctx_tokens = int(getattr(llm, "n_tokens", 0) or 0)
                    if total_ctx_tokens > completion_tokens:
                        prompt_tokens = total_ctx_tokens - completion_tokens
                reasoning_tokens = int(
                    (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) or 0
                )
                if reasoning_tokens <= 0 and parsed.reasoning:
                    # Approximate when native usage doesn't break out reasoning_tokens
                    reasoning_tokens = max(1, len(parsed.reasoning) // 4)

                prefill_tps, decode_tps = _read_perf_timings(llama_cpp_mod, llm)
                if prefill_tps is None and first_token_t is not None and prompt_tokens > 0:
                    prefill_s = max(1e-6, first_token_t - gen_t0)
                    prefill_tps = prompt_tokens / prefill_s
                if decode_tps is None and completion_tokens > 0:
                    decode_s = max(1e-6, (gen_time_s - (first_token_t - gen_t0)) if first_token_t is not None else gen_time_s)
                    decode_tps = completion_tokens / decode_s

                vram_peak_mib = (
                    round(max(0.0, (gpu_info.total_vram_bytes - vram_free_min_bytes) / (1024 * 1024)), 1)
                    if gpu_info.total_vram_bytes > 0
                    else 0.0
                )

                telemetry: dict[str, Any] = {
                    "resolved_preset": resolved_preset,
                    "gpu_name": gpu_info.device_name,
                    "vram_total_mib": gpu_info.total_vram_mib,
                    "vram_free_before_mib": vram_free_before_mib,
                    "vram_peak_mib": vram_peak_mib,
                    "images_count": len(image_dims),
                    "prompt_tokens": prompt_tokens,
                    "reasoning_tokens": reasoning_tokens,
                    "completion_tokens": completion_tokens,
                    "prefill_tok_s": round(prefill_tps, 2) if prefill_tps is not None else 0.0,
                    "decode_tok_s": round(decode_tps, 2) if decode_tps is not None else 0.0,
                    "load_time_s": round(load_time_s, 3),
                    "gen_time_s": round(gen_time_s, 3),
                    "truncated_in_thinking": parsed.truncated_in_thinking,
                    "mtp_active": bool(active_cfg.enable_mtp),
                    "memory_mode": memory_mode,
                    "fallback_notes": list(fallback_notes),
                }
                return parsed, telemetry
            finally:
                if memory_mode == "unload_after_run":
                    cls._auto_evict_enabled = True
                    cls._unload_on_workflow_end = False
                    cls._unload_all_comfy_on_workflow_end = False
                    cls.unload(force_gc_and_empty_cache=True)
                elif memory_mode == "unload_after_workflow":
                    cls._auto_evict_enabled = True
                    cls._unload_on_workflow_end = True
                    cls._unload_all_comfy_on_workflow_end = False
                elif memory_mode == "unload_all_after_workflow":
                    # Immediately unload Qwen4 so downstream diffusion samplers have clean VRAM,
                    # and arm full ComfyUI + Qwen4 teardown at workflow completion.
                    cls._auto_evict_enabled = True
                    cls.unload(force_gc_and_empty_cache=True)
                    cls._unload_on_workflow_end = True
                    cls._unload_all_comfy_on_workflow_end = True
                elif memory_mode == "keep_in_vram_auto_evict":
                    cls._auto_evict_enabled = True
                    cls._unload_on_workflow_end = False
                    cls._unload_all_comfy_on_workflow_end = False
                elif memory_mode == "keep_in_vram":
                    cls._auto_evict_enabled = False
                    cls._unload_on_workflow_end = False
                    cls._unload_all_comfy_on_workflow_end = False


# ---------------------------------------------------------------------------
# ComfyUI Lifecycle Hooks (Global Unload & End-of-Workflow V3 CacheProvider)
# ---------------------------------------------------------------------------

def install_comfy_unload_hook() -> bool:
    """Idempotently wrap ``comfy.model_management.unload_all_models`` to evict Qwen4 safely.

    Only closes our llama.cpp handle and delegates to the original function —
    never mutates PyTorch model tensors outside inference_mode.
    """
    orig = getattr(comfy.model_management, "unload_all_models", None)
    if orig is None:
        return False
    if getattr(orig, "_qwen4_hook_installed", False):
        return False

    def _wrapped_unload_all_models(*args: Any, **kwargs: Any) -> Any:
        try:
            Qwen4RuntimeManager.unload_if_auto_evict()
        except Exception as exc:
            logger.warning("[Duffy Qwen4] unload_if_auto_evict() warning: %s", exc)
        return orig(*args, **kwargs)

    setattr(_wrapped_unload_all_models, "_qwen4_hook_installed", True)
    setattr(_wrapped_unload_all_models, "_qwen4_orig_unload", orig)
    comfy.model_management.unload_all_models = _wrapped_unload_all_models
    logger.debug("[Duffy Qwen4] Installed idempotent comfy.model_management.unload_all_models hook.")
    return True


_WORKFLOW_PROVIDER_REGISTERED = False
_WORKFLOW_PROVIDER_INSTANCE: Any = None


def _build_workflow_provider_class() -> type:
    """Build the ``Qwen4WorkflowUnloadProvider`` subclassing ``Caching.CacheProvider``."""
    try:
        from comfy_api.latest import Caching  # noqa: PLC0415
        base_cls = Caching.CacheProvider
    except Exception:
        base_cls = object

    class Qwen4WorkflowUnloadProvider(base_cls):  # type: ignore[misc,valid-type]
        """Minimal V3 CacheProvider firing deterministic Qwen4 / full ComfyUI unload on workflow end."""

        def should_cache(self, context: Any, value: Any = None) -> bool:
            return False

        async def on_lookup(self, context: Any) -> None:
            return None

        async def on_store(self, context: Any, value: Any) -> None:
            return None

        def on_prompt_end(self, prompt_id: Any) -> None:
            try:
                Qwen4RuntimeManager.handle_workflow_end()
            except Exception as exc:
                logger.warning("[Duffy Qwen4] on_prompt_end cleanup warning: %s", exc)

    return Qwen4WorkflowUnloadProvider


Qwen4WorkflowUnloadProvider = _build_workflow_provider_class()


async def register_workflow_unload_provider() -> bool:
    """Register ``Qwen4WorkflowUnloadProvider`` once with ComfyUI's V3 ``ComfyAPI().caching``."""
    global _WORKFLOW_PROVIDER_REGISTERED, _WORKFLOW_PROVIDER_INSTANCE
    if _WORKFLOW_PROVIDER_REGISTERED:
        return False

    try:
        from comfy_api.latest import ComfyAPI  # noqa: PLC0415
        api = ComfyAPI()
        caching = getattr(api, "caching", None)
        register_fn = getattr(caching, "register_provider", None)
        if register_fn is None:
            return False
        provider = Qwen4WorkflowUnloadProvider()
        await register_fn(provider)
        _WORKFLOW_PROVIDER_INSTANCE = provider
        _WORKFLOW_PROVIDER_REGISTERED = True
        logger.debug("[Duffy Qwen4] Registered Qwen4WorkflowUnloadProvider (on_prompt_end).")
        return True
    except Exception as exc:
        logger.debug("[Duffy Qwen4] Could not register Qwen4WorkflowUnloadProvider: %s", exc)
        return False
