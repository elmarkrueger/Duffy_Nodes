# Implementation Plan: Qwen4-35B-A3B Vision & Prompt Custom Nodes (`Duffy_Nodes`)

## Goal Description

Integrate the Qwen4-35B-A3B multimodal Vision & Prompt generation pipeline specified in [ComfyUI Qwen4-35B Node PRD.md](file:///D:/Duffy_Nodes/PRD/ComfyUI%20Qwen4-35B%20Node%20PRD.md) directly into the `Duffy_Nodes` repository as native ComfyUI Nodes 2.0 (V3 Schema) nodes:

1. **`DuffyQwen4VisionPrompt`** (`node_id="Duffy_Qwen4VisionPrompt"`, category `"Duffy/LLM"`): Loads and runs `Qwen4-35B-A3B` GGUF checkpoints—including split-shard resolution for `model_shards/Qwen4-35B-A3B-ngram-Q8_0.gguf` via `Llama(model_shards=[...])` and `mmproj-Qwen4-35B-A3B-BF16.gguf` via `GenericMTMDChatHandler`—supporting 0 to 4 optional `IMAGE` inputs, RTX 4060 Ti 16 GB / 8 GB automatic VRAM budgeting, strict Qwen4 Jinja `reasoning_effort` (`off`/`low`/`high`/`xhigh`), mode-aware sampling, 4-case reasoning/response parsing, streaming ComfyUI cancellation, and deterministic VRAM + host-RAM teardown.
2. **`DuffyQwen4UnloadVRAM`** (`node_id="Duffy_Qwen4UnloadVRAM"`, category `"Duffy/LLM"`): Lightweight `io.AnyType` passthrough node that deterministically purges Qwen4 (and optionally all ComfyUI diffusion models) at an exact graph boundary—ideal when chaining multiple Qwen4 nodes before a downstream `KSampler`.

### Environment Findings Verified Against Local Machine

Inspecting the live runtime (`D:\Easy_Installer\ComfyUI-Easy-Install\python_embeded\python.exe`) and ComfyUI installation confirmed the following details that shape the implementation:

- **GPU & Artifacts**: `NVIDIA GeForce RTX 4060 Ti` (`17,175,019,520` bytes / 16 GB VRAM), PyTorch `2.9.1+cu130`, `llama_cpp` `0.4.12+cu130`. All three Qwen4 files exist at `D:\Easy_Installer\ComfyUI-Easy-Install\ComfyUI\models\LLM\Qwen4-35B-A3B\`.
- **`llama_cpp` 0.4.12 API Nuances (Verified by `inspect`)**:
  - `Llama.__init__` uses `flash_attn_type` (`LLAMA_FLASH_ATTN_TYPE_ENABLED=1` / `DISABLED=0`), **not** `flash_attn=True` (`flash_attn` is accepted by `MTMDBaseHandler` / `GenericMTMDChatHandler`, whereas `Llama` uses `flash_attn_type`).
  - `Llama.__init__` requires **both** `load_mtp=True` and `speculative=SpecConfig(spec_type=SpeculativeType.DRAFT_MTP, ...)` when MTP is enabled.
  - `Llama.create_chat_completion` does **not** accept a `chat_template_kwargs` argument; Qwen4 template variables (`reasoning_effort`, `enable_thinking`, `preserve_thinking`) must be injected via `GenericMTMDChatHandler.extra_template_arguments` (and a lightweight custom Jinja2 handler wrapper when `mmproj_name == "disabled"`).
  - `GenericMTMDChatHandler.__init__` accepts `**kwargs` and delegates to `MTMDChatHandler` → `MTMDBaseHandler`, so `inspect.signature` filtering must walk the MRO (rather than inspecting only the leaf `__init__`) to preserve `use_gpu`, `image_min_tokens`, `image_max_tokens`, `extra_template_arguments`, and `flash_attn`.
  - `GGMLType` lives in `llama_cpp._ggml.GGMLType` (`F16=1`, `Q4_0=2`, `Q8_0=8`, `F8_E4M3=43`).
- **ComfyUI V3 Lifecycle Verification**: `execution.py:955` invokes `Caching.CacheProvider.on_prompt_end(prompt_id)` inside `execute_async`'s `finally:` block, guaranteeing execution on workflow success, error, or user interrupt.

---

## Key Architectural Contracts & Confirmed Decisions

> [!IMPORTANT]
> **Duffy_Nodes Naming & Layout Alignment**
> The PRD was written as a standalone pack (`ComfyUI-Qwen4-Vision`, `Qwen4VisionPromptNode`, `Qwen4UnloadVRAMNode`, category `LLM/Qwen4`). To comply with `Duffy_Nodes` repository rules (`.agents/rules/1_project_structure.md` and `comfyui-node-basics`), this plan integrates them as:
> - **Primary node**: `DuffyQwen4VisionPrompt` (`node_id="Duffy_Qwen4VisionPrompt"`, display name `"Qwen4 35B-A3B Vision & Prompt (GGUF)"`, category `"Duffy/LLM"`) in [nodes/qwen4_vision_prompt.py](file:///D:/Duffy_Nodes/nodes/qwen4_vision_prompt.py)
> - **Companion node**: `DuffyQwen4UnloadVRAM` (`node_id="Duffy_Qwen4UnloadVRAM"`, display name `"Qwen4 Unload VRAM"`, category `"Duffy/LLM"`) in [nodes/qwen4_unload_vram.py](file:///D:/Duffy_Nodes/nodes/qwen4_unload_vram.py)
> - **Support package**: modular runtime/discovery/vision/parser/presets modules in `utils/qwen4/` (matching `utils/gemma_common.py`, `utils/memory.py`, `utils/media.py`).

> [!IMPORTANT]
> **Unloading Everything After Run / Workflow Completion**
> To match the other Duffy LLM nodes (`unload_model` / `keep_model_loaded=False`) **and** support both multi-LLM and LLM-to-Diffusion workflows cleanly, `memory_mode` (visible default widget on `DuffyQwen4VisionPrompt`) provides **5 modes** (default: `"unload_after_run"`):
> 1. **`"unload_after_run"` *(Default)***: Deterministically unloads **everything** Qwen4 holds (`chat_handler.close()`, `llm.close()`, 35B backbone VRAM, BF16 mmproj, KV/DeltaNet/MoE caches, and the 21.76 GB Q8_0 PLE n-gram host-RAM allocation + Windows file handles, followed by `gc.collect()`, guarded CUDA sync/empty_cache, and `comfy.model_management.soft_empty_cache()`) inside `try ... finally` immediately after the node executes—guaranteeing 100% clean VRAM before any downstream `KSampler` runs.
> 2. **`"unload_after_workflow"`**: Keeps Qwen4 hot across multiple Qwen4 nodes during the same workflow run, yields if ComfyUI calls `unload_all_models()`, and deterministically unloads Qwen4 + mmproj + PLE + caches the instant the entire ComfyUI workflow completes (success, error, or cancel) via ComfyUI's official V3 `Caching.CacheProvider.on_prompt_end()` hook.
> 3. **`"unload_all_after_workflow"` *(Confirmed)***: Unloads Qwen4 immediately after the node runs (so downstream diffusion samplers like Flux/SDXL/Qwen-Image never collide with Qwen4's VRAM—since ComfyUI's `free_memory()` only evicts tracked ComfyUI models, not external `llama.cpp` allocations), **and** arms `Qwen4WorkflowUnloadProvider.on_prompt_end()` to evict **everything** once the full workflow finishes (any Qwen4 handle + `comfy.model_management.unload_all_models()` + `gc.collect()` + guarded CUDA sync/empty_cache + `comfy.model_management.soft_empty_cache()`), leaving both GPU VRAM and host RAM completely clean after the workflow run.
> 4. **`"keep_in_vram_auto_evict"`**: Keeps Qwen4 resident across workflows and auto-evicts whenever ComfyUI's "Unload Models" button or OOM recovery calls `comfy.model_management.unload_all_models()`.
> 5. **`"keep_in_vram"`**: Keeps Qwen4 resident until explicitly unloaded via `DuffyQwen4UnloadVRAM` or a load-config change.
>
> In addition, `DuffyQwen4UnloadVRAM` provides explicit graph-level teardown with independent toggles for `unload_qwen4` (default `True`), `unload_comfy_models` (default `False`), and `force_gc_and_empty_cache` (default `True`), and `DuffyQwen4VisionPrompt` keeps `unload_comfy_models_first=True` (Advanced) to evict leftover diffusion models before loading Qwen4.

> [!NOTE]
> **Dependency Protection**
> Per PRD Section 7.1 and `comfyui-private-repo-architecture` Rule 2, `requirements.txt` will **not** be modified and `pip install llama-cpp-python` will **never** be executed (preserving the installed `llama_cpp_python-0.4.12+cu130` wheel). All `llama_cpp` imports remain strictly lazy (inside `execute()` / runtime helpers) so startup fault isolation is preserved if a collaborator lacks the wheel.

### Confirmed Decisions

- **End-of-Workflow Full Unload (`unload_all_after_workflow`)**: Confirmed — include `"unload_all_after_workflow"` alongside `"unload_after_run"` and `"unload_after_workflow"` so users can unload both Qwen4 and all downstream ComfyUI diffusion models once the workflow run completes.
- **Live Hardware Smoke Test**: Confirmed (`yes`) — execute the Phase 2 `--live` GPU smoke test against `D:\Easy_Installer\ComfyUI-Easy-Install\ComfyUI\models\LLM\Qwen4-35B-A3B` on the RTX 4060 Ti 16 GB after offline unit tests and `validate_v3_nodes.py` pass.

---

## Architecture Overview

```mermaid
flowchart TD
    subgraph Startup["Extension Startup (__init__.py)"]
        OnLoad["DuffyNodesExtension.on_load()"]
        RegLLM["Register models/LLM in folder_paths"]
        HookUnload["Install idempotent unload_all_models hook"]
        RegProvider["Register Qwen4WorkflowUnloadProvider (on_prompt_end)"]
        OnLoad --> RegLLM
        OnLoad --> HookUnload
        OnLoad --> RegProvider
    end

    subgraph Nodes["ComfyUI V3 Nodes (nodes/)"]
        MainNode["DuffyQwen4VisionPrompt<br/>(Duffy_Qwen4VisionPrompt)"]
        UnloadNode["DuffyQwen4UnloadVRAM<br/>(Duffy_Qwen4UnloadVRAM)"]
    end

    subgraph Core["Modular Backend (utils/qwen4/)"]
        Boot["bootstrap.py<br/>CUDA 13.0 DLL dirs + lazy llama_cpp imports"]
        Disc["discovery.py<br/>Multi-root LLM scan + 3-step PLE shard & mmproj resolver"]
        Pre["presets.py<br/>16GB/8GB VRAM auto-detect + LoadConfig + sampling presets"]
        Vis["vision.py<br/>0-4 IMAGE slots + RGBA/gray safe + in-memory PNG + token guard"]
        Parse["parser.py<br/>Conflict-free Jinja args + 4-case reasoning/response splitter"]
        Run["runtime.py<br/>Thread-safe Qwen4RuntimeManager + streaming interrupt + 2-step OOM ladder"]
    end

    MainNode --> Disc
    MainNode --> Pre
    MainNode --> Vis
    MainNode --> Parse
    MainNode --> Run
    UnloadNode --> Run
    Run --> Boot
    HookUnload -.-> Run
    RegProvider -.-> Run
```

---

## Proposed Changes

### Core Backend Package (`utils/qwen4/`)

All model-specific runtime invariants, hardware math, and I/O helpers are cleanly factored into a dedicated subpackage under `utils/qwen4/` so the V3 node files remain thin, readable, and easy to unit test in isolation.

#### [NEW] [__init__.py](file:///D:/Duffy_Nodes/utils/qwen4/__init__.py)
Package marker exposing key public helpers without importing `llama_cpp` at import time.

#### [NEW] [bootstrap.py](file:///D:/Duffy_Nodes/utils/qwen4/bootstrap.py)
- **`bootstrap_cuda_dlls()`**: Idempotent, lock-guarded Windows DLL search-path bootstrap executed once before any `import llama_cpp`:
  1. Imports `torch` first so PyTorch initializes its bundled CUDA 13.0 runtime.
  2. On `os.name == "nt"` with `os.add_dll_directory`, checks `is_dir()` on `Path(torch.__file__).parent / "lib"`, `site-packages/nvidia/*/bin`, `site-packages/llama_cpp/lib`, and `%CUDA_PATH%/bin`, calling `os.add_dll_directory()` and retaining all returned directory cookies in a module-level `_DLL_COOKIES` list for the process lifetime.
  3. Never gates CUDA availability on `llama_supports_gpu_offload()`.
- **Lazy Guarded Importers**:
  - `import_llama_cpp()` → imports `llama_cpp` after `bootstrap_cuda_dlls()`, raising a clear `RuntimeError` if missing.
  - `import_mtmd_handler()` → resolves `GenericMTMDChatHandler` from `llama_cpp.llama_multimodal` with fallback to `llama_cpp.llama_chat_format`.
  - `import_speculative_types()` → resolves `(SpecConfig, SpeculativeType)` from `llama_cpp.llama_speculative` with fallback to `llama_cpp`.
  - `resolve_ggml_type(llama_cpp_mod, name)` → resolves `f16`/`q8_0`/`q4_0` via `llama_cpp._ggml.GGMLType` (fallback to module attributes / canonical ints `1`/`8`/`2`).
  - `resolve_load_mode_enum(llama_cpp_mod, name)` and `resolve_lazy_mode_enum(llama_cpp_mod, name)` → maps `"none"/"auto"/"mmap"/"dio"` and `"off"/"auto"/"on"` cleanly to `llama_load_mode` / `llama_lazy_mode` enum values with integer fallbacks.
  - `filter_kwargs_for_callable(fn_or_cls, kwargs, logger_tag)` → inspects `inspect.signature` across the full class MRO (when given a class) so `GenericMTMDChatHandler` → `MTMDChatHandler` → `MTMDBaseHandler` kwargs are validated accurately while logging clean notices if an unknown parameter is filtered out.

#### [NEW] [discovery.py](file:///D:/Duffy_Nodes/utils/qwen4/discovery.py)
- **`ensure_llm_folder_registered()`**: Registers `os.path.join(folder_paths.models_dir, "LLM")` under `"LLM"` via `folder_paths.add_model_folder_path("LLM", llm_dir)` (preserving `extra_model_paths.yaml` entries) and ensures `.gguf` is in the folder extension set.
- **Path Sanitization**: `is_safe_relpath(rel_path)` and `resolve_safe_llm_path(rel_path)` reject empty strings, null bytes, drive letters/`:`, leading slashes, and `..` segments, verifying `os.path.commonpath([real_base, real_candidate]) == real_base` across all roots returned by `folder_paths.get_folder_paths("LLM")`.
- **Multi-Root Recursive Scanner (`discover_qwen4_artifacts()`)**: Walks **all** directories returned by `folder_paths.get_folder_paths("LLM")` and partitions `.gguf` files into three clean lists (sorting `Qwen4*` entries first so the Qwen4-35B-A3B checkpoint is the default):
  - `models`: includes standalone `.gguf` and `-00001-of-` primary shards; excludes secondary splits (`-0000[2-9]-of-`, `-000[1-9][0-9]-of-`), `*mmproj*`, `*ngram*`/`*engram*`/`*ple*`, `*imatrix*`, standalone `*mtp*`/`*dflash*` drafts, and anything inside `model_shards/`, `ngram/`, or `engram/` subdirectories.
  - `mmprojs`: `["auto", "disabled"]` + all discovered `*mmproj*.gguf` relative paths.
  - `ple_shards`: `["auto", "none"]` + all discovered `*ngram*`/`*engram*`/`*ple*` `.gguf` relative paths.
- **`resolve_mmproj_path(primary_gguf_path, mmproj_name)`**: When `"auto"`, searches the primary model's directory for `*mmproj*.gguf` prioritizing `BF16` → `F16` → `Q8_0` → `F32`; when `"disabled"`, returns `None`; otherwise resolves safely via `resolve_safe_llm_path`.
- **Deterministic 3-Step PLE Shard Resolution (`resolve_ple_shards(primary_gguf_path, ple_shard_name)`)**:
  1. If `ple_shard_name == "none"`, return `None`.
  2. If `ple_shard_name == "auto"`:
     - **Step 1 (Sibling Split Check)**: If the primary filename matches `-(00001)-of-(0000\d+)\.gguf`, check for an exact sibling `-00002-of-NNNNN.gguf` in the same directory; if found, return `None` so `llama.cpp` resolves native splits without duplicate entries.
     - **Step 2 (External PLE Discovery)**: Search `model_shards/`, `ngram/`, `engram/`, and the primary folder for `.gguf` files matching `ngram`/`engram`/`ple` (case-insensitive, prioritizing `Q8_0` → `BF16` → others), returning `[str(resolved_ple_path)]`.
     - **Step 3 (Pre-Flight Integrity Guard)**: If the primary filename contains `-00001-of-0000[2-9]` and neither sibling nor external PLE shard exists, raise an actionable `FileNotFoundError` before CUDA init explaining how to place the shard in `model_shards/` or create a zero-copy NTFS hardlink (`mklink /H`).
  3. If an explicit `ple_shard_name` is selected, resolve it safely and return `[resolved]`.

#### [NEW] [presets.py](file:///D:/Duffy_Nodes/utils/qwen4/presets.py)
- **VRAM Auto-Detection (`detect_gpu_info()`)**: Uses `comfy.model_management.get_torch_device()` + `get_total_memory()` / `get_free_memory()` (with guarded `torch.cuda.get_device_name(0)` / `get_device_properties(0)` when CUDA is available—no hard-coded `.cuda()` or `"cuda"` literals!).
  - `>= 14.5 GB` total VRAM → `"rtx4060ti_16gb_balanced"`
  - `7.5 GB .. 14.4 GB` total VRAM → `"rtx4060ti_8gb_balanced"`
  - `< 7.5 GB` or CPU-only → CPU-safe fallback (`cpu_moe=True`, `moe_cache_mib=0`, `mmproj_device="cpu"`, `n_ctx=16384`).
- **Hardware Preset Table (`HARDWARE_PRESETS`)**: Exact match to PRD Section 2.4:
  - `rtx4060ti_16gb_balanced`: `n_ctx=65536`, `kv="q8_0"`, `fa=True`, `mmproj_device="gpu"`, `offload="static_n_cpu_moe"`, `n_cpu_moe=6`, `n_batch=2048`, `n_ubatch=512`, `load_mode="none"`, `lazy_mode="off"`, `ctx_checkpoints=0`, `enable_mtp=False`
  - `rtx4060ti_16gb_all_gpu_32k`: `n_ctx=32768`, `kv="q8_0"`, `fa=True`, `mmproj_device="cpu"`, `offload="static_n_cpu_moe"`, `n_cpu_moe=0`, `n_batch=2048`, `n_ubatch=512`, `load_mode="none"`, `lazy_mode="off"`, `ctx_checkpoints=0`, `enable_mtp=False`
  - `rtx4060ti_16gb_long_128k`: `n_ctx=131072`, `kv="q8_0"`, `fa=True`, `mmproj_device="gpu"`, `offload="static_n_cpu_moe"`, `n_cpu_moe=10`, `n_batch=2048`, `n_ubatch=512`, `load_mode="none"`, `lazy_mode="off"`, `ctx_checkpoints=0`, `enable_mtp=False`
  - `rtx4060ti_8gb_balanced`: `n_ctx=32768`, `kv="q8_0"`, `fa=True`, `mmproj_device="cpu"`, `offload="dynamic_moe_cache"`, `cpu_moe=True`, `moe_cache_mib=3328`, `moe_cache_cpu_share=0.0`, `n_batch=1024`, `n_ubatch=512`, `load_mode="none"`, `lazy_mode="off"`, `ctx_checkpoints=0`, `enable_mtp=False`
  - `rtx4060ti_8gb_fast_vision`: `n_ctx=32768`, `kv="q8_0"`, `fa=True`, `mmproj_device="gpu"`, `offload="dynamic_moe_cache"`, `cpu_moe=True`, `moe_cache_mib=2048`, `moe_cache_cpu_share=0.0`, `n_batch=1024`, `n_ubatch=512`, `load_mode="none"`, `lazy_mode="off"`, `ctx_checkpoints=0`, `enable_mtp=False`
  - `rtx4060ti_8gb_static_64k`: `n_ctx=65536`, `kv="q4_0"`, `fa=True`, `mmproj_device="cpu"`, `offload="static_n_cpu_moe"`, `n_cpu_moe=28`, `n_batch=1024`, `n_ubatch=512`, `load_mode="none"`, `lazy_mode="off"`, `ctx_checkpoints=0`, `enable_mtp=False`
  - `manual`: uses user Advanced widgets directly.
- **Immutable `LoadConfig` Dataclass**:
  - Stores resolved load-time parameters only (paths, `n_ctx`, `n_gpu_layers`, `offload_strategy`, `cpu_moe`, `n_cpu_moe`, `moe_cache_bytes = int(moe_cache_mib) * 1024 * 1024`, `moe_cache_cpu_share`, `kv_cache_type`, `flash_attn`, `mmproj_device`, `image_min_tokens`, `image_max_tokens`, `n_batch`, `n_ubatch`, `n_threads`, `load_mode`, `lazy_mode`, `ctx_checkpoints`, `enable_mtp`, `mtp_draft_n_max`).
  - Default `n_threads=0` resolves internally to `max(4, (os.cpu_count() or 8) // 2)` (physical core estimate).
  - Enforces Flash Attention safety guard (if `flash_attn=False` and `kv_cache_type != "f16"`, logs warning and falls back `type_v` to `f16` or warns clearly).
  - Exposes deterministic `.config_hash()` (SHA-256 over load-time parameters + file `mtime_ns`/`size` signatures) so prompt/image/seed/sampling/`reasoning_effort` mutations reuse the live handle with zero reload.
- **Mode-Aware Sampling Resolver (`resolve_sampling_params(...)`)**: Implements all 6 sampling presets from PRD Section 5.2 (`auto_by_thinking`, `thinking_official`, `non_thinking_official`, `precise_reverse_eng`, `anti_loop_low_quant`, `custom`).

#### [NEW] [vision.py](file:///D:/Duffy_Nodes/utils/qwen4/vision.py)
- **`collect_images(image_1, image_2, image_3, image_4, batch_image_policy)`**:
  - Collects non-`None` tensors in strict slot order 1→4.
  - Handles 3D `[H, W, C]` and 4D `[B, H, W, C]` tensors.
  - Applies `batch_image_policy`: `"first_frame_only"` takes `tensor[0]` (logging if `B > 1`); `"expand_up_to_4_slots"` unpacks frames sequentially up to a hard cap of 4 total images (logging warning if surplus truncated).
- **`tensor_to_png_data_uri(frame_tensor)`**:
  - `detach().cpu()`, `torch.nan_to_num(..., nan=0.0, posinf=1.0, neginf=0.0)`, clamp `[0.0, 1.0]`, convert to `uint8`.
  - Promotes `C == 1` grayscale to 3-channel RGB; handles `C == 4` RGBA by compositing alpha onto a neutral gray `(128, 128, 128)` background via PIL `alpha_composite` before converting to RGB.
  - Encodes in memory via `io.BytesIO()` lossless PNG → `data:image/png;base64,...` (zero temp files).
  - Returns `(data_uri, width, height)`.
- **`build_multimodal_messages(...)` & `compute_safe_max_tokens(...)`**:
  - When 0 images: emits clean text-only messages (`[{"role": "system", ...}, {"role": "user", "content": effective_user_prompt}]`).
  - When 1–4 images: builds OpenAI content list; prepends `{"type": "text", "text": f"[Image {idx}]"}` before each `image_url` block ONLY when `2 <= len(images) <= 4` and `label_multiple_images=True`; appends `{"type": "text", "text": effective_user_prompt}` (injecting `"Analyze the provided image(s) according to your system instructions."` when `user_prompt` is blank and images are attached).
  - Estimates vision tokens as `sum(min(ceil(W / 32) * ceil(H / 32), image_max_tokens))` plus approximate text tokens; if `estimated_prompt + max_tokens > n_ctx`, logs a warning and clamps `max_tokens` to the safe remainder (minimum 64).

#### [NEW] [parser.py](file:///D:/Duffy_Nodes/utils/qwen4/parser.py)
- **`build_template_args(reasoning_effort)`**:
  - Validates `reasoning_effort` strictly against `("off", "low", "high", "xhigh")` (raises `ValueError` on invalid strings like `"medium"`/`"none"`).
  - Returns conflict-free `{"reasoning_effort": effort, "enable_thinking": (effort != "off"), "preserve_thinking": False}`.
- **`parse_qwen4_output(content, reasoning_content, reasoning_effort, finish_reason)`**:
  - Implements the exact 4 ordered rules from PRD Section 5.3:
    1. **Native Structured Split**: If `reasoning_content.strip()` is non-empty, return `(content.strip(), reasoning_content.strip(), False)`.
    2. **Leading `<think>...</think>` Block**: If `content.lstrip()` starts with `<think>`, split on the **first** `</think>` only (preserving any literal `</think>` quoted later in the response); if unclosed `<think>` with no `</think>`, treat as truncated in thinking.
    3. **Prefilled-Open Stream (`...</think>`)**: If `reasoning_effort != "off"` and `</think>` appears in `content`, split on the **first** `</think>` only: prefix → `reasoning`, trimmed suffix → `response`.
    4. **Truncation Recovery**: If `reasoning_effort != "off"` and `finish_reason == "length"` without closing `</think>`, return `("", content.strip(), True)` (`truncated_in_thinking=True`) and log a console warning so unfinished reasoning never pollutes downstream CLIP/T5 encoders.

#### [NEW] [runtime.py](file:///D:/Duffy_Nodes/utils/qwen4/runtime.py)
- **Thread-Safe `Qwen4RuntimeManager` Singleton**:
  - Guarded by `threading.RLock()`.
  - Holds `_llm`, `_chat_handler`, `_config_hash`, `_load_config`, `_auto_evict_enabled`, `_unload_on_workflow_end`, `_unload_all_comfy_on_workflow_end`, `_fallback_notes`.
- **Pre-Load ComfyUI Eviction**: When loading cold or reloading on config-hash change and `unload_comfy_models_first=True`, invokes `comfy.model_management.unload_all_models()`, `gc.collect()`, guarded `torch.cuda.empty_cache()`, and `comfy.model_management.soft_empty_cache()`.
- **Model & Handler Initialization (`_load_locked`)**:
  - Calls `bootstrap_cuda_dlls()` and lazily imports `llama_cpp`, `GenericMTMDChatHandler`, `SpecConfig`, `SpeculativeType`.
  - When `mmproj_path` is resolved: constructs `GenericMTMDChatHandler(mmproj_path=str(mmproj_path), chat_format=None, use_gpu=(cfg.mmproj_device == "gpu"), flash_attn=cfg.flash_attn, image_min_tokens=cfg.image_min_tokens, image_max_tokens=cfg.image_max_tokens, extra_template_arguments=template_args, verbose=verbose_native_logs)` filtered safely through MRO-aware `filter_kwargs_for_callable`.
  - When `mmproj_path` is `None` (`mmproj_name == "disabled"`): sets `chat_handler=None` and binds a lightweight post-load Jinja2 wrapper that forwards `extra_template_arguments` (`reasoning_effort`, `enable_thinking`, `preserve_thinking`) into `Jinja2ChatFormatter` so text-only mode without mmproj also obeys all 4 `reasoning_effort` levels without Jinja errors.
  - Builds `Llama(...)` kwargs filtered through `inspect.signature`:
    - `model_path=str(cfg.model_path)`
    - `model_shards=list(cfg.ple_shards)` (omitted when `None`)
    - `chat_handler=handler` (omitted when `None`)
    - `n_gpu_layers=-1` (or `0` in CPU-only fallback)
    - Offload strategy mapping:
      - `static_n_cpu_moe`: `cpu_moe=False, n_cpu_moe=cfg.n_cpu_moe`
      - `dynamic_moe_cache`: `cpu_moe=True, moe_cache_size=cfg.moe_cache_bytes, moe_cache_cpu_share=cfg.moe_cache_cpu_share`
      - `hybrid_both`: `cpu_moe=False, n_cpu_moe=cfg.n_cpu_moe, moe_cache_size=cfg.moe_cache_bytes, moe_cache_cpu_share=cfg.moe_cache_cpu_share`
    - `n_ctx=cfg.n_ctx`, `n_seq_max=1`, `n_batch=cfg.n_batch`, `n_ubatch=cfg.n_ubatch`
    - `flash_attn_type=1 if cfg.flash_attn else 0` (mapped via `llama_flash_attn_type` if available)
    - `type_k`, `type_v` via `resolve_ggml_type`
    - `load_mode`, `lazy_mode` via `resolve_load_mode_enum` / `resolve_lazy_mode_enum`
    - `ctx_checkpoints=cfg.ctx_checkpoints`, `n_threads=cfg.n_threads` (and `n_threads_batch=None` for auto)
    - Optional MTP (`enable_mtp=True` only): `load_mtp=True, speculative=SpecConfig(spec_type=SpeculativeType.DRAFT_MTP, draft_model_path=None, draft_n_max=cfg.mtp_draft_n_max)`
    - `verbose=verbose_native_logs`
  - **Runtime Error Context**: If `Llama(...)` fails on split-shard loading, surfaces the exact native error plus an actionable `mklink /H` hardlink fallback hint.
  - **2-Step Automatic OOM Recovery Ladder** (when `hardware_preset == "auto"`):
    1. If `cfg.mmproj_device == "gpu"`, demote to `"cpu"` (~1.32 GiB freed), close any partial handles, flush cache, and retry once.
    2. If allocation still fails, increase `n_cpu_moe` by `+6` (capped at 40) in static mode or reduce `moe_cache_mib` by `1024` MiB (floored at 0) in dynamic mode, record fallback note in console logs and telemetry, and retry once.
- **Zero-Reload Template Sync & Streaming Interruptible Generation (`generate(...)`)**:
  - Updates `chat_handler.extra_template_arguments` under lock before each turn.
  - Maps `presence_penalty` vs `present_penalty` via `inspect.signature(llm.create_chat_completion)`.
  - Forwards `reasoning_budget` and `reasoning_budget_message` when `reasoning_effort != "off"` and `reasoning_budget > 0` (and `reasoning_budget=0` when `reasoning_effort == "off"`).
  - Executes `llm.create_chat_completion(..., stream=True)`, calling `comfy.model_management.throw_exception_if_processing_interrupted()` on every streamed chunk, accumulating `delta.get("reasoning_content")`, `delta.get("content")`, `finish_reason`, and `usage` / `llama_perf_context` timings (`prefill_tok_s`, `decode_tok_s`).
  - Handles `memory_mode` in `try ... finally`:
    - `"unload_after_run"` → calls `unload()` unconditionally in `finally:`.
    - `"unload_after_workflow"` → sets `_unload_on_workflow_end = True`, `_unload_all_comfy_on_workflow_end = False`, and `_auto_evict_enabled = True` so `Qwen4WorkflowUnloadProvider.on_prompt_end()` unloads Qwen4 cleanly when the workflow ends (and OOM/Unload Models can still evict early).
    - `"unload_all_after_workflow"` → calls `unload()` unconditionally in `finally:` (so downstream diffusion samplers get 100% clean VRAM during the workflow) **and** arms `_unload_on_workflow_end = True`, `_unload_all_comfy_on_workflow_end = True` so `Qwen4WorkflowUnloadProvider.on_prompt_end()` unloads any remaining Qwen4 handle plus calls `comfy.model_management.unload_all_models()`, `gc.collect()`, guarded CUDA sync/empty_cache, and `soft_empty_cache()` once the entire workflow completes.
    - `"keep_in_vram_auto_evict"` → sets `_auto_evict_enabled = True`, `_unload_on_workflow_end = False`, `_unload_all_comfy_on_workflow_end = False`.
    - `"keep_in_vram"` → sets `_auto_evict_enabled = False`, `_unload_on_workflow_end = False`, `_unload_all_comfy_on_workflow_end = False`.
- **Deterministic Teardown (`unload()`)**:
  1. `chat_handler.close()` (if callable)
  2. `llm.close()` (if callable)
  3. Clear references (`_chat_handler = None`, `_llm = None`, `_config_hash = None`, `_load_config = None`)
  4. `gc.collect()`
  5. If `torch.cuda.is_available()`: `torch.cuda.synchronize()` + `torch.cuda.empty_cache()`
  6. `comfy.model_management.soft_empty_cache()`
  - Returns freed VRAM delta in MiB for `DuffyQwen4UnloadVRAM` status reporting.
- **Lifecycle Hooks**:
  - `install_comfy_unload_hook()`: Wraps `comfy.model_management.unload_all_models` idempotently once (guarded by `_qwen4_hook_installed`) so ComfyUI's "Unload Models" button / OOM recovery calls `Qwen4RuntimeManager.unload_if_auto_evict()` before delegating to the original function (never touching PyTorch tensors directly).
  - `Qwen4WorkflowUnloadProvider(Caching.CacheProvider)`: Minimal V3 cache provider (`should_cache -> False`, `on_lookup -> None`, `on_store -> None`, `on_prompt_end(prompt_id)` → calls `Qwen4RuntimeManager.handle_workflow_end()`, which unloads Qwen4 when `_unload_on_workflow_end` is armed and additionally calls `comfy.model_management.unload_all_models()` + full GC/cache flush when `_unload_all_comfy_on_workflow_end` is armed, resetting both one-shot flags).

---

### ComfyUI V3 Node Definitions (`nodes/`)

#### [NEW] [qwen4_vision_prompt.py](file:///D:/Duffy_Nodes/nodes/qwen4_vision_prompt.py)
- **`DuffyQwen4VisionPrompt(io.ComfyNode)`**:
  - `node_id="Duffy_Qwen4VisionPrompt"`
  - `display_name="Qwen4 35B-A3B Vision & Prompt (GGUF)"`
  - `category="Duffy/LLM"`
  - **Visible Inputs** (matching PRD Section 3.3, all with `display_name` and `tooltip`):
    - `model_name`, `hardware_preset`, `memory_mode` (default `"unload_after_run"`, options: `["unload_after_run", "unload_after_workflow", "unload_all_after_workflow", "keep_in_vram_auto_evict", "keep_in_vram"]`), `reasoning_effort` (default `"high"`, options `["off", "low", "high", "xhigh"]`), `n_ctx` (default `0`), `max_tokens` (default `4096`), `system_prompt` (multiline, socketable), `user_prompt` (multiline, socketable), `seed` (`control_after_generate=io.ControlAfterGenerate.randomize`), plus optional `image_1`, `image_2`, `image_3`, `image_4`.
  - **Advanced Inputs (`advanced=True`)** (matching PRD Section 3.3 table completely):
    - Artifacts: `mmproj_name`, `ple_shard_name`
    - Vision: `mmproj_device`, `image_max_tokens` (1536), `image_min_tokens` (256), `batch_image_policy`, `label_multiple_images`
    - Thinking: `reasoning_budget` (2048)
    - Sampling: `sampling_preset` (`"auto_by_thinking"`), `temperature`, `top_p`, `top_k`, `min_p`, `presence_penalty`, `repeat_penalty`
    - Hardware: `offload_strategy`, `n_cpu_moe` (6), `moe_cache_mib` (0), `moe_cache_cpu_share` (0.0), `kv_cache_type`, `flash_attn` (True), `n_batch` (0), `n_ubatch` (0), `n_threads` (0), `load_mode`, `lazy_mode`, `ctx_checkpoints` (0)
    - Speculative: `enable_mtp` (False), `mtp_draft_n_max` (1, tooltip warns on `>= 2`)
    - Lifecycle & Diagnostics: `unload_comfy_models_first` (True), `verbose_native_logs` (False)
  - **Outputs** (3 ports, all with `display_name` and `tooltip`):
    - `response` (`io.String.Output`)
    - `reasoning` (`io.String.Output`)
    - `telemetry` (`io.String.Output` — JSON string containing `resolved_preset`, `gpu_name`, `vram_total_mib`, `vram_free_before_mib`, `vram_peak_mib`, `images_count`, `prompt_tokens`, `reasoning_tokens`, `completion_tokens`, `prefill_tok_s`, `decode_tok_s`, `load_time_s`, `gen_time_s`, `truncated_in_thinking`, `mtp_active`, `fallback_notes`)
  - **`validate_inputs`**: Checks path safety for `model_name`/`mmproj_name`/`ple_shard_name`, `image_max_tokens >= image_min_tokens`, and valid `reasoning_effort`.
  - **`fingerprint_inputs`**: Returns deterministic SHA-256 hex digest over all scalar widgets, model/mmproj/PLE file `(mtime_ns, size)`, and sampled tensor bytes for `image_1..image_4` (never returns `bool`).

#### [NEW] [qwen4_unload_vram.py](file:///D:/Duffy_Nodes/nodes/qwen4_unload_vram.py)
- **`DuffyQwen4UnloadVRAM(io.ComfyNode)`**:
  - `node_id="Duffy_Qwen4UnloadVRAM"`
  - `display_name="Qwen4 Unload VRAM"`
  - `category="Duffy/LLM"`
  - `not_idempotent=True`
  - **Inputs**:
    - `passthrough`: `io.AnyType.Input("passthrough", display_name="Passthrough", tooltip="Any-type input anchoring graph execution order before downstream samplers.")`
    - `unload_qwen4`: `io.Boolean.Input("unload_qwen4", default=True, ...)`
    - `unload_comfy_models`: `io.Boolean.Input("unload_comfy_models", default=False, ...)`
    - `force_gc_and_empty_cache`: `io.Boolean.Input("force_gc_and_empty_cache", default=True, ...)`
  - **Outputs**:
    - `passthrough`: `io.AnyType.Output("passthrough", display_name="Passthrough", ...)`
    - `status`: `io.String.Output("status", display_name="Status", ...)` (reports freed VRAM in MiB)
  - **`fingerprint_inputs`**: Always returns `float("nan")` so ComfyUI never skips the unload node on cached replays.

---

### Extension Registration & Startup Wiring

#### [MODIFY] [nodes/__init__.py](file:///D:/Duffy_Nodes/nodes/__init__.py)
- Import `DuffyQwen4VisionPrompt` from `.qwen4_vision_prompt` and `DuffyQwen4UnloadVRAM` from `.qwen4_unload_vram`.
- Append both classes to `NODE_LIST` under `# LLM nodes`.

#### [MODIFY] [__init__.py](file:///D:/Duffy_Nodes/__init__.py)
- Inside `DuffyNodesExtension.on_load()`:
  - Call `ensure_llm_folder_registered()` from `.utils.qwen4.discovery`.
  - Call `install_comfy_unload_hook()` and `register_workflow_unload_provider()` from `.utils.qwen4.runtime` (pure Python, zero `llama_cpp` import at startup, wrapped in safe `try/except` so startup is never disrupted).

---

## Verification Plan

### Automated Tests

#### [NEW] [test_qwen4_vision_prompt.py](file:///D:/Duffy_Nodes/tests/test_qwen4_vision_prompt.py)
Follows the repository test pattern (`tests/test_qwen38_vlm_prompt_generator.py`) with two execution tiers:

1. **Phase 1 — Offline Unit Tests** (default mode, mocked `llama_cpp`, zero GPU weights required):
   ```powershell
   & "D:\Easy_Installer\ComfyUI-Easy-Install\python_embeded\python.exe" tests/test_qwen4_vision_prompt.py
   ```
   Covers:
   - **V3 Schema & Port Contracts**: Verifies `Duffy_Qwen4VisionPrompt` and `Duffy_Qwen4UnloadVRAM` node IDs, categories, `display_name`/`tooltip` on every input/output, `advanced=True` flags, `io.ControlAfterGenerate`, `io.AnyType`, and `fingerprint_inputs` non-bool returns.
   - **Artifact Discovery & 3-Step Split Resolution**: Mock directory replicating `model_structure.png` (`Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf`, `mmproj-Qwen4-35B-A3B-BF16.gguf`, `model_shards/Qwen4-35B-A3B-ngram-Q8_0.gguf`):
     - Asserts `model_name` lists primary shard once and excludes `mmproj`, `model_shards/*`, `-00002-of-*`, `imatrix`.
     - Asserts `mmproj_name="auto"` resolves BF16 mmproj and `ple_shard_name="auto"` resolves `model_shards/Qwen4-35B-A3B-ngram-Q8_0.gguf`.
     - Asserts `model_shards` is omitted when a sibling `-00002-of-00002.gguf` exists.
     - Asserts `FileNotFoundError` with `mklink /H` hint when neither sibling nor external PLE exists.
     - Asserts path traversal (`../`, absolute paths, drive letters) is rejected in `validate_inputs` and `resolve_safe_llm_path`.
   - **VRAM Auto-Detection & Byte Conversion**:
     - 16 GiB → `rtx4060ti_16gb_balanced` (`n_cpu_moe=6`, `mmproj_device="gpu"`, `n_ctx=65536`, `load_mode="none"`, `lazy_mode="off"`, `ctx_checkpoints=0`).
     - 8 GiB → `rtx4060ti_8gb_balanced` (`cpu_moe=True`, `moe_cache_size == 3328 * 1024 * 1024`, `moe_cache_cpu_share == 0.0`, `mmproj_device="cpu"`, `n_ctx=32768`).
   - **Jinja Safety & Mode-Aware Sampling**:
     - All 4 `reasoning_effort` values emit conflict-free `enable_thinking`, `reasoning_effort`, `preserve_thinking=False`; invalid values (`"medium"`, `"none"`) raise `ValueError`.
     - `auto_by_thinking` switches between `1.0 / 0.95 / 0.0` (thinking on) and `0.7 / 0.80 / 1.5` (thinking off).
   - **Vision Tensor Pipeline**:
     - 0, 1, and 4 optional `IMAGE` slots, plus `C=4` RGBA, `C=1` grayscale, NaN clamping, and batched `B=3` tensors under both `first_frame_only` and `expand_up_to_4_slots`.
     - Valid `data:image/png;base64,...` URIs, zero temp files created, `[Image 1]`..`[Image 4]` markers emitted only for 2–4 images, and `max_tokens` context-headroom clamping.
   - **4-Case Output Parser**:
     - Native `reasoning_content`, leading `<think>...</think>`, prefilled-open `thought...</think>final`, literal `</think>` appearing later inside the final answer (not falsely split), and `finish_reason="length"` truncation (`response == ""`, `truncated_in_thinking == True`).
   - **Lifecycle, Cache Reuse, Unload Modes, OOM Ladder & Teardown Order**:
     - Prompt or `reasoning_effort` changes reuse the cached `Llama` handle (`load_count == 1`).
     - `n_ctx` changes trigger clean reload (`close_count == 1`, `load_count == 2`).
     - `memory_mode="unload_after_run"` calls `chat_handler.close()` strictly before `llm.close()` even when generation raises or is interrupted.
     - `memory_mode="unload_after_workflow"` stays loaded across two calls within a workflow, then unloads Qwen4 cleanly when `Qwen4WorkflowUnloadProvider.on_prompt_end()` fires.
     - `memory_mode="unload_all_after_workflow"` unloads Qwen4 immediately after the node runs AND triggers `comfy.model_management.unload_all_models()` + GC/cache flush when `Qwen4WorkflowUnloadProvider.on_prompt_end()` fires (resetting the one-shot flag afterward).
     - `memory_mode="keep_in_vram_auto_evict"` unloads when the hooked `comfy.model_management.unload_all_models()` runs.
     - `DuffyQwen4UnloadVRAM` returns `passthrough` untouched, frees cached Qwen4, and returns `float("nan")` from `fingerprint_inputs`.
     - 2-step OOM recovery ladder demotes `mmproj_device` GPU→CPU first, then adjusts `n_cpu_moe` / `moe_cache_mib`.

2. **Mandatory Static Acceptance Gate**:
   ```powershell
   .\.venv\Scripts\python.exe .agents/skills/comfyui-private-repo-architecture/scripts/validate_v3_nodes.py __init__.py nodes/__init__.py nodes/qwen4_vision_prompt.py nodes/qwen4_unload_vram.py utils/qwen4
   ```
   Must exit `0` with `0 error(s), 0 warning(s)`.

3. **Phase 2 — Real-Hardware Smoke Test** (`--live`, confirmed):
   ```powershell
   & "D:\Easy_Installer\ComfyUI-Easy-Install\python_embeded\python.exe" tests/test_qwen4_vision_prompt.py --live
   ```
   Exercises:
   - CUDA 13.0 bootstrap + split load of `Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf` + `model_shards/Qwen4-35B-A3B-ngram-Q8_0.gguf` + `mmproj-Qwen4-35B-A3B-BF16.gguf` (positive VRAM delta > 2 GiB).
   - Text-only dual-mode (`reasoning_effort="high"` → `"off"`) with zero model reload between turns.
   - Synthetic 1024×1024 1-image and 4-image reverse-engineering runs verifying descriptions and valid `prefill_tok_s` / `decode_tok_s` telemetry.
   - `memory_mode="unload_after_run"` verifying `torch.cuda.mem_get_info()` returns within `<= 256 MiB` of pre-load baseline.

### Manual Verification

1. Launch ComfyUI from `D:\Easy_Installer\ComfyUI-Easy-Install` and confirm zero startup tracebacks or import errors in the console.
2. Search for **Qwen4** in the node menu under **Duffy / LLM** and confirm both **Qwen4 35B-A3B Vision & Prompt (GGUF)** and **Qwen4 Unload VRAM** appear, with `model_name` pre-populated with `Qwen4-35B-A3B/Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf`.
3. Run a workflow connecting 1–4 images + `DuffyVisionLLMSystemPromptSelector` → `DuffyQwen4VisionPrompt` (`memory_mode="unload_after_run"` or `"unload_all_after_workflow"`) → downstream diffusion sampler (e.g., Flux / Qwen-Image `KSampler`) and verify clean prompt handoff and full VRAM availability for sampling.
