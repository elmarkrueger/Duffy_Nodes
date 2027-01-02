"""Windows CUDA 13.0 DLL bootstrap and lazy ``llama_cpp`` compatibility helpers.

All ``llama_cpp`` imports are strictly deferred until execution time so node
registration never fails if a collaborator does not have the optional
JamePeng ``llama-cpp-python`` wheel installed.
"""

from __future__ import annotations

import inspect
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_BOOTSTRAP_LOCK = threading.RLock()
_BOOTSTRAPPED = False
_DLL_COOKIES: list[Any] = []
_REGISTERED_DIRS: set[str] = set()

# Canonical GGMLType enum integers in llama.cpp v1.0.0+
_GGML_TYPE_FALLBACKS: dict[str, int] = {
    "f16": 1,
    "q4_0": 2,
    "q8_0": 8,
    "f8_e4m3": 43,
}

# Canonical llama_load_mode enum integers in llama.cpp v1.0.0+
_LOAD_MODE_FALLBACKS: dict[str, int] = {
    "auto": -1,
    "none": 0,
    "mmap": 1,
    "mlock": 2,
    "mmap_mlock": 3,
    "dio": 4,
    "direct_io": 4,
}

# Canonical llama_lazy_mode enum integers in llama.cpp v1.0.0+
_LAZY_MODE_FALLBACKS: dict[str, int] = {
    "off": 0,
    "auto": 1,
    "on": 2,
}


def _candidate_cuda_dll_dirs(torch_mod: Any) -> list[Path]:
    """Return existing Windows directories that may host CUDA 13.0 / llama.cpp DLLs."""
    candidates: list[Path] = []
    torch_file = getattr(torch_mod, "__file__", None)
    if torch_file:
        torch_dir = Path(torch_file).resolve().parent
        candidates.append(torch_dir / "lib")
        site_packages = torch_dir.parent
        candidates.append(site_packages / "llama_cpp" / "lib")
        nvidia_root = site_packages / "nvidia"
        if nvidia_root.is_dir():
            for child in sorted(nvidia_root.iterdir()):
                bin_dir = child / "bin"
                if bin_dir.is_dir():
                    candidates.append(bin_dir)

    for entry in sys.path:
        if not entry:
            continue
        sp = Path(entry)
        if sp.name.lower() == "site-packages" and sp.is_dir():
            candidates.append(sp / "llama_cpp" / "lib")
            nvidia_root = sp / "nvidia"
            if nvidia_root.is_dir():
                for child in sorted(nvidia_root.iterdir()):
                    bin_dir = child / "bin"
                    if bin_dir.is_dir():
                        candidates.append(bin_dir)

    cuda_path = os.environ.get("CUDA_PATH")
    if cuda_path:
        candidates.append(Path(cuda_path) / "bin")

    existing: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        try:
            if not path.is_dir():
                continue
            key = os.path.normcase(str(path.resolve()))
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            existing.append(path.resolve())
    return existing


def bootstrap_cuda_dlls() -> list[str]:
    """Register bundled PyTorch CUDA 13.0 and llama_cpp DLL directories on Windows.

    Must run once before the first ``import llama_cpp`` so ``ggml-cuda.dll``
    binds to PyTorch's CUDA 13.0 runtime rather than silently falling back to CPU.
    Never gates CUDA availability on ``llama_supports_gpu_offload()``.
    """
    global _BOOTSTRAPPED
    with _BOOTSTRAP_LOCK:
        if _BOOTSTRAPPED:
            return sorted(_REGISTERED_DIRS)

        import torch  # noqa: PLC0415  # Ensure PyTorch initializes CUDA runtime first

        if os.name == "nt" and hasattr(os, "add_dll_directory"):
            for directory in _candidate_cuda_dll_dirs(torch):
                dir_str = str(directory)
                norm = os.path.normcase(dir_str)
                if norm in _REGISTERED_DIRS:
                    continue
                try:
                    cookie = os.add_dll_directory(dir_str)
                    _DLL_COOKIES.append(cookie)
                    _REGISTERED_DIRS.add(norm)
                except OSError as exc:
                    logger.debug("[Duffy Qwen4] Could not register DLL dir '%s': %s", dir_str, exc)

        _BOOTSTRAPPED = True
        return sorted(_REGISTERED_DIRS)


def import_llama_cpp() -> Any:
    """Bootstrap CUDA DLL paths and lazily import ``llama_cpp``."""
    bootstrap_cuda_dlls()
    try:
        import llama_cpp  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError(
            "JamePeng llama-cpp-python (>= 0.4.12+cu130) is required for Duffy Qwen4 nodes. "
            "Do NOT run generic `pip install llama-cpp-python`; install the matching "
            "JamePeng release wheel into your ComfyUI Python environment."
        ) from exc
    return llama_cpp


def import_mtmd_handler() -> Any:
    """Lazily resolve ``GenericMTMDChatHandler`` from ``llama_cpp``."""
    import_llama_cpp()
    try:
        from llama_cpp.llama_multimodal import GenericMTMDChatHandler  # noqa: PLC0415
        return GenericMTMDChatHandler
    except ImportError:
        pass
    try:
        from llama_cpp.llama_chat_format import GenericMTMDChatHandler  # noqa: PLC0415
        return GenericMTMDChatHandler
    except ImportError as exc:
        raise RuntimeError(
            "GenericMTMDChatHandler is unavailable in the installed llama_cpp build. "
            "Upgrade to JamePeng/llama-cpp-python >= 0.4.10+cu130 for Qwen4 multimodal support."
        ) from exc


def import_speculative_types() -> tuple[Any, Any]:
    """Lazily resolve ``(SpecConfig, SpeculativeType)`` for optional MTP decoding."""
    llama_cpp_mod = import_llama_cpp()
    try:
        from llama_cpp.llama_speculative import SpecConfig, SpeculativeType  # noqa: PLC0415
        return SpecConfig, SpeculativeType
    except ImportError:
        pass

    spec_cfg = getattr(llama_cpp_mod, "SpecConfig", None)
    spec_type = getattr(llama_cpp_mod, "SpeculativeType", None)
    if spec_cfg is not None and spec_type is not None:
        return spec_cfg, spec_type

    raise RuntimeError(
        "SpecConfig / SpeculativeType are unavailable in the installed llama_cpp build; "
        "disable enable_mtp or upgrade JamePeng/llama-cpp-python."
    )


def resolve_ggml_type(llama_cpp_mod: Any, name: str) -> int:
    """Resolve a KV-cache quantization string (``f16``, ``q8_0``, ``q4_0``, ``f8_e4m3``) to GGMLType int."""
    key = (name or "q8_0").strip().lower()
    if key not in _GGML_TYPE_FALLBACKS:
        raise ValueError(f"Unsupported KV cache type '{name}'. Expected one of {sorted(_GGML_TYPE_FALLBACKS)}.")

    attr_name = f"GGML_TYPE_{key.upper()}"
    ggml_enum = None
    try:
        from llama_cpp._ggml import GGMLType  # noqa: PLC0415
        ggml_enum = GGMLType
    except Exception:
        ggml_enum = None

    if ggml_enum is not None and hasattr(ggml_enum, attr_name):
        return int(getattr(ggml_enum, attr_name))
    if llama_cpp_mod is not None and hasattr(llama_cpp_mod, attr_name):
        return int(getattr(llama_cpp_mod, attr_name))
    return _GGML_TYPE_FALLBACKS[key]


def resolve_load_mode_enum(llama_cpp_mod: Any, name: str) -> Any:
    """Map UI load_mode string (``none``, ``auto``, ``mmap``, ``dio``) to ``llama_load_mode``."""
    key = (name or "none").strip().lower()
    attr_map = {
        "none": "LLAMA_LOAD_MODE_NONE",
        "auto": "LLAMA_LOAD_MODE_AUTO",
        "mmap": "LLAMA_LOAD_MODE_MMAP",
        "dio": "LLAMA_LOAD_MODE_DIRECT_IO",
        "direct_io": "LLAMA_LOAD_MODE_DIRECT_IO",
    }
    if key not in attr_map:
        raise ValueError(f"Unsupported load_mode '{name}'.")
    attr = attr_map[key]
    inner = getattr(llama_cpp_mod, "llama_cpp", None) if llama_cpp_mod is not None else None
    enum_cls = getattr(inner, "llama_load_mode", None)
    if enum_cls is not None and hasattr(enum_cls, attr):
        return getattr(enum_cls, attr)
    return _LOAD_MODE_FALLBACKS[key]


def resolve_lazy_mode_enum(llama_cpp_mod: Any, name: str) -> Any:
    """Map UI lazy_mode string (``off``, ``auto``, ``on``) to ``llama_lazy_mode``."""
    key = (name or "off").strip().lower()
    attr_map = {
        "off": "LLAMA_LAZY_MODE_OFF",
        "auto": "LLAMA_LAZY_MODE_AUTO",
        "on": "LLAMA_LAZY_MODE_ON",
    }
    if key not in attr_map:
        raise ValueError(f"Unsupported lazy_mode '{name}'.")
    attr = attr_map[key]
    inner = getattr(llama_cpp_mod, "llama_cpp", None) if llama_cpp_mod is not None else None
    enum_cls = getattr(inner, "llama_lazy_mode", None)
    if enum_cls is not None and hasattr(enum_cls, attr):
        return getattr(enum_cls, attr)
    return _LAZY_MODE_FALLBACKS[key]


def resolve_flash_attn_type(llama_cpp_mod: Any, enabled: bool) -> Any:
    """Map boolean ``flash_attn`` to ``llama_flash_attn_type`` (1=ENABLED, 0=DISABLED)."""
    enum_cls = getattr(llama_cpp_mod, "llama_flash_attn_type", None) if llama_cpp_mod is not None else None
    if enum_cls is None and llama_cpp_mod is not None:
        inner = getattr(llama_cpp_mod, "llama_cpp", None)
        enum_cls = getattr(inner, "llama_flash_attn_type", None)

    attr = "LLAMA_FLASH_ATTN_TYPE_ENABLED" if enabled else "LLAMA_FLASH_ATTN_TYPE_DISABLED"
    if enum_cls is not None and hasattr(enum_cls, attr):
        return getattr(enum_cls, attr)
    return 1 if enabled else 0


def _collect_accepted_param_names(fn_or_cls: Any) -> tuple[set[str], bool]:
    """Collect explicit parameter names across a class MRO (or callable signature).

    Returns ``(explicit_names, accept_any)``. For classes that delegate
    ``**kwargs`` up an inheritance chain (e.g., ``GenericMTMDChatHandler`` ->
    ``MTMDChatHandler`` -> ``MTMDBaseHandler``), every explicit parameter in
    the MRO (excluding ``object``) is preserved while truly unknown parameters
    are filtered out cleanly.
    """
    explicit: set[str] = set()
    if isinstance(fn_or_cls, type):
        for cls in fn_or_cls.__mro__:
            if cls is object:
                continue
            init_fn = cls.__dict__.get("__init__")
            if init_fn is None:
                continue
            try:
                sig = inspect.signature(init_fn)
            except (TypeError, ValueError):
                return set(), True
            for name, param in sig.parameters.items():
                if name == "self":
                    continue
                if param.kind in (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                ):
                    explicit.add(name)
        if explicit:
            return explicit, False
        return set(), True

    try:
        sig = inspect.signature(fn_or_cls)
    except (TypeError, ValueError):
        return set(), True

    has_var_kw = False
    for name, param in sig.parameters.items():
        if name == "self":
            continue
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            has_var_kw = True
        elif param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            explicit.add(name)

    if has_var_kw and not explicit:
        return set(), True
    if has_var_kw:
        return explicit, True
    return explicit, False


def filter_kwargs_for_callable(
    fn_or_cls: Any,
    kwargs: dict[str, Any],
    logger_tag: str = "",
) -> dict[str, Any]:
    """Filter ``kwargs`` to parameters supported by ``fn_or_cls`` (MRO-aware)."""
    explicit, accept_any = _collect_accepted_param_names(fn_or_cls)
    if accept_any:
        return dict(kwargs)

    filtered: dict[str, Any] = {}
    dropped: list[str] = []
    for key, val in kwargs.items():
        if key in explicit:
            filtered[key] = val
        else:
            dropped.append(key)

    if dropped:
        tag = f" ({logger_tag})" if logger_tag else ""
        logger.info(
            "[Duffy Qwen4] Filtered unsupported keyword argument(s)%s: %s",
            tag,
            ", ".join(sorted(dropped)),
        )
    return filtered


def callable_accepts_kwarg(fn_or_cls: Any, kwarg_name: str) -> bool:
    """Return True if ``fn_or_cls`` explicitly accepts ``kwarg_name`` (or arbitrary ``**kwargs``)."""
    explicit, accept_any = _collect_accepted_param_names(fn_or_cls)
    return accept_any or (kwarg_name in explicit)
