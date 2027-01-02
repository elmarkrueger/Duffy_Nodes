"""Model, mmproj, and PLE n-gram shard discovery for Qwen4-35B-A3B.

Scans all directories registered under ComfyUI's ``LLM`` folder key, enforces
strict path-traversal protection, partitions primary GGUF checkpoints from
mmproj projectors and PLE shards, and implements the deterministic 3-step split
resolution sequence for ``-00001-of-00002.gguf`` + ``model_shards/`` layouts.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Optional

import folder_paths

logger = logging.getLogger(__name__)

EMPTY_MODEL_PLACEHOLDER = "(no .gguf models in models/LLM)"
AUTO_OPTION = "auto"
DISABLED_OPTION = "disabled"
NONE_OPTION = "none"

_SHARD_SUBDIRS = frozenset({"model_shards", "ngram", "engram"})
_SPLIT_RE = re.compile(r"^(?P<prefix>.+)-(?P<idx>\d{5})-of-(?P<total>\d{5})\.gguf$", re.IGNORECASE)
_PLE_TOKEN_RE = re.compile(r"(ngram|engram|(^|[-_.])ple([-_.]|$))", re.IGNORECASE)
_DRAFT_TOKEN_RE = re.compile(r"(^|[-_.])(mtp|dflash)([-_.]|$)", re.IGNORECASE)


def ensure_llm_folder_registered() -> str:
    """Register ``models/LLM`` under ComfyUI's ``LLM`` folder key (preserving extra paths)."""
    llm_dir = os.path.join(folder_paths.models_dir, "LLM")
    os.makedirs(llm_dir, exist_ok=True)

    folder_paths.add_model_folder_path("LLM", llm_dir)
    if "LLM" in folder_paths.folder_names_and_paths:
        paths, extensions = folder_paths.folder_names_and_paths["LLM"]
        if isinstance(extensions, set):
            extensions.add(".gguf")
        else:
            folder_paths.folder_names_and_paths["LLM"] = (paths, set(extensions) | {".gguf"})
    return llm_dir


def get_llm_search_roots(roots: Optional[list[str]] = None) -> list[str]:
    """Return all existing directories registered under ``folder_paths`` key ``LLM``."""
    if roots is not None:
        raw_roots = list(roots)
    else:
        ensure_llm_folder_registered()
        try:
            raw_roots = list(folder_paths.get_folder_paths("LLM"))
        except Exception:
            raw_roots = [os.path.join(folder_paths.models_dir, "LLM")]

    deduped: list[str] = []
    seen: set[str] = set()
    for root in raw_roots:
        if not root or not os.path.isdir(root):
            continue
        real = os.path.realpath(root)
        key = os.path.normcase(real)
        if key not in seen:
            seen.add(key)
            deduped.append(real)
    return deduped


def is_safe_relpath(rel_path: str) -> bool:
    """Return True iff ``rel_path`` is a safe relative path without traversal or drive prefixes."""
    if not isinstance(rel_path, str):
        return False
    stripped = rel_path.strip()
    if not stripped or stripped in (EMPTY_MODEL_PLACEHOLDER, AUTO_OPTION, DISABLED_OPTION, NONE_OPTION):
        return False
    if "\x00" in stripped:
        return False
    if stripped.startswith(("/", "\\")):
        return False
    if ":" in stripped:
        return False

    normalized = stripped.replace("\\", "/")
    parts = normalized.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            return False
    return True


def resolve_safe_llm_path(rel_path: str, roots: Optional[list[str]] = None) -> Optional[str]:
    """Safely resolve a relative path against all allowlisted ``LLM`` base directories."""
    if not is_safe_relpath(rel_path):
        return None

    search_roots = get_llm_search_roots(roots)
    rel_native = rel_path.replace("/", os.sep)

    for base in search_roots:
        real_base = os.path.realpath(base)
        candidate = os.path.realpath(os.path.join(real_base, rel_native))
        try:
            if os.path.commonpath([real_base, candidate]) != real_base:
                continue
        except ValueError:
            continue
        if os.path.isfile(candidate):
            return candidate
    return None


def _model_sort_key(rel_path: str) -> tuple[int, int, str]:
    """Prioritize Qwen4-35B-A3B checkpoints at the top of the primary dropdown."""
    lower = rel_path.lower()
    is_qwen4_35b = 0 if "qwen4-35b" in lower else (1 if "qwen4" in lower else 2)
    is_iq3_xxs = 0 if "iq3_xxs" in lower else 1
    return (is_qwen4_35b, is_iq3_xxs, lower)


def _mmproj_sort_key(rel_path: str) -> tuple[int, int, str]:
    """Prioritize Qwen4 BF16 -> F16 -> Q8_0 -> F32 mmproj files."""
    lower = os.path.basename(rel_path).lower()
    is_qwen4 = 0 if "qwen4" in rel_path.lower() else 1
    if "bf16" in lower:
        prec = 0
    elif "f16" in lower:
        prec = 1
    elif "q8_0" in lower:
        prec = 2
    elif "f32" in lower:
        prec = 3
    else:
        prec = 4
    return (is_qwen4, prec, rel_path.lower())


def _ple_sort_key(rel_path: str) -> tuple[int, int, str]:
    """Prioritize Q8_0 -> BF16 -> F16 PLE/n-gram shards."""
    lower = os.path.basename(rel_path).lower()
    is_qwen4 = 0 if "qwen4" in rel_path.lower() else 1
    if "q8_0" in lower:
        prec = 0
    elif "bf16" in lower:
        prec = 1
    elif "f16" in lower:
        prec = 2
    else:
        prec = 3
    return (is_qwen4, prec, rel_path.lower())


def discover_qwen4_artifacts(
    roots: Optional[list[str]] = None,
) -> tuple[list[str], list[str], list[str]]:
    """Scan all ``LLM`` roots and return ``(models, mmprojs, ple_shards)`` dropdown lists."""
    search_roots = get_llm_search_roots(roots)
    models_seen: dict[str, str] = {}
    mmprojs_seen: dict[str, str] = {}
    ple_seen: dict[str, str] = {}

    for root in search_roots:
        for dirpath, _dirnames, filenames in os.walk(root):
            for fname in filenames:
                if not fname.lower().endswith(".gguf"):
                    continue
                full_path = os.path.join(dirpath, fname)
                rel = os.path.relpath(full_path, root).replace("\\", "/")
                if not is_safe_relpath(rel):
                    continue

                norm_key = rel.lower()
                fname_lower = fname.lower()
                parent_parts = {p.lower() for p in Path(rel).parts[:-1]}

                if "imatrix" in fname_lower:
                    continue

                if "mmproj" in fname_lower:
                    mmprojs_seen.setdefault(norm_key, rel)
                    continue

                if parent_parts.intersection(_SHARD_SUBDIRS) or _PLE_TOKEN_RE.search(fname_lower):
                    ple_seen.setdefault(norm_key, rel)
                    continue

                if _DRAFT_TOKEN_RE.search(fname_lower):
                    continue

                split_match = _SPLIT_RE.match(fname)
                if split_match and int(split_match.group("idx")) >= 2:
                    continue

                models_seen.setdefault(norm_key, rel)

    models = sorted(models_seen.values(), key=_model_sort_key)
    mmprojs = [AUTO_OPTION, DISABLED_OPTION] + sorted(mmprojs_seen.values(), key=_mmproj_sort_key)
    ple_shards = [AUTO_OPTION, NONE_OPTION] + sorted(ple_seen.values(), key=_ple_sort_key)

    if not models:
        models = [EMPTY_MODEL_PLACEHOLDER]
    return models, mmprojs, ple_shards


def resolve_mmproj_path(
    primary_gguf_path: str,
    mmproj_name: str = AUTO_OPTION,
    roots: Optional[list[str]] = None,
) -> Optional[str]:
    """Resolve the vision projector ``.gguf`` path for ``primary_gguf_path``."""
    choice = (mmproj_name or AUTO_OPTION).strip()
    if choice == DISABLED_OPTION:
        return None

    if choice == AUTO_OPTION:
        model_dir = Path(primary_gguf_path).resolve().parent
        if not model_dir.is_dir():
            return None
        candidates = [
            p for p in model_dir.iterdir()
            if p.is_file() and p.suffix.lower() == ".gguf" and "mmproj" in p.name.lower()
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda p: _mmproj_sort_key(p.name))
        return str(candidates[0])

    resolved = resolve_safe_llm_path(choice, roots=roots)
    if resolved is None:
        raise FileNotFoundError(
            f"Selected mmproj file '{choice}' could not be resolved safely inside models/LLM."
        )
    return resolved


def resolve_ple_shards(
    primary_gguf_path: str,
    ple_shard_name: str = AUTO_OPTION,
    roots: Optional[list[str]] = None,
) -> Optional[list[str]]:
    """Execute the deterministic 3-step PLE shard resolution sequence.

    1. Sibling split check: if ``-00001-of-NNNNN.gguf`` has a sibling
       ``-00002-of-NNNNN.gguf`` in the same directory, return ``None`` so
       ``llama.cpp`` resolves native splits without duplicate entries.
    2. External PLE discovery: search ``model_shards/``, ``ngram/``,
       ``engram/``, and the primary folder for ``*ngram*`` / ``*engram*`` /
       ``*ple*`` ``.gguf`` files (preferring ``Q8_0`` -> ``BF16`` -> others)
       and return ``[resolved_ple_path]``.
    3. Pre-flight integrity guard: if the primary filename is a multi-part
       split (``-00001-of-0000[2-9]``) and neither sibling nor external PLE
       shard exists, raise an actionable ``FileNotFoundError`` with an
       ``mklink /H`` hardlink hint before initializing CUDA.
    """
    choice = (ple_shard_name or AUTO_OPTION).strip()
    if choice == NONE_OPTION:
        return None

    if choice != AUTO_OPTION:
        resolved = resolve_safe_llm_path(choice, roots=roots)
        if resolved is None:
            raise FileNotFoundError(
                f"Selected PLE/n-gram shard '{choice}' could not be resolved safely inside models/LLM."
            )
        return [resolved]

    primary = Path(primary_gguf_path).resolve()
    model_dir = primary.parent
    split_match = _SPLIT_RE.match(primary.name)
    is_primary_split = bool(split_match and int(split_match.group("idx")) == 1 and int(split_match.group("total")) >= 2)

    # Step 1: Sibling split check (-00002-of-NNNNN.gguf in same directory)
    if is_primary_split and split_match is not None:
        prefix = split_match.group("prefix")
        total = split_match.group("total")
        sibling_name = f"{prefix}-00002-of-{total}.gguf"
        sibling_path = model_dir / sibling_name
        if sibling_path.is_file():
            logger.info(
                "[Duffy Qwen4] Native split sibling detected ('%s'); omitting model_shards.",
                sibling_name,
            )
            return None

    # Step 2: External PLE discovery in model_shards/, ngram/, engram/, and model_dir
    search_dirs = [
        model_dir / "model_shards",
        model_dir / "ngram",
        model_dir / "engram",
        model_dir,
    ]
    candidates: list[tuple[int, tuple[int, int, str], Path]] = []
    for dir_rank, directory in enumerate(search_dirs):
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            if not entry.is_file() or entry.suffix.lower() != ".gguf":
                continue
            try:
                if entry.resolve() == primary:
                    continue
            except OSError:
                continue
            name_lower = entry.name.lower()
            if "mmproj" in name_lower or "imatrix" in name_lower:
                continue
            if dir_rank < 3 or _PLE_TOKEN_RE.search(name_lower):
                candidates.append((dir_rank, _ple_sort_key(entry.name), entry.resolve()))

    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]))
        chosen = str(candidates[0][2])
        logger.info("[Duffy Qwen4] Resolved external PLE shard: %s", chosen)
        return [chosen]

    # Step 3: Pre-flight integrity guard for multi-split primary GGUF
    if is_primary_split and split_match is not None:
        prefix = split_match.group("prefix")
        total = split_match.group("total")
        expected_sibling = model_dir / f"{prefix}-00002-of-{total}.gguf"
        raise FileNotFoundError(
            f"Split Qwen4 primary shard '{primary.name}' requires shard 2 of {total}, but neither "
            f"sibling '{expected_sibling.name}' nor an external PLE n-gram GGUF under "
            f"'{model_dir / 'model_shards'}' was found. Place Qwen4-35B-A3B-ngram-Q8_0.gguf in "
            f"model_shards\\ or create a zero-copy NTFS hardlink:\n"
            f'  mklink /H "{expected_sibling}" "<path-to-Qwen4-35B-A3B-ngram-Q8_0.gguf>"'
        )

    return None


def file_signature(path: Optional[str]) -> tuple[str, int, int]:
    """Return a deterministic ``(real_path, mtime_ns, size)`` cache signature for a file."""
    if not path:
        return ("", -1, -1)
    try:
        real = os.path.realpath(path)
        st = os.stat(real)
        return (real, st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(path), -1, -1)
