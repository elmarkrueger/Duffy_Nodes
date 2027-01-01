"""Unit and integration tests for Duffy_RealTimeGradingProcessor and real_time_grading_math."""

from __future__ import annotations

import importlib.util
import json
import math
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

import numpy as np
import torch

sys.path.insert(0, r"D:\Easy_Installer\ComfyUI-Easy-Install\ComfyUI")
from comfy_api.latest import io  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODES = os.path.join(ROOT, "nodes")
TEMP_DIR = tempfile.mkdtemp(prefix="duffy_grading_test_")


class _Routes:
    def post(self, _path):
        return lambda fn: fn

    def get(self, _path):
        return lambda fn: fn


class _FakePromptServer:
    def __init__(self):
        self.routes = _Routes()
        self.client_id = "client-1"
        self.sockets = {"client-1": object()}
        self.sent = []
        self.on_send = None

    def send_sync(self, event, data, sid=None):
        self.sent.append((event, data, sid))
        if self.on_send:
            self.on_send(event, data)


class _Interrupted(BaseException):
    pass


class _FakeModelManagement:
    interrupted = False

    @staticmethod
    def soft_empty_cache(force=False):
        pass

    @classmethod
    def throw_exception_if_processing_interrupted(cls):
        if cls.interrupted:
            cls.interrupted = False
            raise _Interrupted()

    @staticmethod
    def get_torch_device():
        return torch.device("cpu")

    @staticmethod
    def intermediate_device():
        return torch.device("cpu")

    @staticmethod
    def intermediate_dtype():
        return torch.float32


FAKE_SERVER = _FakePromptServer()
sys.modules["server"] = types.SimpleNamespace(
    PromptServer=types.SimpleNamespace(instance=FAKE_SERVER)
)

for mod_name in ("real_time_grading_filters", "real_time_grading_math", "real_time_grading_processor"):
    spec = importlib.util.spec_from_file_location(mod_name, os.path.join(NODES, f"{mod_name}.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)

gf = sys.modules["real_time_grading_filters"]
gm = sys.modules["real_time_grading_math"]
node_mod = sys.modules["real_time_grading_processor"]
node_mod.model_management = _FakeModelManagement
node_mod.folder_paths = types.SimpleNamespace(get_temp_directory=lambda: TEMP_DIR)

Node = node_mod.DuffyRealTimeGradingProcessor


class _TestNode(Node):
    hidden = types.SimpleNamespace(unique_id="42")


def _run(**kwargs):
    params = dict(
        image=torch.full((1, 48, 64, 3), 0.5, dtype=torch.float32),
        pause_mode="always",
        overall_strength=1.0,
        shader_params="{}",
        mask=None,
    )
    params.update(kwargs)
    return _TestNode.execute(**params)


def _outputs(result):
    return result.result if hasattr(result, "result") else result.args


class TestGradingMath(unittest.TestCase):
    def test_identity_passthrough_is_exact(self):
        img = torch.rand(2, 32, 48, 3)
        params = gm.default_params()
        self.assertTrue(gm.is_identity_params(params))
        out = gm.apply_grading_batch(img, params, overall_strength=1.0)
        torch.testing.assert_close(out, img, atol=1e-6, rtol=0)

    def test_zero_overall_strength_is_passthrough(self):
        img = torch.rand(1, 32, 32, 3)
        params = gm.default_params()
        params["exposure_contrast_saturation"]["exposure"] = 1.5
        out = gm.apply_grading_batch(img, params, overall_strength=0.0)
        torch.testing.assert_close(out, img, atol=1e-6, rtol=0)

    def test_white_balance_and_exposure_contrast_saturation(self):
        img = torch.full((1, 16, 16, 3), 0.4)
        params = gm.default_params()
        params["white_balance"] = {"temperature": 0.5, "tint": -0.25}
        params["exposure_contrast_saturation"] = {
            "exposure": 0.5,
            "contrast": 1.2,
            "saturation": 1.3,
            "vibrance": 0.2,
            "hue_shift": 30.0,
        }
        out = gm.apply_grading_batch(img, params, overall_strength=1.0)
        self.assertEqual(tuple(out.shape), (1, 16, 16, 3))
        self.assertTrue(torch.isfinite(out).all())
        self.assertGreater(float(out.mean()), 0.4)

    def test_shadows_highlights_and_lift_gamma_gain(self):
        img = torch.linspace(0.0, 1.0, 16 * 16 * 3).view(1, 16, 16, 3)
        params = gm.default_params()
        params["shadows_highlights"] = {"shadows": 0.5, "highlights": -0.4}
        params["lift_gamma_gain"] = {"lift": 0.05, "gamma": 1.2, "gain": 0.95}
        out = gm.apply_grading_batch(img, params)
        self.assertEqual(tuple(out.shape), (1, 16, 16, 3))
        self.assertGreaterEqual(float(out.min()), 0.0)
        self.assertLessEqual(float(out.max()), 1.0)

    def test_monotone_cubic_curves_and_fractional_lut(self):
        img = torch.full((1, 16, 16, 3), 0.5)
        params = gm.default_params()
        # Invert master curve
        params["curves"]["rgb"] = [[0.0, 1.0], [1.0, 0.0]]
        out = gm.apply_grading_batch(img, params)
        self.assertAlmostEqual(float(out.mean()), 0.5, places=2)

        # Boost midpoint on red channel only
        params = gm.default_params()
        params["curves"]["r"] = [[0.0, 0.0], [0.5, 0.8], [1.0, 1.0]]
        out = gm.apply_grading_batch(img, params)
        self.assertAlmostEqual(float(out[0, 0, 0, 0]), 0.8, places=2)
        self.assertAlmostEqual(float(out[0, 0, 0, 1]), 0.5, places=3)

    def test_gradient_map_blend_modes(self):
        img = torch.linspace(0.1, 0.9, 16 * 16 * 3).view(1, 16, 16, 3)
        for mode in gm.GRADIENT_BLEND_MODES:
            with self.subTest(mode=mode):
                params = gm.default_params()
                params["gradient_map"] = {
                    "enabled": True,
                    "blending_mode": mode,
                    "opacity": 0.75,
                    "stops": [
                        {"offset": 0.0, "color": "#112233"},
                        {"offset": 0.5, "color": "#aa5522"},
                        {"offset": 1.0, "color": "#ffeecc"},
                    ],
                }
                out = gm.apply_grading_batch(img, params)
                self.assertEqual(tuple(out.shape), (1, 16, 16, 3))
                self.assertTrue(torch.isfinite(out).all())

    def test_optical_fx_bloom_sharpen_aberration_vignette_grain(self):
        img = torch.rand(2, 32, 32, 3)
        params = gm.default_params()
        params["sharpen"] = 0.8
        params["chromatic_aberration"] = 0.02
        params["bloom"] = {"intensity": 0.6, "threshold": 0.5, "radius": 2.5}
        params["vignette_intensity"] = 0.5
        params["film_grain"] = 0.04
        out = gm.apply_grading_batch(img, params)
        self.assertEqual(tuple(out.shape), (2, 32, 32, 3))
        self.assertTrue(torch.isfinite(out).all())
        self.assertGreaterEqual(float(out.min()), 0.0)
        self.assertLessEqual(float(out.max()), 1.0)

    def test_mask_and_rgba_preservation(self):
        rgba = torch.full((1, 16, 16, 4), 0.2)
        rgba[..., 3] = 0.75
        mask = torch.zeros(1, 16, 16)
        mask[:, :8, :] = 1.0  # only top half receives grading

        params = gm.default_params()
        params["exposure_contrast_saturation"]["exposure"] = 1.0  # doubles brightness to 0.4

        out = gm.apply_grading_batch(rgba, params, overall_strength=1.0, mask=mask)
        self.assertEqual(tuple(out.shape), (1, 16, 16, 4))
        # Alpha preserved
        self.assertAlmostEqual(float(out[0, 4, 4, 3]), 0.75, places=5)
        # Top half graded (0.4), bottom half ungraded (0.2)
        self.assertAlmostEqual(float(out[0, 2, 2, 0]), 0.4, places=4)
        self.assertAlmostEqual(float(out[0, 12, 12, 0]), 0.2, places=4)

    def test_validation_clamps_and_rejects_non_dict(self):
        with self.assertRaises(ValueError):
            gm.validate_params(["not", "a", "dict"])

        clamped = gm.validate_params(
            {
                "chromatic_aberration": 99.0,
                "sharpen": -5.0,
                "exposure_contrast_saturation": {"exposure": 50.0, "contrast": -2.0},
                "gradient_map": {"enabled": True, "blending_mode": "InvalidMode"},
            }
        )
        self.assertEqual(clamped["chromatic_aberration"], 0.05)
        self.assertEqual(clamped["sharpen"], 0.0)
        self.assertEqual(clamped["exposure_contrast_saturation"]["exposure"], 2.0)
        self.assertEqual(clamped["exposure_contrast_saturation"]["contrast"], 0.0)
        self.assertEqual(clamped["gradient_map"]["blending_mode"], "Normal")


class TestRealTimeGradingNode(unittest.TestCase):
    def setUp(self):
        FAKE_SERVER.sent.clear()
        FAKE_SERVER.on_send = None
        FAKE_SERVER.client_id = "client-1"
        FAKE_SERVER.sockets = {"client-1": object()}
        node_mod.PENDING_GRADING_SESSIONS.clear()

    def test_schema_and_validation(self):
        schema = Node.define_schema()
        self.assertEqual(schema.node_id, "Duffy_RealTimeGradingProcessor")
        self.assertEqual(schema.category, "Duffy/Image/PostProcessing")
        self.assertEqual(len(schema.outputs), 2)

        self.assertTrue(Node.validate_inputs(pause_mode="always", overall_strength=0.5, shader_params="{}"))
        self.assertIsInstance(Node.validate_inputs(pause_mode="bad_mode"), str)
        self.assertIsInstance(Node.validate_inputs(overall_strength=2.5), str)
        self.assertIsInstance(Node.validate_inputs(shader_params="{broken json"), str)

    def test_fingerprint_inputs(self):
        fp_always = Node.fingerprint_inputs(pause_mode="always", shader_params="{}")
        self.assertTrue(isinstance(fp_always, float) and math.isnan(fp_always))

        fp1 = Node.fingerprint_inputs(pause_mode="never", overall_strength=1.0, shader_params='{"a": 1, "b": 2}')
        fp2 = Node.fingerprint_inputs(pause_mode="never", overall_strength=1.0, shader_params='{"b":2,"a":1}')
        self.assertEqual(fp1, fp2)

    def test_pause_and_resume_roundtrip(self):
        record = {}
        custom_params = gm.default_params()
        custom_params["exposure_contrast_saturation"]["exposure"] = 1.0

        def on_send(event, data):
            def worker():
                time.sleep(0.04)
                status, _ = node_mod.handle_resume(
                    {
                        "session_id": data["session_id"],
                        "node_id": "42",
                        "params": custom_params,
                    }
                )
                record["status"] = status

            threading.Thread(target=worker, daemon=True).start()

        FAKE_SERVER.on_send = on_send
        result = _run(image=torch.full((1, 32, 32, 3), 0.25))
        graded, grading_json = _outputs(result)

        self.assertEqual(record.get("status"), 200)
        self.assertEqual(len(FAKE_SERVER.sent), 1)
        self.assertEqual(FAKE_SERVER.sent[0][0], "duffy-grading-pause")
        self.assertAlmostEqual(float(graded.mean()), 0.5, places=3)

        parsed_out = json.loads(grading_json)
        self.assertTrue(parsed_out["paused"])
        self.assertEqual(node_mod.PENDING_GRADING_SESSIONS, {})

    def test_on_input_change_skips_when_signature_matches(self):
        img = torch.full((1, 24, 24, 3), 0.3)
        sig = gm.tensor_signature(img, None)
        saved = gm.default_params()
        saved["input_signature"] = sig
        _run(image=img, pause_mode="on_input_change", shader_params=json.dumps(saved))
        self.assertEqual(FAKE_SERVER.sent, [])

    def test_interrupt_cleans_up_session(self):
        def on_send(_event, _data):
            def worker():
                time.sleep(0.05)
                _FakeModelManagement.interrupted = True

            threading.Thread(target=worker, daemon=True).start()

        FAKE_SERVER.on_send = on_send
        with self.assertRaises(_Interrupted):
            _run()
        self.assertEqual(node_mod.PENDING_GRADING_SESSIONS, {})


def _make_3d_cube_text(size: int, fn, title: str = "Test LUT", domain_min=(0.0, 0.0, 0.0), domain_max=(1.0, 1.0, 1.0)) -> str:
    lines = [
        f'TITLE "{title}"',
        f"LUT_3D_SIZE {size}",
        f"DOMAIN_MIN {domain_min[0]} {domain_min[1]} {domain_min[2]}",
        f"DOMAIN_MAX {domain_max[0]} {domain_max[1]} {domain_max[2]}",
    ]
    denom = float(size - 1)
    for b in range(size):
        for g in range(size):
            for r in range(size):
                rr, gg, bb = fn(r / denom, g / denom, b / denom)
                lines.append(f"{rr:.6f} {gg:.6f} {bb:.6f}")
    return "\n".join(lines) + "\n"


def _make_1d_cube_text(size: int, fn, title: str = "Test 1D LUT") -> str:
    lines = [
        f'TITLE "{title}"',
        f"LUT_1D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    denom = float(size - 1)
    for i in range(size):
        rr, gg, bb = fn(i / denom)
        lines.append(f"{rr:.6f} {gg:.6f} {bb:.6f}")
    return "\n".join(lines) + "\n"


class TestCubeLUTAndFilters(unittest.TestCase):
    def setUp(self):
        gf.clear_lut_cache()
        self.tmp_luts = Path(tempfile.mkdtemp(prefix="duffy_luts_test_"))

    def tearDown(self):
        gf.clear_lut_cache()
        shutil.rmtree(self.tmp_luts, ignore_errors=True)

    def test_bit_exact_identity_when_lut_disabled_or_zero_strength(self):
        img = torch.rand(2, 27, 35, 3)
        cube_path = self.tmp_luts / "Custom" / "SwapRB.cube"
        cube_path.parent.mkdir(parents=True, exist_ok=True)
        cube_path.write_text(_make_3d_cube_text(5, lambda r, g, b: (b, g, r)), encoding="utf-8")

        base_params = gm.default_params()
        out_base = gm.apply_grading_batch(img, base_params, luts_dir=self.tmp_luts)
        self.assertTrue(torch.equal(out_base, img.clamp(0.0, 1.0)))

        # Disabled LUT with path set -> still bit-exact identity
        disabled_params = gm.default_params()
        disabled_params["lut"] = {"enabled": False, "path": "Custom/SwapRB.cube", "strength": 1.0, "placement": "post"}
        self.assertTrue(gm.is_identity_params(disabled_params))
        out_disabled = gm.apply_grading_batch(img, disabled_params, luts_dir=self.tmp_luts)
        self.assertTrue(torch.equal(out_disabled, out_base))

        # Enabled LUT with strength=0.0 -> still bit-exact identity
        zero_params = gm.default_params()
        zero_params["lut"] = {"enabled": True, "path": "Custom/SwapRB.cube", "strength": 0.0, "placement": "post"}
        self.assertTrue(gm.is_identity_params(zero_params))
        out_zero = gm.apply_grading_batch(img, zero_params, luts_dir=self.tmp_luts)
        self.assertTrue(torch.equal(out_zero, out_base))

    def test_legacy_v1_payload_without_lut_or_filters_keys(self):
        legacy_payload = {
            "version": 1,
            "curves": gm.default_curves(),
            "white_balance": {"temperature": 0.2, "tint": 0.0},
            "exposure_contrast_saturation": {
                "exposure": 0.25,
                "contrast": 1.1,
                "saturation": 1.0,
                "vibrance": 0.0,
                "hue_shift": 0.0,
            },
            "shadows_highlights": {"shadows": 0.0, "highlights": 0.0},
            "lift_gamma_gain": {"lift": 0.0, "gamma": 1.0, "gain": 1.0},
            "gradient_map": {
                "enabled": False,
                "stops": [{"offset": 0.0, "color": "#000000"}, {"offset": 1.0, "color": "#ffffff"}],
                "blending_mode": "Normal",
                "opacity": 1.0,
            },
            "bloom": {"intensity": 0.0, "threshold": 0.8, "radius": 2.0},
            "chromatic_aberration": 0.0,
            "sharpen": 0.0,
            "vignette_intensity": 0.0,
            "film_grain": 0.0,
        }
        parsed = gm.parse_saved_params(json.dumps(legacy_payload))
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["lut"]["enabled"], False)
        self.assertEqual(parsed["lut"]["path"], "")
        self.assertEqual(parsed["filters"]["enabled"], False)

        img = torch.full((1, 16, 16, 3), 0.35)
        out = gm.apply_grading_batch(img, parsed)
        self.assertEqual(tuple(out.shape), (1, 16, 16, 3))
        self.assertTrue(torch.isfinite(out).all())

    def test_3d_lut_identity_swap_domain_and_1d_lut(self):
        # 1. Identity 3D cube matches input accurately
        id_file = self.tmp_luts / "Identity.cube"
        id_file.write_text(_make_3d_cube_text(9, lambda r, g, b: (r, g, b), title="Identity"), encoding="utf-8")
        img = torch.rand(1, 20, 24, 3)
        p_id = gm.default_params()
        p_id["lut"] = {"enabled": True, "path": "Identity.cube", "strength": 1.0, "placement": "post"}
        out_id = gm.apply_grading_batch(img, p_id, luts_dir=self.tmp_luts)
        torch.testing.assert_close(out_id, img, atol=1e-5, rtol=0)

        # 2. R <-> B swap 3D cube confirms exact Adobe R-fastest axis ordering
        swap_file = self.tmp_luts / "SwapRB.cube"
        swap_file.write_text(_make_3d_cube_text(5, lambda r, g, b: (b, g, r), title="SwapRB"), encoding="utf-8")
        rgb_test = torch.tensor([[[[0.9, 0.4, 0.1], [0.2, 0.8, 0.6]]]], dtype=torch.float32)
        p_swap = gm.default_params()
        p_swap["lut"] = {"enabled": True, "path": "SwapRB.cube", "strength": 1.0, "placement": "post"}
        out_swap = gm.apply_grading_batch(rgb_test, p_swap, luts_dir=self.tmp_luts)
        expected_swap = torch.tensor([[[[0.1, 0.4, 0.9], [0.6, 0.8, 0.2]]]], dtype=torch.float32)
        torch.testing.assert_close(out_swap, expected_swap, atol=1e-5, rtol=0)

        # 3. Half strength blends 50/50
        p_half = gm.default_params()
        p_half["lut"] = {"enabled": True, "path": "SwapRB.cube", "strength": 0.5, "placement": "post"}
        out_half = gm.apply_grading_batch(rgb_test, p_half, luts_dir=self.tmp_luts)
        torch.testing.assert_close(out_half, 0.5 * rgb_test + 0.5 * expected_swap, atol=1e-5, rtol=0)

        # 4. Custom DOMAIN_MIN / DOMAIN_MAX
        dom_file = self.tmp_luts / "CustomDomain.cube"
        dom_file.write_text(
            _make_3d_cube_text(5, lambda r, g, b: (r, g, b), domain_min=(0.2, 0.2, 0.2), domain_max=(0.8, 0.8, 0.8)),
            encoding="utf-8",
        )
        mid = torch.full((1, 4, 4, 3), 0.5)
        p_dom = gm.default_params()
        p_dom["lut"] = {"enabled": True, "path": "CustomDomain.cube", "strength": 1.0, "placement": "post"}
        out_dom = gm.apply_grading_batch(mid, p_dom, luts_dir=self.tmp_luts)
        torch.testing.assert_close(out_dom, mid, atol=1e-5, rtol=0)

        # 5. 1D .cube LUT (invert)
        lut1d_file = self.tmp_luts / "Invert1D.cube"
        lut1d_file.write_text(_make_1d_cube_text(17, lambda v: (1.0 - v, 1.0 - v, 1.0 - v)), encoding="utf-8")
        p_1d = gm.default_params()
        p_1d["lut"] = {"enabled": True, "path": "Invert1D.cube", "strength": 1.0, "placement": "post"}
        out_1d = gm.apply_grading_batch(rgb_test, p_1d, luts_dir=self.tmp_luts)
        torch.testing.assert_close(out_1d, 1.0 - rgb_test, atol=1e-5, rtol=0)

    def test_pre_vs_post_lut_placement(self):
        # Non-linear LUT (square) behaves differently before vs after exposure boost
        sq_file = self.tmp_luts / "Square.cube"
        sq_file.write_text(_make_3d_cube_text(9, lambda r, g, b: (r * r, g * g, b * b)), encoding="utf-8")
        img = torch.full((1, 8, 8, 3), 0.4)

        p_post = gm.default_params()
        p_post["exposure_contrast_saturation"]["exposure"] = 1.0  # 0.4 -> 0.8, then 0.8^2 = 0.64
        p_post["lut"] = {"enabled": True, "path": "Square.cube", "strength": 1.0, "placement": "post"}

        p_pre = gm.default_params()
        p_pre["exposure_contrast_saturation"]["exposure"] = 1.0  # 0.4^2 = 0.16, then *2 = 0.32
        p_pre["lut"] = {"enabled": True, "path": "Square.cube", "strength": 1.0, "placement": "pre"}

        out_post = gm.apply_grading_batch(img, p_post, luts_dir=self.tmp_luts)
        out_pre = gm.apply_grading_batch(img, p_pre, luts_dir=self.tmp_luts)
        self.assertAlmostEqual(float(out_post.mean()), 0.64, places=2)
        self.assertAlmostEqual(float(out_pre.mean()), 0.32, places=2)

    def test_binary_dlut_serialization_roundtrip(self):
        cube_file = self.tmp_luts / "Pack.cube"
        cube_file.write_text(
            _make_3d_cube_text(5, lambda r, g, b: (r, g, b), title="Pack Test", domain_min=(0.1, 0.2, 0.3), domain_max=(0.9, 0.8, 0.7)),
            encoding="utf-8",
        )
        lut = gf.load_cube_lut("Pack.cube", luts_dir=self.tmp_luts)
        blob = gf.serialize_lut_binary(lut)
        self.assertEqual(len(blob), 48 + (5 ** 3) * 3 * 4)

        magic, version, lut_type, size, dmin0, dmin1, dmin2, dmax0, dmax1, dmax2 = gf.DLUT_HEADER_STRUCT.unpack_from(blob, 0)
        self.assertEqual(magic, b"DLUT")
        self.assertEqual(version, 1)
        self.assertEqual(lut_type, 3)
        self.assertEqual(size, 5)
        self.assertAlmostEqual(dmin0, 0.1, places=5)
        self.assertAlmostEqual(dmax2, 0.7, places=5)
        arr = np.frombuffer(blob, dtype="<f4", offset=48).reshape((5, 5, 5, 3))
        np.testing.assert_allclose(arr, lut.table, atol=1e-6)

    def test_dynamic_discovery_supports_future_additions_and_cache_invalidation(self):
        # Initial empty dir
        cat0 = gf.discover_luts(luts_dir=self.tmp_luts)
        self.assertTrue(cat0["luts_dir_exists"])
        self.assertEqual(cat0["count"], 0)

        # Drop a new .cube file in a brand-new nested folder at runtime
        new_file = self.tmp_luts / "Cinema" / "2026 Pack" / "Kodak 2383.cube"
        new_file.parent.mkdir(parents=True, exist_ok=True)
        new_file.write_text(_make_3d_cube_text(5, lambda r, g, b: (r, g, b), title="Kodak 2383"), encoding="utf-8")

        cat1 = gf.discover_luts(luts_dir=self.tmp_luts)
        self.assertEqual(cat1["count"], 1)
        self.assertEqual(cat1["items"][0]["id"], "Cinema/2026 Pack/Kodak 2383.cube")
        self.assertEqual(cat1["items"][0]["category"], "Cinema/2026 Pack")
        self.assertEqual(cat1["items"][0]["name"], "Kodak 2383")

        sig1 = gf.lut_file_signature({"enabled": True, "path": "Cinema/2026 Pack/Kodak 2383.cube", "strength": 1.0}, luts_dir=self.tmp_luts)
        lut1 = gf.load_cube_lut("Cinema/2026 Pack/Kodak 2383.cube", luts_dir=self.tmp_luts)
        self.assertEqual(lut1.size, 5)

        # Overwrite the same file with a different LUT size and updated mtime -> cache & signature update
        time.sleep(0.02)
        new_file.write_text(_make_3d_cube_text(7, lambda r, g, b: (b, g, r), title="Kodak 2383 v2"), encoding="utf-8")
        sig2 = gf.lut_file_signature({"enabled": True, "path": "Cinema/2026 Pack/Kodak 2383.cube", "strength": 1.0}, luts_dir=self.tmp_luts)
        self.assertNotEqual(sig1, sig2)
        lut2 = gf.load_cube_lut("Cinema/2026 Pack/Kodak 2383.cube", luts_dir=self.tmp_luts)
        self.assertEqual(lut2.size, 7)
        self.assertEqual(lut2.title, "Kodak 2383 v2")

    def test_security_rejects_path_traversal_and_non_cube(self):
        bad_ids = [
            "",
            "../outside.cube",
            "Apple/../../secret.cube",
            "/etc/passwd.cube",
            "C:/Windows/win.ini",
            "C:\\Windows\\test.cube",
            "Apple/test.txt",
            "Apple/bad\x00.cube",
            "Apple/./test.cube",
        ]
        for bad in bad_ids:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    gf.resolve_lut_path(bad, luts_dir=self.tmp_luts)
                status, body, _ = node_mod.handle_get_lut(bad, luts_dir=self.tmp_luts)
                self.assertEqual(status, 400)
                self.assertIsInstance(body, dict)

        # Non-existent but syntactically valid LUT returns 404 cleanly
        status, body, _ = node_mod.handle_get_lut("Missing/NotHere.cube", luts_dir=self.tmp_luts)
        self.assertEqual(status, 404)
        self.assertIsInstance(body, dict)

    def test_missing_lut_degrades_gracefully_with_warning(self):
        img = torch.full((1, 16, 16, 3), 0.4)
        params = gm.default_params()
        params["lut"] = {"enabled": True, "path": "DoesNotExist/Ghost.cube", "strength": 1.0, "placement": "post"}
        warnings: list[str] = []
        out = gm.apply_grading_batch(img, params, luts_dir=self.tmp_luts, warnings_out=warnings)
        torch.testing.assert_close(out, img, atol=1e-6, rtol=0)
        self.assertEqual(len(warnings), 1)
        self.assertIn("Ghost.cube", warnings[0])

    def test_batch_odd_dimensions_rgba_grayscale_and_real_luts_collection(self):
        # Verify real repository luts/ directory discovery & execution
        real_dir = Path(ROOT) / "luts"
        if not real_dir.is_dir():
            self.skipTest("Repository luts/ directory not present.")

        status, catalog = node_mod.handle_list_luts(luts_dir=real_dir)
        self.assertEqual(status, 200)
        self.assertTrue(catalog["luts_dir_exists"])
        self.assertGreater(catalog["count"], 0)
        self.assertGreater(len(catalog["categories"]), 0)

        sample_id = catalog["items"][0]["id"]
        st_lut, blob, headers = node_mod.handle_get_lut(sample_id, luts_dir=real_dir)
        self.assertEqual(st_lut, 200)
        self.assertIsInstance(blob, bytes)
        self.assertTrue(blob.startswith(b"DLUT"))
        self.assertEqual(headers["X-LUT-Type"], "3d")

        # Odd dimensions + batch + RGBA + mask + grayscale
        params = gm.default_params()
        params["lut"] = {"enabled": True, "path": sample_id, "strength": 0.85, "placement": "post"}

        odd_batch = torch.rand(2, 37, 53, 3)
        out_odd = gm.apply_grading_batch(odd_batch, params, luts_dir=real_dir)
        self.assertEqual(tuple(out_odd.shape), (2, 37, 53, 3))
        self.assertTrue(torch.isfinite(out_odd).all())
        self.assertGreaterEqual(float(out_odd.min()), 0.0)
        self.assertLessEqual(float(out_odd.max()), 1.0)

        rgba = torch.rand(1, 31, 47, 4)
        rgba[..., 3] = 0.6
        out_rgba = gm.apply_grading_batch(rgba, params, luts_dir=real_dir)
        self.assertEqual(tuple(out_rgba.shape), (1, 31, 47, 4))
        torch.testing.assert_close(out_rgba[..., 3], rgba[..., 3], atol=1e-6, rtol=0)

        gray = torch.rand(1, 24, 24, 1)
        out_gray = gm.apply_grading_batch(gray, params, luts_dir=real_dir)
        self.assertEqual(tuple(out_gray.shape), (1, 24, 24, 1))
        self.assertTrue(torch.isfinite(out_gray).all())


class TestPhase3FinishingFilters(unittest.TestCase):
    def test_filter_bypass_and_validation_clamping(self):
        img = torch.rand(1, 32, 32, 3)

        # Enabled=True with all neutral strengths is still bit-exact identity
        p_neutral = gm.default_params()
        p_neutral["filters"]["enabled"] = True
        self.assertTrue(gm.is_identity_params(p_neutral))
        out_neutral = gm.apply_grading_batch(img, p_neutral)
        self.assertTrue(torch.equal(out_neutral, img.clamp(0.0, 1.0)))

        # Active filters with enabled=False or master_strength=0.0 are bit-exact identity
        p_off = gm.default_params()
        p_off["filters"]["enabled"] = False
        p_off["filters"]["split_toning"]["strength"] = 0.8
        p_off["filters"]["film_finish"]["vintage_fade"] = 0.6
        p_off["filters"]["halation"]["intensity"] = 1.0
        self.assertTrue(gm.is_identity_params(p_off))
        self.assertTrue(torch.equal(gm.apply_grading_batch(img, p_off), out_neutral))

        p_zero_master = gm.default_params()
        p_zero_master["filters"]["enabled"] = True
        p_zero_master["filters"]["master_strength"] = 0.0
        p_zero_master["filters"]["film_finish"]["bleach_bypass"] = 1.0
        self.assertTrue(gm.is_identity_params(p_zero_master))
        self.assertTrue(torch.equal(gm.apply_grading_batch(img, p_zero_master), out_neutral))

        # Validation clamps out-of-range values and sanitizes bad modes/colors
        validated = gf.validate_filters_params(
            {
                "enabled": True,
                "master_strength": 5.0,
                "split_toning": {"shadow_color": "not-hex", "highlight_color": "#ABC", "balance": -9.0, "strength": 2.5},
                "film_finish": {"vintage_fade": -1.0, "bleach_bypass": 99.0},
                "halation": {"intensity": 9.0, "threshold": 0.1, "radius_pct": 50.0, "warmth": -2.0},
                "diffusion": {"intensity": 3.0, "radius_pct": 0.01, "mode": "bogus_mode"},
                "detail": {"clarity": 5.0, "usm_amount": 9.0, "usm_radius_pct": 9.0, "usm_threshold": 5.0},
            }
        )
        self.assertEqual(validated["master_strength"], 1.0)
        self.assertEqual(validated["split_toning"]["shadow_color"], "#1e3a5f")
        self.assertEqual(validated["split_toning"]["highlight_color"], "#aabbcc")
        self.assertEqual(validated["split_toning"]["balance"], -1.0)
        self.assertEqual(validated["split_toning"]["strength"], 1.0)
        self.assertEqual(validated["film_finish"]["vintage_fade"], 0.0)
        self.assertEqual(validated["film_finish"]["bleach_bypass"], 1.0)
        self.assertEqual(validated["halation"]["intensity"], 1.5)
        self.assertEqual(validated["halation"]["threshold"], 0.5)
        self.assertEqual(validated["halation"]["radius_pct"], 4.0)
        self.assertEqual(validated["diffusion"]["mode"], "pro_mist")
        self.assertEqual(validated["detail"]["clarity"], 1.0)
        self.assertEqual(validated["detail"]["usm_amount"], 2.0)

    def test_split_toning_and_film_finish(self):
        # Gradient from dark shadows (0.15) to bright highlights (0.85)
        img = torch.zeros(1, 16, 16, 3)
        img[:, :8, :, :] = 0.2   # shadow region
        img[:, 8:, :, :] = 0.8   # highlight region

        p_st = gm.default_params()
        p_st["filters"]["enabled"] = True
        p_st["filters"]["split_toning"] = {
            "shadow_color": "#0000ff",
            "highlight_color": "#ff0000",
            "balance": 0.0,
            "strength": 1.0,
        }
        out_st = gm.apply_grading_batch(img, p_st)
        # Shadow region becomes bluer than red; highlight region becomes redder than blue
        self.assertGreater(float(out_st[0, 2, 2, 2]), float(out_st[0, 2, 2, 0]))
        self.assertGreater(float(out_st[0, 12, 12, 0]), float(out_st[0, 12, 12, 2]))

        # Vintage fade lifts pure black above 0.0
        black = torch.zeros(1, 8, 8, 3)
        p_vf = gm.default_params()
        p_vf["filters"]["enabled"] = True
        p_vf["filters"]["film_finish"]["vintage_fade"] = 1.0
        out_vf = gm.apply_grading_batch(black, p_vf)
        self.assertGreater(float(out_vf.mean()), 0.1)

        # Bleach bypass reduces saturation on a saturated patch
        sat = torch.tensor([[[[0.9, 0.2, 0.2]]]], dtype=torch.float32).repeat(1, 8, 8, 1)
        p_bb = gm.default_params()
        p_bb["filters"]["enabled"] = True
        p_bb["filters"]["film_finish"]["bleach_bypass"] = 1.0
        out_bb = gm.apply_grading_batch(sat, p_bb)
        orig_spread = float((sat[..., 0] - sat[..., 2]).mean())
        new_spread = float((out_bb[..., 0] - out_bb[..., 2]).mean())
        self.assertLess(new_spread, orig_spread)

    def test_halation_produces_warm_red_glow_around_highlight(self):
        # Dark frame with a bright white square in the center
        img = torch.zeros(1, 64, 64, 3)
        img[:, 28:36, 28:36, :] = 1.0

        p_hal = gm.default_params()
        p_hal["filters"]["enabled"] = True
        p_hal["filters"]["halation"] = {
            "intensity": 1.0,
            "threshold": 0.7,
            "radius_pct": 3.0,
            "warmth": 0.9,
        }
        out_hal = gm.apply_grading_batch(img, p_hal)
        # Just outside the bright square (row 25, col 32), red halo should exceed blue
        halo_r = float(out_hal[0, 25, 32, 0])
        halo_b = float(out_hal[0, 25, 32, 2])
        self.assertGreater(halo_r, 0.02)
        self.assertGreater(halo_r, halo_b * 3.0)

    def test_diffusion_detail_master_blend_and_odd_rgba_safety(self):
        img = torch.rand(2, 37, 53, 4)
        img[..., 3] = 0.8

        for mode in ("pro_mist", "orton"):
            with self.subTest(mode=mode):
                p = gm.default_params()
                p["filters"]["enabled"] = True
                p["filters"]["master_strength"] = 0.75
                p["filters"]["split_toning"]["strength"] = 0.4
                p["filters"]["film_finish"]["vintage_fade"] = 0.25
                p["filters"]["film_finish"]["bleach_bypass"] = 0.2
                p["filters"]["halation"]["intensity"] = 0.6
                p["filters"]["diffusion"] = {"intensity": 0.5, "radius_pct": 2.5, "mode": mode}
                p["filters"]["detail"] = {
                    "clarity": 0.4,
                    "usm_amount": 0.6,
                    "usm_radius_pct": 0.3,
                    "usm_threshold": 0.02,
                }
                out = gm.apply_grading_batch(img, p)
                self.assertEqual(tuple(out.shape), (2, 37, 53, 4))
                self.assertTrue(torch.isfinite(out).all())
                self.assertGreaterEqual(float(out.min()), 0.0)
                self.assertLessEqual(float(out.max()), 1.0)
                # Alpha channel preserved untouched
                torch.testing.assert_close(out[..., 3], img[..., 3], atol=1e-6, rtol=0)

        # Verify master_strength=0.5 interpolates linearly between un-filtered and full-filtered
        rgb = torch.rand(1, 32, 32, 3)
        p_full = gm.default_params()
        p_full["filters"]["enabled"] = True
        p_full["filters"]["master_strength"] = 1.0
        p_full["filters"]["film_finish"]["vintage_fade"] = 0.8
        p_half = gm.default_params()
        p_half["filters"]["enabled"] = True
        p_half["filters"]["master_strength"] = 0.5
        p_half["filters"]["film_finish"]["vintage_fade"] = 0.8

        out_full = gm.apply_grading_batch(rgb, p_full)
        out_half = gm.apply_grading_batch(rgb, p_half)
        torch.testing.assert_close(out_half, 0.5 * rgb + 0.5 * out_full, atol=1e-5, rtol=0)


class TestPhase4BilateralDenoiseAndLutOverride(unittest.TestCase):
    def test_bilateral_denoise_smooths_noise_while_preserving_sharp_edge(self):
        # Construct a 64x64 step edge (left=0.2, right=0.8) plus small noise (+/- 0.04)
        gen = torch.Generator(device="cpu")
        gen.manual_seed(42)
        base = torch.full((1, 64, 64, 3), 0.2)
        base[:, :, 32:, :] = 0.8
        noise = (torch.rand((1, 64, 64, 3), generator=gen) - 0.5) * 0.08
        noisy = (base + noise).clamp(0.0, 1.0)

        p = gm.default_params()
        p["filters"]["enabled"] = True
        p["filters"]["denoise"] = {
            "strength": 1.0,
            "radius_pct": 1.0,
            "edge_threshold": 0.12,
        }
        out = gm.apply_grading_batch(noisy, p)

        # Noise variance in the flat left interior should drop substantially
        var_before = float(noisy[:, 10:54, 6:26, :].var())
        var_after = float(out[:, 10:54, 6:26, :].var())
        self.assertLess(var_after, var_before * 0.5)

        # Sharp step edge across columns 31 -> 32 must stay sharp (> 0.52 jump)
        edge_jump = float((out[:, 10:54, 32, :] - out[:, 10:54, 31, :]).mean())
        self.assertGreater(edge_jump, 0.52)

        # Zero strength is bit-exact identity
        p_zero = gm.default_params()
        p_zero["filters"]["enabled"] = True
        p_zero["filters"]["denoise"]["strength"] = 0.0
        self.assertTrue(gm.is_identity_params(p_zero))
        self.assertTrue(torch.equal(gm.apply_grading_batch(noisy, p_zero), noisy))

    def test_bilateral_denoise_clamping_and_odd_rgba(self):
        validated = gf.validate_filters_params(
            {"enabled": True, "denoise": {"strength": 9.0, "radius_pct": 99.0, "edge_threshold": 0.0001}}
        )
        self.assertEqual(validated["denoise"]["strength"], 1.0)
        self.assertEqual(validated["denoise"]["radius_pct"], 1.5)
        self.assertEqual(validated["denoise"]["edge_threshold"], 0.02)

        rgba = torch.rand(2, 33, 45, 4)
        rgba[..., 3] = 0.4
        p = gm.default_params()
        p["filters"]["enabled"] = True
        p["filters"]["denoise"] = {"strength": 0.7, "radius_pct": 0.8, "edge_threshold": 0.15}
        out = gm.apply_grading_batch(rgba, p)
        self.assertEqual(tuple(out.shape), (2, 33, 45, 4))
        self.assertTrue(torch.isfinite(out).all())
        torch.testing.assert_close(out[..., 3], rgba[..., 3], atol=1e-6, rtol=0)

    def test_lut_override_socket_resolution_security_and_execution(self):
        schema = Node.define_schema()
        ov_inputs = [inp for inp in schema.inputs if inp.id == "lut_override"]
        self.assertEqual(len(ov_inputs), 1)
        self.assertTrue(ov_inputs[0].optional)
        self.assertTrue(ov_inputs[0].force_input)

        # Path traversal rejected by validate_inputs
        self.assertIsInstance(Node.validate_inputs(lut_override="../evil.cube"), str)
        self.assertIsInstance(Node.validate_inputs(lut_override="C:/Windows/test.cube"), str)
        self.assertTrue(Node.validate_inputs(lut_override="none"))

        # Fingerprint distinguishes different lut_override values
        fp_a = Node.fingerprint_inputs(pause_mode="never", shader_params="{}", lut_override="Apple/Apple Black.cube")
        fp_b = Node.fingerprint_inputs(pause_mode="never", shader_params="{}", lut_override="Apple/Apple Mono.cube")
        fp_none = Node.fingerprint_inputs(pause_mode="never", shader_params="{}", lut_override="none")
        self.assertNotEqual(fp_a, fp_b)
        self.assertNotEqual(fp_a, fp_none)

        # Execution with real luts/ collection via shorthand name and "none" disable
        real_dir = Path(ROOT) / "luts"
        if not (real_dir / "Apple" / "Apple Mono.cube").is_file():
            self.skipTest("Apple/Apple Mono.cube not present.")

        colored = torch.tensor([[[[0.9, 0.2, 0.1]]]], dtype=torch.float32).repeat(1, 16, 16, 1)
        res_mono = _run(image=colored, pause_mode="never", shader_params="{}", lut_override="Apple Mono")
        graded_mono, json_mono = _outputs(res_mono)
        # Apple Mono converts saturated red to monochrome (R ~ G ~ B)
        self.assertLess(float((graded_mono[..., 0] - graded_mono[..., 2]).abs().mean()), 0.05)
        parsed_mono = json.loads(json_mono)
        self.assertEqual(parsed_mono["lut"]["path"], "Apple/Apple Mono.cube")
        self.assertTrue(parsed_mono["lut"]["enabled"])

        # "none" disables a saved LUT cleanly
        saved_with_lut = gm.default_params()
        saved_with_lut["lut"] = {"enabled": True, "path": "Apple/Apple Mono.cube", "strength": 1.0, "placement": "post"}
        res_off = _run(
            image=colored,
            pause_mode="never",
            shader_params=json.dumps(saved_with_lut),
            lut_override="none",
        )
        graded_off, json_off = _outputs(res_off)
        torch.testing.assert_close(graded_off, colored, atol=1e-5, rtol=0)
        self.assertFalse(json.loads(json_off)["lut"]["enabled"])


if __name__ == "__main__":
    unittest.main()
