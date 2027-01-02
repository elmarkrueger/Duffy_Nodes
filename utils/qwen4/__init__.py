"""Core backend utilities for the Duffy Qwen4-35B-A3B Vision & Prompt nodes.

This package intentionally avoids importing ``llama_cpp`` at module import time
so ComfyUI extension startup stays fast and fault-isolated when the optional
``llama-cpp-python`` wheel is absent.
"""

from .discovery import (
    AUTO_OPTION,
    DISABLED_OPTION,
    EMPTY_MODEL_PLACEHOLDER,
    NONE_OPTION,
    discover_qwen4_artifacts,
    ensure_llm_folder_registered,
    file_signature,
    is_safe_relpath,
    resolve_mmproj_path,
    resolve_ple_shards,
    resolve_safe_llm_path,
)
from .parser import (
    VALID_REASONING_EFFORTS,
    ParsedQwen4Output,
    build_template_args,
    parse_qwen4_output,
)
from .presets import (
    HARDWARE_PRESET_NAMES,
    HARDWARE_PRESETS,
    SAMPLING_PRESET_NAMES,
    GPUInfo,
    LoadConfig,
    detect_gpu_info,
    resolve_load_config,
    resolve_sampling_params,
    select_auto_preset,
)
from .runtime import (
    MEMORY_MODES,
    Qwen4RuntimeManager,
    install_comfy_unload_hook,
    register_workflow_unload_provider,
)
from .vision import (
    DEFAULT_IMAGE_USER_PROMPT,
    build_multimodal_messages,
    collect_images,
    compute_safe_max_tokens,
    estimate_vision_tokens,
    tensor_to_png_data_uri,
)

__all__ = [
    "AUTO_OPTION",
    "DEFAULT_IMAGE_USER_PROMPT",
    "DISABLED_OPTION",
    "EMPTY_MODEL_PLACEHOLDER",
    "GPUInfo",
    "HARDWARE_PRESETS",
    "HARDWARE_PRESET_NAMES",
    "LoadConfig",
    "MEMORY_MODES",
    "NONE_OPTION",
    "ParsedQwen4Output",
    "Qwen4RuntimeManager",
    "SAMPLING_PRESET_NAMES",
    "VALID_REASONING_EFFORTS",
    "build_multimodal_messages",
    "build_template_args",
    "collect_images",
    "compute_safe_max_tokens",
    "detect_gpu_info",
    "discover_qwen4_artifacts",
    "ensure_llm_folder_registered",
    "estimate_vision_tokens",
    "file_signature",
    "install_comfy_unload_hook",
    "is_safe_relpath",
    "parse_qwen4_output",
    "register_workflow_unload_provider",
    "resolve_load_config",
    "resolve_mmproj_path",
    "resolve_ple_shards",
    "resolve_safe_llm_path",
    "resolve_sampling_params",
    "select_auto_preset",
    "tensor_to_png_data_uri",
]
