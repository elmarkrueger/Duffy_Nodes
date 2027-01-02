r"""
Unit & Live Hardware Test Suite for DuffyQwen4VisionPrompt & DuffyQwen4UnloadVRAM.

Usage:
    # Phase 1: Offline unit tests (mocked llama_cpp, no GPU weights needed)
    & "D:\Easy_Installer\ComfyUI-Easy-Install\python_embeded\python.exe" tests/test_qwen4_vision_prompt.py

    # Phase 2: Real-hardware RTX 4060 Ti smoke test against local Qwen4-35B-A3B artifacts
    & "D:\Easy_Installer\ComfyUI-Easy-Install\python_embeded\python.exe" tests/test_qwen4_vision_prompt.py --live
"""

from __future__ import annotations

import argparse
import base64
import io as std_io
import json
import math
import os
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import torch
from PIL import Image, ImageDraw

COMFY_ROOT = r"D:\Easy_Installer\ComfyUI-Easy-Install\ComfyUI"
if os.path.isdir(COMFY_ROOT) and COMFY_ROOT not in sys.path:
    sys.path.insert(0, COMFY_ROOT)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO_PARENT = os.path.dirname(REPO_ROOT)
if REPO_PARENT not in sys.path:
    sys.path.insert(0, REPO_PARENT)

import importlib.util  # noqa: E402

import comfy.model_management  # noqa: E402
from comfy_api.latest import io  # noqa: E402

# Register lightweight package stubs so relative imports (..utils.qwen4) resolve cleanly
# without triggering unrelated node imports from nodes/__init__.py (which require PromptServer.instance).
def _ensure_pkg_stub(pkg_name: str, pkg_dir: str) -> None:
    if pkg_name not in sys.modules:
        mod = types.ModuleType(pkg_name)
        mod.__path__ = [pkg_dir]  # type: ignore[attr-defined]
        sys.modules[pkg_name] = mod

_ensure_pkg_stub("Duffy_Nodes", REPO_ROOT)
_ensure_pkg_stub("Duffy_Nodes.nodes", os.path.join(REPO_ROOT, "nodes"))
_ensure_pkg_stub("Duffy_Nodes.utils", os.path.join(REPO_ROOT, "utils"))

from Duffy_Nodes.nodes.qwen4_unload_vram import DuffyQwen4UnloadVRAM  # noqa: E402
from Duffy_Nodes.nodes.qwen4_vision_prompt import DuffyQwen4VisionPrompt  # noqa: E402
from Duffy_Nodes.utils.qwen4 import (  # noqa: E402
    AUTO_OPTION,
    DISABLED_OPTION,
    NONE_OPTION,
    GPUInfo,
    Qwen4RuntimeManager,
    build_multimodal_messages,
    build_template_args,
    collect_images,
    compute_safe_max_tokens,
    discover_qwen4_artifacts,
    install_comfy_unload_hook,
    is_safe_relpath,
    parse_qwen4_output,
    resolve_load_config,
    resolve_mmproj_path,
    resolve_ple_shards,
    resolve_safe_llm_path,
    resolve_sampling_params,
    select_auto_preset,
    tensor_to_png_data_uri,
)
from Duffy_Nodes.utils.qwen4.runtime import (  # noqa: E402
    Qwen4WorkflowUnloadProvider,
    _preserve_qwen4_think_tokens,
)


# ---------------------------------------------------------------------------
# Phase 1: Offline Unit Tests
# ---------------------------------------------------------------------------


def test_schema_and_port_contracts():
    """Verify V3 schema IDs, categories, tooltips, display_names, advanced flags, and fingerprints."""
    schema = DuffyQwen4VisionPrompt.define_schema()
    assert schema.node_id == "Duffy_Qwen4VisionPrompt"
    assert schema.display_name == "Qwen4 35B-A3B Vision & Prompt (GGUF)"
    assert schema.category == "Duffy/LLM"

    visible_expected = [
        "model_name",
        "hardware_preset",
        "memory_mode",
        "reasoning_effort",
        "n_ctx",
        "max_tokens",
        "system_prompt",
        "user_prompt",
        "seed",
        "image_1",
        "image_2",
        "image_3",
        "image_4",
    ]
    advanced_expected = [
        "mmproj_name",
        "ple_shard_name",
        "mmproj_device",
        "image_max_tokens",
        "image_min_tokens",
        "batch_image_policy",
        "label_multiple_images",
        "reasoning_budget",
        "sampling_preset",
        "temperature",
        "top_p",
        "top_k",
        "min_p",
        "presence_penalty",
        "repeat_penalty",
        "offload_strategy",
        "n_cpu_moe",
        "moe_cache_mib",
        "moe_cache_cpu_share",
        "kv_cache_type",
        "flash_attn",
        "n_batch",
        "n_ubatch",
        "n_threads",
        "load_mode",
        "lazy_mode",
        "ctx_checkpoints",
        "enable_mtp",
        "mtp_draft_n_max",
        "unload_comfy_models_first",
        "verbose_native_logs",
    ]

    actual_ids = [inp.id for inp in schema.inputs]
    assert actual_ids == visible_expected + advanced_expected, f"Input mismatch: {actual_ids}"

    by_id = {inp.id: inp for inp in schema.inputs}
    for inp in schema.inputs:
        assert getattr(inp, "display_name", None), f"Input '{inp.id}' missing display_name"
        assert getattr(inp, "tooltip", None), f"Input '{inp.id}' missing tooltip"

    for vid in visible_expected:
        assert not getattr(by_id[vid], "advanced", False), f"Visible input '{vid}' must not be advanced"
    for aid in advanced_expected:
        assert getattr(by_id[aid], "advanced", False) is True, f"Advanced input '{aid}' must set advanced=True"

    assert by_id["memory_mode"].default == "unload_after_run"
    assert by_id["memory_mode"].options == [
        "unload_after_run",
        "unload_after_workflow",
        "unload_all_after_workflow",
        "keep_in_vram_auto_evict",
        "keep_in_vram",
    ]
    assert by_id["reasoning_effort"].options == ["off", "low", "high", "xhigh"]
    assert by_id["reasoning_effort"].default == "high"
    assert by_id["seed"].control_after_generate == io.ControlAfterGenerate.randomize
    for slot in ("image_1", "image_2", "image_3", "image_4"):
        assert getattr(by_id[slot], "optional", False) is True

    assert [out.id for out in schema.outputs] == ["response", "reasoning", "telemetry"]
    for out in schema.outputs:
        assert getattr(out, "display_name", None), f"Output '{out.id}' missing display_name"
        assert getattr(out, "tooltip", None), f"Output '{out.id}' missing tooltip"

    # Companion unload node schema
    u_schema = DuffyQwen4UnloadVRAM.define_schema()
    assert u_schema.node_id == "Duffy_Qwen4UnloadVRAM"
    assert u_schema.display_name == "Qwen4 Unload VRAM"
    assert u_schema.category == "Duffy/LLM"
    assert u_schema.not_idempotent is True
    assert [inp.id for inp in u_schema.inputs] == [
        "passthrough",
        "unload_qwen4",
        "unload_comfy_models",
        "force_gc_and_empty_cache",
    ]
    assert [out.id for out in u_schema.outputs] == ["passthrough", "status"]
    for port in list(u_schema.inputs) + list(u_schema.outputs):
        assert getattr(port, "display_name", None)
        assert getattr(port, "tooltip", None)

    fp_unload = DuffyQwen4UnloadVRAM.fingerprint_inputs(passthrough="x")
    assert isinstance(fp_unload, float) and math.isnan(fp_unload), "Unload fingerprint must be NaN"

    fp_main = DuffyQwen4VisionPrompt.fingerprint_inputs(
        model_name=by_id["model_name"].default,
        hardware_preset="auto",
        memory_mode="unload_after_run",
        reasoning_effort="high",
        n_ctx=0,
        max_tokens=4096,
        system_prompt="sys",
        user_prompt="usr",
        seed=42,
    )
    assert isinstance(fp_main, str) and len(fp_main) == 64

    print("[PASS] test_schema_and_port_contracts")


def test_artifact_discovery_and_3step_split_resolution():
    """Verify multi-root discovery, 3-step PLE shard resolution, sibling handling, and traversal blocking."""
    with tempfile.TemporaryDirectory() as tmp:
        llm_root = Path(tmp)
        qwen_dir = llm_root / "Qwen4-35B-A3B"
        shards_dir = qwen_dir / "model_shards"
        shards_dir.mkdir(parents=True)

        primary = qwen_dir / "Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf"
        mmproj_bf16 = qwen_dir / "mmproj-Qwen4-35B-A3B-BF16.gguf"
        mmproj_q8 = qwen_dir / "mmproj-Qwen4-35B-A3B-Q8_0.gguf"
        ple_q8 = shards_dir / "Qwen4-35B-A3B-ngram-Q8_0.gguf"
        imatrix = qwen_dir / "Qwen4-imatrix.gguf"
        draft = qwen_dir / "Qwen4-mtp-draft.gguf"

        other_dir = llm_root / "OtherModel"
        other_dir.mkdir()
        other_p1 = other_dir / "Other-00001-of-00002.gguf"
        other_p2 = other_dir / "Other-00002-of-00002.gguf"

        for f in (primary, mmproj_bf16, mmproj_q8, ple_q8, imatrix, draft, other_p1, other_p2):
            f.write_bytes(b"GGUF")

        models, mmprojs, ple_shards = discover_qwen4_artifacts(roots=[str(llm_root)])

        expected_primary_rel = "Qwen4-35B-A3B/Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf"
        assert models[0] == expected_primary_rel, f"Expected Qwen4 first, got {models}"
        assert models.count(expected_primary_rel) == 1
        assert "OtherModel/Other-00001-of-00002.gguf" in models
        assert all("00002-of-" not in m for m in models)
        assert all("mmproj" not in m.lower() for m in models)
        assert all("model_shards" not in m.lower() for m in models)
        assert all("imatrix" not in m.lower() for m in models)
        assert all("mtp" not in m.lower() for m in models)

        assert mmprojs[:2] == [AUTO_OPTION, DISABLED_OPTION]
        assert "Qwen4-35B-A3B/mmproj-Qwen4-35B-A3B-BF16.gguf" in mmprojs
        assert ple_shards[:2] == [AUTO_OPTION, NONE_OPTION]
        assert "Qwen4-35B-A3B/model_shards/Qwen4-35B-A3B-ngram-Q8_0.gguf" in ple_shards

        # mmproj auto prefers BF16 over Q8_0
        resolved_mm = resolve_mmproj_path(str(primary), AUTO_OPTION, roots=[str(llm_root)])
        assert resolved_mm is not None and Path(resolved_mm).resolve() == mmproj_bf16.resolve()
        assert resolve_mmproj_path(str(primary), DISABLED_OPTION, roots=[str(llm_root)]) is None

        # Step 2: External PLE discovery resolves model_shards/Qwen4-35B-A3B-ngram-Q8_0.gguf
        resolved_ple = resolve_ple_shards(str(primary), AUTO_OPTION, roots=[str(llm_root)])
        assert resolved_ple == [str(ple_q8.resolve())]
        assert resolve_ple_shards(str(primary), NONE_OPTION, roots=[str(llm_root)]) is None

        # Step 1: Sibling -00002-of-00002.gguf omits model_shards (returns None)
        assert resolve_ple_shards(str(other_p1), AUTO_OPTION, roots=[str(llm_root)]) is None

        # Step 3: Missing sibling AND missing external PLE raises FileNotFoundError with mklink /H hint
        broken_dir = llm_root / "BrokenSplit"
        broken_dir.mkdir()
        broken_p1 = broken_dir / "Qwen4-Split-00001-of-00002.gguf"
        broken_p1.write_bytes(b"GGUF")
        raised_missing = False
        try:
            resolve_ple_shards(str(broken_p1), AUTO_OPTION, roots=[str(llm_root)])
        except FileNotFoundError as exc:
            raised_missing = "mklink /H" in str(exc) and "model_shards" in str(exc)
        assert raised_missing, "Expected actionable FileNotFoundError with mklink /H hint"

        # Path traversal security checks
        for bad in ("../secret.gguf", "Qwen4-35B-A3B/../../secret.gguf", "C:/Windows/cmd.exe", "/etc/passwd", "a\x00b.gguf"):
            assert is_safe_relpath(bad) is False, f"Should reject '{bad}'"
            assert resolve_safe_llm_path(bad, roots=[str(llm_root)]) is None

        val_bad = DuffyQwen4VisionPrompt.validate_inputs(model_name="../escape.gguf")
        assert isinstance(val_bad, str) and "Invalid" in val_bad

        val_bad_effort = DuffyQwen4VisionPrompt.validate_inputs(reasoning_effort="medium")
        assert isinstance(val_bad_effort, str) and "reasoning_effort" in val_bad_effort

        val_bad_toks = DuffyQwen4VisionPrompt.validate_inputs(image_min_tokens=1024, image_max_tokens=512)
        assert isinstance(val_bad_toks, str) and "cannot be less than" in val_bad_toks

    print("[PASS] test_artifact_discovery_and_3step_split_resolution")


def test_vram_auto_detection_and_byte_conversion():
    """Verify 16 GB / 8 GB / CPU auto-selection, MiB->bytes conversion, and Flash Attention guard."""
    gpu_16 = GPUInfo("NVIDIA GeForce RTX 4060 Ti", 16 * (1024 ** 3), 15 * (1024 ** 3), True)
    gpu_8 = GPUInfo("NVIDIA GeForce RTX 4060 Ti", 8 * (1024 ** 3), 7 * (1024 ** 3), True)
    gpu_cpu = GPUInfo("CPU", 0, 0, False)

    assert select_auto_preset(gpu_16) == "rtx4060ti_16gb_balanced"
    assert select_auto_preset(gpu_8) == "rtx4060ti_8gb_balanced"
    assert select_auto_preset(gpu_cpu) == "cpu_fallback"

    cfg16, preset16, _ = resolve_load_config(
        model_path="model.gguf",
        mmproj_path="mmproj.gguf",
        ple_shards=["ple.gguf"],
        hardware_preset="auto",
        gpu_info=gpu_16,
    )
    assert preset16 == "rtx4060ti_16gb_balanced"
    assert cfg16.n_ctx == 65536
    assert cfg16.n_cpu_moe == 6
    assert cfg16.cpu_moe is False
    assert cfg16.mmproj_device == "gpu"
    assert cfg16.load_mode == "none"
    assert cfg16.lazy_mode == "off"
    assert cfg16.ctx_checkpoints == 0

    cfg8, preset8, _ = resolve_load_config(
        model_path="model.gguf",
        mmproj_path="mmproj.gguf",
        ple_shards=["ple.gguf"],
        hardware_preset="auto",
        gpu_info=gpu_8,
    )
    assert preset8 == "rtx4060ti_8gb_balanced"
    assert cfg8.n_ctx == 32768
    assert cfg8.cpu_moe is True
    assert cfg8.moe_cache_mib == 3328
    assert cfg8.moe_cache_bytes == 3328 * 1024 * 1024
    assert cfg8.moe_cache_cpu_share == 0.0
    assert cfg8.mmproj_device == "cpu"

    # Flash attention safety guard forces type_v to f16 when flash_attn=False
    cfg_nofa, _, _ = resolve_load_config(
        model_path="model.gguf",
        mmproj_path=None,
        ple_shards=None,
        hardware_preset="manual",
        kv_cache_type="q8_0",
        flash_attn=False,
        gpu_info=gpu_16,
    )
    assert cfg_nofa.kv_cache_type_k == "q8_0"
    assert cfg_nofa.kv_cache_type_v == "f16"

    print("[PASS] test_vram_auto_detection_and_byte_conversion")


def test_jinja_safety_and_mode_aware_sampling():
    """Verify strict Qwen4 Jinja reasoning_effort vocabulary and mode-aware sampling switching."""
    for effort in ("off", "low", "high", "xhigh"):
        args = build_template_args(effort)
        assert args["reasoning_effort"] == effort
        assert args["enable_thinking"] is (effort != "off")
        assert args["preserve_thinking"] is False

    for bad_effort in ("medium", "none", "minimal", ""):
        try:
            build_template_args(bad_effort)
            raise AssertionError(f"Expected ValueError for '{bad_effort}'")
        except ValueError:
            pass

    s_on = resolve_sampling_params(sampling_preset="auto_by_thinking", reasoning_effort="high")
    assert (s_on["temperature"], s_on["top_p"], s_on["top_k"], s_on["presence_penalty"]) == (1.0, 0.95, 20, 0.0)

    s_off = resolve_sampling_params(sampling_preset="auto_by_thinking", reasoning_effort="off")
    assert (s_off["temperature"], s_off["top_p"], s_off["top_k"], s_off["presence_penalty"]) == (0.7, 0.80, 20, 1.5)

    s_prec_on = resolve_sampling_params(sampling_preset="precise_reverse_eng", reasoning_effort="low")
    s_prec_off = resolve_sampling_params(sampling_preset="precise_reverse_eng", reasoning_effort="off")
    assert s_prec_on["temperature"] == 0.5 and s_prec_off["temperature"] == 0.4

    s_loop = resolve_sampling_params(sampling_preset="anti_loop_low_quant", reasoning_effort="high")
    assert s_loop["repeat_penalty"] == 1.05 and s_loop["presence_penalty"] == 1.5

    s_custom = resolve_sampling_params(
        sampling_preset="custom",
        reasoning_effort="high",
        temperature=0.33,
        top_p=0.88,
        top_k=40,
        min_p=0.05,
        presence_penalty=0.75,
        repeat_penalty=1.12,
    )
    assert s_custom["temperature"] == 0.33 and s_custom["repeat_penalty"] == 1.12

    print("[PASS] test_jinja_safety_and_mode_aware_sampling")


def test_vision_tensor_pipeline():
    """Verify 0/1/4 image ingestion, RGBA/grayscale/NaN handling, batch policies, zero temp files, and ctx clamping."""
    # 0 images -> pure text
    assert collect_images() == []
    msgs_text = build_multimodal_messages(system_prompt="Sys", user_prompt="Hello", encoded_images=[])
    assert msgs_text == [{"role": "system", "content": "Sys"}, {"role": "user", "content": "Hello"}]

    # RGBA (C=4), grayscale (C=1), RGB with NaN/Inf (C=3), and batched (B=3)
    img_rgba = torch.zeros((1, 64, 64, 4), dtype=torch.float32)
    img_rgba[..., 0] = 1.0  # Red with alpha=0 -> composites to neutral gray (128,128,128)
    img_gray = torch.full((1, 64, 96, 1), 0.5, dtype=torch.float32)
    img_nan = torch.rand((1, 64, 64, 3), dtype=torch.float32)
    img_nan[0, 0, 0, 0] = float("nan")
    img_nan[0, 0, 1, 0] = float("inf")
    img_batch = torch.rand((3, 32, 32, 3), dtype=torch.float32)

    frames_first = collect_images(img_rgba, img_gray, img_nan, img_batch, batch_image_policy="first_frame_only")
    assert len(frames_first) == 4

    frames_expand = collect_images(img_batch, img_batch, batch_image_policy="expand_up_to_4_slots")
    assert len(frames_expand) == 4  # Capped at 4 despite 6 batch frames

    with patch("tempfile.NamedTemporaryFile", side_effect=AssertionError("Must not create temp files")):
        encoded = [tensor_to_png_data_uri(f) for f in frames_first]

    for uri, w, h in encoded:
        assert uri.startswith("data:image/png;base64,")
        decoded = Image.open(std_io.BytesIO(base64.b64decode(uri.split(",", 1)[1])))
        assert decoded.mode == "RGB"
        assert decoded.size == (w, h)

    # Check RGBA alpha=0 composited cleanly onto neutral gray (128,128,128)
    rgba_decoded = Image.open(std_io.BytesIO(base64.b64decode(encoded[0][0].split(",", 1)[1])))
    assert rgba_decoded.getpixel((0, 0)) == (128, 128, 128)

    # 1 image -> NO [Image 1] label, blank user prompt injects default instruction
    msgs_1 = build_multimodal_messages(
        system_prompt="Sys", user_prompt="   ", encoded_images=encoded[:1], label_multiple_images=True
    )
    user_parts_1 = msgs_1[-1]["content"]
    assert len(user_parts_1) == 2
    assert user_parts_1[0]["type"] == "image_url"
    assert "Analyze the provided image(s)" in user_parts_1[1]["text"]

    # 4 images -> [Image 1]..[Image 4] labels emitted
    msgs_4 = build_multimodal_messages(
        system_prompt="Sys", user_prompt="Compare all four.", encoded_images=encoded, label_multiple_images=True
    )
    user_parts_4 = msgs_4[-1]["content"]
    labels = [p["text"] for p in user_parts_4 if p["type"] == "text"]
    assert labels == ["[Image 1]", "[Image 2]", "[Image 3]", "[Image 4]", "Compare all four."]

    # Context headroom clamping
    clamped = compute_safe_max_tokens(
        n_ctx=2048,
        requested_max_tokens=4096,
        image_dims=[(1024, 1024)],  # 1024 vision tokens
        image_max_tokens=1536,
        system_prompt="Sys",
        user_prompt="Usr",
    )
    assert 64 <= clamped < 1024

    print("[PASS] test_vision_tensor_pipeline")


def test_four_case_output_parser():
    """Verify all 4 Qwen4 reasoning/response split cases + literal </think> preservation."""
    # Case 1: Native structured split
    p1 = parse_qwen4_output(
        content="  Final prompt text.  ",
        reasoning_content="  Internal native thoughts.  ",
        reasoning_effort="high",
        finish_reason="stop",
    )
    assert p1.response == "Final prompt text."
    assert p1.reasoning == "Internal native thoughts."
    assert p1.truncated_in_thinking is False

    # Case 2: Leading <think>...</think> with literal </think> quoted later in response
    p2 = parse_qwen4_output(
        content="<think>\nStep 1: analyze.\n</think>\nFinal answer mentioning literal </think> tag.",
        reasoning_content="",
        reasoning_effort="high",
        finish_reason="stop",
    )
    assert p2.reasoning == "Step 1: analyze."
    assert p2.response == "Final answer mentioning literal </think> tag."
    assert p2.truncated_in_thinking is False

    # Case 3: Prefilled-open stream (no leading <think>, closes with </think>)
    p3 = parse_qwen4_output(
        content="Prefilled reasoning trace.\n</think>\nClean cinematic prompt with </think> example.",
        reasoning_content="",
        reasoning_effort="high",
        finish_reason="stop",
    )
    assert p3.reasoning == "Prefilled reasoning trace."
    assert p3.response == "Clean cinematic prompt with </think> example."
    assert p3.truncated_in_thinking is False

    # Case 4: Truncated inside thinking on finish_reason == "length"
    p4 = parse_qwen4_output(
        content="Still reasoning about lighting ratios and micro-textures...",
        reasoning_content="",
        reasoning_effort="high",
        finish_reason="length",
    )
    assert p4.response == ""
    assert "lighting ratios" in p4.reasoning
    assert p4.truncated_in_thinking is True

    # Thinking off: direct answer
    p5 = parse_qwen4_output(
        content="Direct non-thinking caption.",
        reasoning_content="",
        reasoning_effort="off",
        finish_reason="stop",
    )
    assert p5.response == "Direct non-thinking caption."
    assert p5.reasoning == ""
    assert p5.truncated_in_thinking is False

    # Special-token preservation context manager (Qwen4 <think>=248068, </think>=248069)
    class FakeModel:
        def token_to_piece(self, token: int, special: bool = False) -> bytes:
            if token == 248068:
                return b"<think>" if special else b""
            if token == 248069:
                return b"</think>" if special else b""
            if token == 100:
                return b"thought"
            if token == 200:
                return b"answer"
            if token == 999:
                return b"<|im_end|>" if special else b""
            return b""

        def detokenize(self, tokens: list[int], special: bool = False) -> bytes:
            return b"".join(self.token_to_piece(t, special=special) for t in tokens)

    class FakeLlmVocab:
        def __init__(self):
            self._model = FakeModel()

        def tokenize(self, data: bytes, add_bos: bool = False, special: bool = False):
            if data == b"<think>":
                return [248068]
            if data == b"</think>":
                return [248069]
            return []

    fake_llm = FakeLlmVocab()
    assert fake_llm._model.token_to_piece(248069, special=False) == b""
    with _preserve_qwen4_think_tokens(fake_llm):
        assert fake_llm._model.token_to_piece(248069, special=False) == b"</think>"
        assert fake_llm._model.token_to_piece(999, special=False) == b""  # Non-think special stays hidden
        assert fake_llm._model.detokenize([100, 248069, 200], special=False) == b"thought</think>answer"
    # Restored cleanly after context exit
    assert fake_llm._model.token_to_piece(248069, special=False) == b""

    print("[PASS] test_four_case_output_parser")


def test_lifecycle_cache_reuse_unload_modes_oom_ladder_and_teardown_order():
    """Verify cache reuse, reload on n_ctx change, all 5 memory_modes, unload node, and 2-step OOM ladder."""
    Qwen4RuntimeManager.unload()

    with tempfile.TemporaryDirectory() as tmp:
        llm_root = Path(tmp)
        qwen_dir = llm_root / "Qwen4-35B-A3B"
        shards_dir = qwen_dir / "model_shards"
        shards_dir.mkdir(parents=True)
        primary = qwen_dir / "Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf"
        mmproj = qwen_dir / "mmproj-Qwen4-35B-A3B-BF16.gguf"
        ple = shards_dir / "Qwen4-35B-A3B-ngram-Q8_0.gguf"
        primary.write_bytes(b"GGUF-PRIMARY")
        mmproj.write_bytes(b"GGUF-MMPROJ")
        ple.write_bytes(b"GGUF-PLE")

        events: list[str] = []
        load_calls: list[dict] = []
        handler_calls: list[dict] = []
        oom_fail_remaining = {"count": 0}
        stream_error_flag = {"raise": False}

        class FakeHandler:
            def __init__(
                self,
                mmproj_path: str,
                chat_format=None,
                use_gpu: bool = True,
                flash_attn: bool = True,
                image_min_tokens: int = 256,
                image_max_tokens: int = 1536,
                extra_template_arguments=None,
                verbose: bool = False,
            ):
                handler_calls.append({"use_gpu": use_gpu, "mmproj_path": mmproj_path})
                self.extra_template_arguments = dict(extra_template_arguments or {})

            def close(self):
                events.append("handler.close")

        class FakeLlama:
            def __init__(
                self,
                model_path: str,
                model_shards=None,
                chat_handler=None,
                n_gpu_layers: int = -1,
                cpu_moe: bool = False,
                n_cpu_moe: int = 0,
                moe_cache_size: int = 0,
                moe_cache_cpu_share: float = 0.0,
                n_ctx: int = 65536,
                n_seq_max: int = 1,
                n_batch: int = 2048,
                n_ubatch: int = 512,
                flash_attn_type: int = 1,
                type_k: int = 8,
                type_v: int = 8,
                load_mode: int = 0,
                lazy_mode: int = 0,
                ctx_checkpoints: int = 0,
                n_threads: int = 8,
                load_mtp: bool = False,
                speculative=None,
                verbose: bool = False,
            ):
                load_calls.append(
                    {
                        "n_ctx": n_ctx,
                        "n_cpu_moe": n_cpu_moe,
                        "cpu_moe": cpu_moe,
                        "moe_cache_size": moe_cache_size,
                        "model_shards": model_shards,
                        "chat_handler": chat_handler,
                    }
                )
                if oom_fail_remaining["count"] > 0:
                    oom_fail_remaining["count"] -= 1
                    raise RuntimeError("CUDA_ERROR_OUT_OF_MEMORY: ggml_backend_cuda_buffer_type_alloc_buffer failed")
                self.chat_handler = chat_handler
                self._n_ctx = n_ctx

            def n_ctx_seq(self):
                return self._n_ctx

            def create_chat_completion(
                self,
                messages,
                max_tokens=512,
                temperature=1.0,
                top_p=0.95,
                top_k=20,
                min_p=0.0,
                presence_penalty=0.0,
                repeat_penalty=1.0,
                seed=0,
                stream=True,
                reasoning_budget=None,
                reasoning_budget_message=None,
            ):
                def _gen():
                    yield {"choices": [{"delta": {"reasoning_content": "Thinking step."}, "finish_reason": None}]}
                    if stream_error_flag["raise"]:
                        raise RuntimeError("Simulated stream interruption")
                    yield {
                        "choices": [{"delta": {"content": "Final synthesized prompt."}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 50, "completion_tokens": 12},
                    }

                return _gen()

            def close(self):
                events.append("llm.close")

        fake_llama_mod = types.SimpleNamespace(Llama=FakeLlama, __version__="0.4.12-mock")
        gpu_16 = GPUInfo("NVIDIA GeForce RTX 4060 Ti", 16 * (1024 ** 3), 15 * (1024 ** 3), True)

        def _run_turn(memory_mode: str, reasoning_effort: str = "high", n_ctx: int = 0, hardware_preset: str = "auto"):
            cfg, resolved_preset, info = resolve_load_config(
                model_path=str(primary),
                mmproj_path=str(mmproj),
                ple_shards=[str(ple)],
                hardware_preset=hardware_preset,
                n_ctx=n_ctx,
                gpu_info=gpu_16,
            )
            return Qwen4RuntimeManager.generate(
                load_config=cfg,
                hardware_preset=hardware_preset,
                resolved_preset=resolved_preset,
                gpu_info=info,
                memory_mode=memory_mode,
                messages=[{"role": "user", "content": "test"}],
                image_dims=[],
                system_prompt="",
                user_prompt="test",
                reasoning_effort=reasoning_effort,
                reasoning_budget=1024,
                max_tokens=512,
                sampling_params=resolve_sampling_params(
                    sampling_preset="auto_by_thinking", reasoning_effort=reasoning_effort
                ),
                seed=1,
                unload_comfy_models_first=False,
                verbose_native_logs=False,
            )

        with (
            patch("Duffy_Nodes.utils.qwen4.runtime.import_llama_cpp", return_value=fake_llama_mod),
            patch("Duffy_Nodes.utils.qwen4.runtime.import_mtmd_handler", return_value=FakeHandler),
        ):
            # 1. Cache reuse across prompt & reasoning_effort changes
            parsed1, _ = _run_turn(memory_mode="keep_in_vram", reasoning_effort="high")
            assert parsed1.response == "Final synthesized prompt."
            assert len(load_calls) == 1
            assert Qwen4RuntimeManager._chat_handler.extra_template_arguments["reasoning_effort"] == "high"

            parsed2, _ = _run_turn(memory_mode="keep_in_vram", reasoning_effort="off")
            assert len(load_calls) == 1, "Changing reasoning_effort must NOT reload Llama"
            assert Qwen4RuntimeManager._chat_handler.extra_template_arguments["reasoning_effort"] == "off"
            assert Qwen4RuntimeManager._chat_handler.extra_template_arguments["enable_thinking"] is False

            # 2. n_ctx change triggers clean reload with handler.close() before llm.close()
            events.clear()
            _run_turn(memory_mode="keep_in_vram", reasoning_effort="high", n_ctx=32768)
            assert len(load_calls) == 2
            assert events == ["handler.close", "llm.close"], f"Unexpected teardown order: {events}"

            # 3. keep_in_vram survives ComfyUI unload_all_models hook; keep_in_vram_auto_evict yields
            install_comfy_unload_hook()
            with patch.object(comfy.model_management, "unload_all_models", wraps=comfy.model_management.unload_all_models):
                comfy.model_management.unload_all_models()
            assert Qwen4RuntimeManager.is_loaded() is True, "keep_in_vram must survive unload_all_models"

            _run_turn(memory_mode="keep_in_vram_auto_evict", reasoning_effort="high", n_ctx=32768)
            events.clear()
            comfy.model_management.unload_all_models()
            assert Qwen4RuntimeManager.is_loaded() is False, "keep_in_vram_auto_evict must unload on hook"
            assert events == ["handler.close", "llm.close"]

            # 4. unload_after_run tears down in exact order even when stream raises!
            events.clear()
            stream_error_flag["raise"] = True
            raised_stream = False
            try:
                _run_turn(memory_mode="unload_after_run")
            except RuntimeError as exc:
                raised_stream = "Simulated stream interruption" in str(exc)
            stream_error_flag["raise"] = False
            assert raised_stream
            assert Qwen4RuntimeManager.is_loaded() is False
            assert events == ["handler.close", "llm.close"]

            # 5. unload_after_workflow stays hot across two calls, then unloads on on_prompt_end()
            load_before = len(load_calls)
            _run_turn(memory_mode="unload_after_workflow", reasoning_effort="high")
            _run_turn(memory_mode="unload_after_workflow", reasoning_effort="low")
            assert len(load_calls) == load_before + 1
            assert Qwen4RuntimeManager.is_loaded() is True
            events.clear()
            provider = Qwen4WorkflowUnloadProvider()
            assert provider.should_cache(None) is False
            provider.on_prompt_end("prompt-1")
            assert Qwen4RuntimeManager.is_loaded() is False
            assert events == ["handler.close", "llm.close"]

            # 6. unload_all_after_workflow unloads Qwen4 right away AND evicts ComfyUI models at workflow end (one-shot)
            events.clear()
            _run_turn(memory_mode="unload_all_after_workflow")
            assert Qwen4RuntimeManager.is_loaded() is False, "Qwen4 must unload right after run for downstream KSamplers"
            assert events == ["handler.close", "llm.close"]
            with patch.object(comfy.model_management, "unload_all_models") as mock_comfy_unload:
                provider.on_prompt_end("prompt-2")
                assert mock_comfy_unload.call_count == 1
                # Second on_prompt_end must NOT re-trigger because one-shot flag was reset
                provider.on_prompt_end("prompt-3")
                assert mock_comfy_unload.call_count == 1

            # 7. DuffyQwen4UnloadVRAM passthrough + teardown
            _run_turn(memory_mode="keep_in_vram")
            assert Qwen4RuntimeManager.is_loaded() is True
            sentinel_obj = {"prompt": "keep-me-intact"}
            unload_out = DuffyQwen4UnloadVRAM.execute(
                passthrough=sentinel_obj,
                unload_qwen4=True,
                unload_comfy_models=False,
                force_gc_and_empty_cache=True,
            )
            assert unload_out.args[0] is sentinel_obj
            assert "unloaded Qwen4" in unload_out.args[1]
            assert Qwen4RuntimeManager.is_loaded() is False

            # 8. Two-step OOM recovery ladder (step 1: mmproj gpu->cpu; step 2: n_cpu_moe +6)
            handler_calls.clear()
            load_calls.clear()
            oom_fail_remaining["count"] = 2
            _, tel_oom = _run_turn(memory_mode="unload_after_run", hardware_preset="auto")
            assert len(load_calls) == 3
            assert handler_calls[0]["use_gpu"] is True
            assert handler_calls[1]["use_gpu"] is False
            assert handler_calls[2]["use_gpu"] is False
            assert load_calls[0]["n_cpu_moe"] == 6
            assert load_calls[2]["n_cpu_moe"] == 12
            assert len(tel_oom["fallback_notes"]) == 2
            assert "mmproj_device" in tel_oom["fallback_notes"][0]
            assert "n_cpu_moe" in tel_oom["fallback_notes"][1]

    print("[PASS] test_lifecycle_cache_reuse_unload_modes_oom_ladder_and_teardown_order")


# ---------------------------------------------------------------------------
# Phase 2: Real-Hardware GPU Smoke Test (--live)
# ---------------------------------------------------------------------------


def _make_synthetic_scene(bg_rgb: tuple[int, int, int], shape: str, shape_rgb: tuple[int, int, int], label: str) -> torch.Tensor:
    """Create a crisp 1024x1024 synthetic test image tensor [1, 1024, 1024, 3] in [0.0, 1.0]."""
    img = Image.new("RGB", (1024, 1024), bg_rgb)
    draw = ImageDraw.Draw(img)
    if shape == "circle":
        draw.ellipse((260, 260, 764, 764), fill=shape_rgb, outline=(255, 255, 255), width=12)
    elif shape == "square":
        draw.rectangle((260, 260, 764, 764), fill=shape_rgb, outline=(255, 255, 255), width=12)
    elif shape == "triangle":
        draw.polygon([(512, 200), (220, 780), (804, 780)], fill=shape_rgb, outline=(255, 255, 255))
    else:
        draw.polygon([(512, 180), (820, 512), (512, 844), (204, 512)], fill=shape_rgb, outline=(255, 255, 255))

    # Draw a high-contrast banner box with readable label text
    draw.rectangle((80, 40, 944, 150), fill=(20, 20, 20), outline=(255, 255, 255), width=4)
    draw.text((120, 80), label, fill=(255, 255, 255))

    arr = np.asarray(img, dtype=np.float32) / 255.0
    return torch.from_numpy(arr).unsqueeze(0)


def run_live_smoke_test():
    """Run real-hardware RTX 4060 Ti verification against local Qwen4-35B-A3B artifacts."""
    print("\n[LIVE] Starting Phase 2 real-hardware smoke test on local Qwen4-35B-A3B...")
    models, _mmprojs, _ples = discover_qwen4_artifacts()
    qwen4_candidates = [m for m in models if "qwen4-35b-a3b" in m.lower()]
    assert qwen4_candidates, f"Qwen4-35B-A3B GGUF not found in models/LLM (found: {models})"
    model_name = qwen4_candidates[0]
    print(f"[LIVE] Using checkpoint: {model_name}")

    Qwen4RuntimeManager.unload()
    assert torch.cuda.is_available(), "CUDA GPU is required for --live smoke test"
    baseline_free_b, total_b = torch.cuda.mem_get_info()
    baseline_free_mib = baseline_free_b / (1024 * 1024)
    print(f"[LIVE] Baseline VRAM free: {baseline_free_mib:.1f} MiB / {total_b / (1024 * 1024):.1f} MiB")

    # 1. Text-only turn 1 (reasoning_effort="high", keep_in_vram) -> verify split load & VRAM delta > 2 GiB
    out_t1 = DuffyQwen4VisionPrompt.execute(
        model_name=model_name,
        hardware_preset="auto",
        memory_mode="keep_in_vram",
        reasoning_effort="high",
        n_ctx=32768,
        max_tokens=512,
        system_prompt="You are a concise AI prompt engineer.",
        user_prompt="Write a vivid two-sentence image prompt for a sunlit greenhouse.",
        seed=42,
        reasoning_budget=256,
        unload_comfy_models_first=True,
    )
    resp1, reason1, tel1_str = out_t1.args
    tel1 = json.loads(tel1_str)
    after_load_free_mib = torch.cuda.mem_get_info()[0] / (1024 * 1024)
    vram_delta_mib = baseline_free_mib - after_load_free_mib
    print(f"[LIVE] Turn 1 (text, high): load={tel1['load_time_s']}s, vram_delta={vram_delta_mib:.1f} MiB, "
          f"prefill={tel1['prefill_tok_s']} tok/s, decode={tel1['decode_tok_s']} tok/s")
    print(f"[LIVE] Turn 1 response: {resp1[:200]!r}")
    print(f"[LIVE] Turn 1 reasoning len: {len(reason1)}")
    assert vram_delta_mib > 2048.0, f"Expected GPU VRAM allocation > 2 GiB, got {vram_delta_mib:.1f} MiB"
    assert len(resp1) > 0, "Expected non-empty response for Turn 1"
    assert len(reason1) > 0, "Expected non-empty reasoning for reasoning_effort='high'"

    # 2. Text-only turn 2 (reasoning_effort="off") -> verify ZERO reload and empty reasoning
    out_t2 = DuffyQwen4VisionPrompt.execute(
        model_name=model_name,
        hardware_preset="auto",
        memory_mode="keep_in_vram",
        reasoning_effort="off",
        n_ctx=32768,
        max_tokens=256,
        system_prompt="You are a concise AI prompt engineer.",
        user_prompt="Write a one-sentence image prompt for a snowy alpine cabin at dusk.",
        seed=43,
        unload_comfy_models_first=False,
    )
    resp2, reason2, tel2_str = out_t2.args
    tel2 = json.loads(tel2_str)
    print(f"[LIVE] Turn 2 (text, off): load={tel2['load_time_s']}s, decode={tel2['decode_tok_s']} tok/s")
    print(f"[LIVE] Turn 2 response: {resp2[:200]!r}")
    assert tel2["load_time_s"] == 0.0, f"Expected zero reload between turns, got {tel2['load_time_s']}s"
    assert len(resp2) > 0, "Expected non-empty response for Turn 2"
    assert reason2 == "", f"Expected empty reasoning when effort='off', got {reason2[:120]!r}"

    # 3. Single-image 1024x1024 reverse engineering
    img1 = _make_synthetic_scene((20, 40, 180), "circle", (230, 40, 40), "SCENE 1: RED CIRCLE ON BLUE")
    out_v1 = DuffyQwen4VisionPrompt.execute(
        model_name=model_name,
        hardware_preset="auto",
        memory_mode="keep_in_vram",
        reasoning_effort="low",
        n_ctx=32768,
        max_tokens=384,
        system_prompt="Describe the exact colors, geometric shapes, and any visible text accurately.",
        user_prompt="Describe this image concisely.",
        seed=44,
        image_1=img1,
        reasoning_budget=192,
        unload_comfy_models_first=False,
    )
    resp_v1, _reason_v1, tel_v1_str = out_v1.args
    tel_v1 = json.loads(tel_v1_str)
    print(f"[LIVE] Turn 3 (1-image): images={tel_v1['images_count']}, prefill={tel_v1['prefill_tok_s']} tok/s, "
          f"decode={tel_v1['decode_tok_s']} tok/s")
    print(f"[LIVE] Turn 3 response: {resp_v1[:240]!r}")
    assert tel_v1["images_count"] == 1
    assert len(resp_v1) > 0
    assert tel_v1["prefill_tok_s"] > 0.0 and tel_v1["decode_tok_s"] > 0.0

    # 4. Four-image 1024x1024 simultaneous reverse engineering + unload_after_run VRAM reclamation
    img2 = _make_synthetic_scene((20, 140, 40), "square", (245, 220, 30), "SCENE 2: YELLOW SQUARE ON GREEN")
    img3 = _make_synthetic_scene((150, 30, 150), "triangle", (40, 220, 220), "SCENE 3: CYAN TRIANGLE")
    img4 = _make_synthetic_scene((40, 40, 40), "diamond", (250, 130, 20), "SCENE 4: ORANGE DIAMOND")
    out_v4 = DuffyQwen4VisionPrompt.execute(
        model_name=model_name,
        hardware_preset="auto",
        memory_mode="unload_after_run",
        reasoning_effort="low",
        n_ctx=32768,
        max_tokens=512,
        system_prompt="List each image [Image 1] through [Image 4] with its primary shape and colors.",
        user_prompt="Summarize all four images concisely.",
        seed=45,
        image_1=img1,
        image_2=img2,
        image_3=img3,
        image_4=img4,
        reasoning_budget=256,
        unload_comfy_models_first=False,
    )
    resp_v4, _reason_v4, tel_v4_str = out_v4.args
    tel_v4 = json.loads(tel_v4_str)
    print(f"[LIVE] Turn 4 (4-image + unload_after_run): images={tel_v4['images_count']}, "
          f"prefill={tel_v4['prefill_tok_s']} tok/s, decode={tel_v4['decode_tok_s']} tok/s")
    print(f"[LIVE] Turn 4 response: {resp_v4[:320]!r}")
    assert tel_v4["images_count"] == 4
    assert len(resp_v4) > 0
    assert tel_v4["prefill_tok_s"] > 0.0 and tel_v4["decode_tok_s"] > 0.0
    assert Qwen4RuntimeManager.is_loaded() is False

    # 5. Post-run VRAM reclamation check (<= 256 MiB from baseline)
    reclaimed_free_mib = torch.cuda.mem_get_info()[0] / (1024 * 1024)
    residual_mib = abs(baseline_free_mib - reclaimed_free_mib)
    print(
        f"[LIVE] Post-unload VRAM free: {reclaimed_free_mib:.1f} MiB "
        f"(baseline: {baseline_free_mib:.1f} MiB, residual: {residual_mib:.1f} MiB)"
    )
    assert residual_mib <= 256.0, f"VRAM leak detected: residual {residual_mib:.1f} MiB > 256 MiB"

    print("[PASS] run_live_smoke_test")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="Run real-hardware RTX 4060 Ti smoke tests")
    args = parser.parse_args()

    test_schema_and_port_contracts()
    test_artifact_discovery_and_3step_split_resolution()
    test_vram_auto_detection_and_byte_conversion()
    test_jinja_safety_and_mode_aware_sampling()
    test_vision_tensor_pipeline()
    test_four_case_output_parser()
    test_lifecycle_cache_reuse_unload_modes_oom_ladder_and_teardown_order()

    if args.live:
        run_live_smoke_test()

    print("\nALL QWEN4 TESTS PASSED SUCCESSFULLY.")
