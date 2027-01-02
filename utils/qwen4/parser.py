"""Conflict-free Qwen4 Jinja template arguments and 4-case reasoning/response parser."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

VALID_REASONING_EFFORTS: tuple[str, ...] = ("off", "low", "high", "xhigh")
_OPEN_THINK_TAG = "<think>"
_CLOSE_THINK_TAG = "</think>"


def build_template_args(reasoning_effort: str) -> dict[str, Any]:
    """Validate Qwen4's strict ``reasoning_effort`` vocabulary and return conflict-free Jinja args.

    Qwen4's embedded Jinja template accepts ONLY ``off``, ``low``, ``high``, or
    ``xhigh``, and raises an exception if ``enable_thinking`` conflicts with
    ``reasoning_effort``. ``preserve_thinking`` is always ``False`` for
    stateless single-turn ComfyUI executions.
    """
    if not isinstance(reasoning_effort, str):
        raise ValueError(
            f"reasoning_effort must be a string in {VALID_REASONING_EFFORTS}, "
            f"got {type(reasoning_effort).__name__}."
        )
    effort = reasoning_effort.strip().lower()
    if effort not in VALID_REASONING_EFFORTS:
        raise ValueError(
            f"Invalid Qwen4 reasoning_effort '{reasoning_effort}'. "
            f"Allowed values are strictly: {', '.join(VALID_REASONING_EFFORTS)}."
        )
    return {
        "reasoning_effort": effort,
        "enable_thinking": effort != "off",
        "preserve_thinking": False,
    }


@dataclass(frozen=True)
class ParsedQwen4Output:
    """Structured split of a Qwen4 generation turn."""

    response: str
    reasoning: str
    truncated_in_thinking: bool = False


def parse_qwen4_output(
    *,
    content: str,
    reasoning_content: str = "",
    reasoning_effort: str = "high",
    finish_reason: Optional[str] = None,
) -> ParsedQwen4Output:
    """Split Qwen4 assistant output into ``(response, reasoning, truncated_in_thinking)``.

    Ordered rules (PRD Section 5.3):
    1. **Native Structured Split**: non-empty ``reasoning_content`` returned by
       ``llama-cpp-python``'s native Qwen4 parser routes directly to
       ``reasoning`` and ``content.strip()`` to ``response``.
    2. **Leading ``<think>...</think>`` Block**: if ``content.lstrip()`` starts
       with ``<think>``, split on the **first** ``</think>`` only so literal
       ``</think>`` text quoted later inside the answer is preserved intact.
       If unclosed (no ``</think>``), mark ``truncated_in_thinking=True`` and
       return ``response=""``.
    3. **Prefilled-Open Stream (``...</think>``)**: when ``reasoning_effort != "off"``
       and ``</think>`` appears in ``content`` (without a leading ``<think>``),
       split on the **first** ``</think>`` only.
    4. **Truncation Recovery**: when ``reasoning_effort != "off"`` and
       ``finish_reason == "length"`` with no closing ``</think>``, log a clear
       warning, set ``truncated_in_thinking=True``, route the partial monologue
       to ``reasoning``, and return ``response=""`` so unfinished thinking never
       pollutes downstream CLIP/T5 prompt encoders.
    """
    raw_content = content or ""
    raw_reasoning = reasoning_content or ""
    thinking_enabled = (reasoning_effort != "off")

    # Rule 1: Native structured split
    if raw_reasoning.strip():
        clean_resp = raw_content.strip()
        clean_reason = raw_reasoning.strip()
        truncated = bool(thinking_enabled and finish_reason == "length" and not clean_resp)
        if truncated:
            logger.warning(
                "[Duffy Qwen4] Generation hit max_tokens ('length') inside thinking trace "
                "with empty final response. Increase max_tokens or reduce reasoning_budget."
            )
        return ParsedQwen4Output(
            response=clean_resp,
            reasoning=clean_reason,
            truncated_in_thinking=truncated,
        )

    stripped_leading = raw_content.lstrip()

    # Rule 2: Leading <think>...</think> block
    if stripped_leading.startswith(_OPEN_THINK_TAG):
        after_open = stripped_leading[len(_OPEN_THINK_TAG):]
        close_idx = after_open.find(_CLOSE_THINK_TAG)
        if close_idx != -1:
            reasoning_part = after_open[:close_idx].strip()
            response_part = after_open[close_idx + len(_CLOSE_THINK_TAG):].strip()
            return ParsedQwen4Output(
                response=response_part,
                reasoning=reasoning_part,
                truncated_in_thinking=False,
            )
        logger.warning(
            "[Duffy Qwen4] Unclosed <think> block detected (finish_reason=%r). "
            "Returning empty response to protect downstream prompt encoders; "
            "increase max_tokens or reduce reasoning_budget.",
            finish_reason,
        )
        return ParsedQwen4Output(
            response="",
            reasoning=after_open.strip(),
            truncated_in_thinking=True,
        )

    # Rule 3: Prefilled-open stream (... </think> final)
    if thinking_enabled and _CLOSE_THINK_TAG in raw_content:
        close_idx = raw_content.find(_CLOSE_THINK_TAG)
        reasoning_part = raw_content[:close_idx].strip()
        response_part = raw_content[close_idx + len(_CLOSE_THINK_TAG):].strip()
        return ParsedQwen4Output(
            response=response_part,
            reasoning=reasoning_part,
            truncated_in_thinking=False,
        )

    # Rule 4: Truncation recovery when thinking was enabled and hit length without closing </think>
    if thinking_enabled and finish_reason == "length":
        logger.warning(
            "[Duffy Qwen4] Generation exhausted max_tokens (finish_reason='length') before "
            "closing </think>. Returning empty response to protect downstream CLIP/T5 encoders; "
            "increase max_tokens or lower reasoning_budget."
        )
        return ParsedQwen4Output(
            response="",
            reasoning=raw_content.strip(),
            truncated_in_thinking=True,
        )

    # Direct clean response (thinking off, or thinking skipped without closing tag on normal stop)
    return ParsedQwen4Output(
        response=raw_content.strip(),
        reasoning="",
        truncated_in_thinking=False,
    )
