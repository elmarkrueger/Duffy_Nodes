"""ComfyUI IMAGE tensor ingestion, lossless in-memory PNG encoding, and context guards."""

from __future__ import annotations

import base64
import io as std_io
import logging
import math
from typing import Any, Optional

import numpy as np
import torch
from PIL import Image

logger = logging.getLogger(__name__)

MAX_IMAGE_SLOTS = 4
DEFAULT_IMAGE_USER_PROMPT = "Analyze the provided image(s) according to your system instructions."
_NEUTRAL_BG_RGB = (128, 128, 128)


def collect_images(
    image_1: Optional[torch.Tensor] = None,
    image_2: Optional[torch.Tensor] = None,
    image_3: Optional[torch.Tensor] = None,
    image_4: Optional[torch.Tensor] = None,
    batch_image_policy: str = "first_frame_only",
) -> list[torch.Tensor]:
    """Collect 0..4 image frames in strict slot order applying ``batch_image_policy``."""
    raw_slots = [image_1, image_2, image_3, image_4]
    frames: list[torch.Tensor] = []

    policy = (batch_image_policy or "first_frame_only").strip()
    if policy not in ("first_frame_only", "expand_up_to_4_slots"):
        raise ValueError(f"Unsupported batch_image_policy '{batch_image_policy}'.")

    truncated_surplus = 0

    for slot_idx, tensor in enumerate(raw_slots, start=1):
        if tensor is None:
            continue
        if not isinstance(tensor, torch.Tensor):
            raise TypeError(f"image_{slot_idx} must be a torch.Tensor, got {type(tensor).__name__}.")

        if tensor.ndim == 3:
            batch = tensor.unsqueeze(0)
        elif tensor.ndim == 4:
            batch = tensor
        else:
            raise ValueError(
                f"image_{slot_idx} must have shape [H, W, C] or [B, H, W, C], got {tuple(tensor.shape)}."
            )

        batch_size = int(batch.shape[0])
        if batch_size == 0:
            continue

        if policy == "first_frame_only":
            if batch_size > 1:
                logger.info(
                    "[Duffy Qwen4] image_%d has batch size %d; taking first frame "
                    "(batch_image_policy='first_frame_only').",
                    slot_idx,
                    batch_size,
                )
            if len(frames) < MAX_IMAGE_SLOTS:
                frames.append(batch[0])
            else:
                truncated_surplus += 1
        else:  # expand_up_to_4_slots
            for b in range(batch_size):
                if len(frames) < MAX_IMAGE_SLOTS:
                    frames.append(batch[b])
                else:
                    truncated_surplus += 1

    if truncated_surplus > 0:
        logger.warning(
            "[Duffy Qwen4] Truncated %d surplus batch frame(s) beyond the %d-image limit.",
            truncated_surplus,
            MAX_IMAGE_SLOTS,
        )

    return frames


def tensor_to_png_data_uri(frame_tensor: torch.Tensor) -> tuple[str, int, int]:
    """Convert a single ``[H, W, C]`` float32 tensor into an in-memory PNG data URI.

    - Detaches to CPU and sanitizes NaN/Inf safely without mutating the input tensor.
    - Promotes ``C == 1`` grayscale to RGB.
    - Composites ``C == 4`` RGBA onto a neutral gray ``(128, 128, 128)`` backdrop.
    - Encodes lossless PNG strictly in memory (zero temp files).
    """
    if frame_tensor.ndim == 4:
        frame_tensor = frame_tensor[0]
    if frame_tensor.ndim != 3:
        raise ValueError(f"Expected 3D [H, W, C] tensor, got shape {tuple(frame_tensor.shape)}.")

    cpu_tensor = frame_tensor.detach().to(device="cpu", dtype=torch.float32)
    safe_tensor = torch.nan_to_num(cpu_tensor, nan=0.0, posinf=1.0, neginf=0.0).clamp(0.0, 1.0)
    arr = np.rint(safe_tensor.numpy() * 255.0).clip(0, 255).astype(np.uint8)

    channels = int(arr.shape[2])
    if channels == 1:
        arr = np.repeat(arr, 3, axis=2)
        pil_img = Image.fromarray(arr, mode="RGB")
    elif channels == 3:
        pil_img = Image.fromarray(arr, mode="RGB")
    elif channels == 4:
        rgba = Image.fromarray(arr, mode="RGBA")
        backdrop = Image.new("RGBA", rgba.size, (*_NEUTRAL_BG_RGB, 255))
        pil_img = Image.alpha_composite(backdrop, rgba).convert("RGB")
    elif channels > 4:
        pil_img = Image.fromarray(arr[:, :, :3], mode="RGB")
    else:
        raise ValueError(f"Unsupported channel count C={channels}; expected 1, 3, or 4.")

    width, height = pil_img.size
    buf = std_io.BytesIO()
    pil_img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}", width, height


def estimate_vision_tokens(image_dims: list[tuple[int, int]], image_max_tokens: int) -> int:
    """Estimate Qwen4 ViT visual tokens (32x32 px per token, capped by ``image_max_tokens``)."""
    cap = max(64, int(image_max_tokens))
    total = 0
    for width, height in image_dims:
        raw_tokens = math.ceil(max(1, int(width)) / 32.0) * math.ceil(max(1, int(height)) / 32.0)
        total += min(raw_tokens, cap)
    return total


def compute_safe_max_tokens(
    *,
    n_ctx: int,
    requested_max_tokens: int,
    image_dims: list[tuple[int, int]],
    image_max_tokens: int,
    system_prompt: str,
    user_prompt: str,
    safety_margin: int = 128,
) -> int:
    """Ensure ``estimated_prompt_tokens + max_tokens <= n_ctx`` (clamping to min 64 if needed)."""
    vision_tokens = estimate_vision_tokens(image_dims, image_max_tokens)
    text_chars = len(system_prompt or "") + len(user_prompt or "")
    approx_text_tokens = max(16, math.ceil(text_chars / 3.5))
    estimated_prompt = vision_tokens + approx_text_tokens + safety_margin

    requested = max(64, int(requested_max_tokens))
    if n_ctx <= 0:
        return requested

    if estimated_prompt + requested <= n_ctx:
        return requested

    safe_remainder = max(64, int(n_ctx) - estimated_prompt)
    logger.warning(
        "[Duffy Qwen4] Estimated prompt (%d tokens: %d vision + ~%d text) + max_tokens (%d) "
        "exceeds n_ctx (%d); clamping max_tokens to %d.",
        estimated_prompt,
        vision_tokens,
        approx_text_tokens,
        requested,
        n_ctx,
        safe_remainder,
    )
    return safe_remainder


def build_multimodal_messages(
    *,
    system_prompt: str,
    user_prompt: str,
    encoded_images: list[tuple[str, int, int]],
    label_multiple_images: bool = True,
) -> list[dict[str, Any]]:
    """Build OpenAI-style chat messages for 0..4 images and system/user prompts."""
    messages: list[dict[str, Any]] = []
    sys_text = (system_prompt or "").strip()
    if sys_text:
        messages.append({"role": "system", "content": sys_text})

    usr_text = (user_prompt or "").strip()
    if not encoded_images:
        messages.append({"role": "user", "content": usr_text})
        return messages

    effective_user_prompt = usr_text if usr_text else DEFAULT_IMAGE_USER_PROMPT
    content: list[dict[str, Any]] = []
    add_labels = bool(label_multiple_images) and len(encoded_images) >= 2

    for idx, (data_uri, _w, _h) in enumerate(encoded_images, start=1):
        if add_labels:
            content.append({"type": "text", "text": f"[Image {idx}]"})
        content.append({"type": "image_url", "image_url": {"url": data_uri}})

    content.append({"type": "text", "text": effective_user_prompt})
    messages.append({"role": "user", "content": content})
    return messages
