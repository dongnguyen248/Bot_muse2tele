# -*- coding: utf-8 -*-
"""
Stage D.9 — Production Video Metadata Probe & Fail-Closed QA Validator.

Safety guarantees:
- Uses `subprocess.run([...], shell=False)` with explicit timeout.
- Never executes arbitrary commands from filenames or stream metadata.
- STRICT FAIL-CLOSED: if `ffprobe` is missing, times out, fails, returns malformed
  JSON, reports invalid/zero duration, lacks a valid video stream, lacks required
  audio, has incompatible A/V duration, or matches draft/preview indicators,
  QA returns `(False, reason)` — NEVER `(True, "qa_ok_no_ffprobe")`.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from .content_strategy import (
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_MIN_DURATION_SECONDS,
)
from .muse_dispatch import is_draft_media

ALLOWED_VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".webm"})
DEFAULT_PROBE_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_AV_DRIFT_SECONDS = 2.0


def _parse_fps(raw: Any) -> float:
    text = str(raw or "").strip()
    if not text or text in ("0/0", "N/A"):
        return 0.0
    if "/" in text:
        num_s, _, den_s = text.partition("/")
        try:
            num, den = float(num_s), float(den_s)
            return round(num / den, 3) if den > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(text), 3)
    except ValueError:
        return 0.0


def probe_video_metadata(
    video_path: str | Path,
    *,
    ffprobe_bin: str | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    run_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """
    Probes actual media metadata via FFprobe using `shell=False` and an argument array.
    Always returns a structured dict; check `info.get("error")` before trusting fields.
    """
    p = Path(str(video_path or ""))
    if not p.is_file():
        return {"error": f"file_not_found:{p.name}"}
    try:
        file_size = p.stat().st_size
    except OSError as exc:
        return {"error": f"stat_error:{type(exc).__name__}"}
    if file_size <= 0:
        return {"error": "empty_file", "file_size": 0}

    exe = ffprobe_bin if ffprobe_bin is not None else (os.environ.get("FFPROBE_BIN") or shutil.which("ffprobe"))
    if not exe:
        return {"error": "ffprobe_not_found", "file_size": file_size}

    runner = run_fn or subprocess.run
    argv = [
        str(exe),
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        "-i", str(p),
    ]
    try:
        proc = runner(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=float(timeout),
        )
    except FileNotFoundError:
        return {"error": "ffprobe_not_found", "file_size": file_size}
    except subprocess.TimeoutExpired:
        return {"error": f"ffprobe_timeout_{int(timeout)}s", "file_size": file_size}
    except Exception as exc:
        return {"error": f"ffprobe_exec_error:{type(exc).__name__}", "file_size": file_size}

    if int(getattr(proc, "returncode", 1)) != 0:
        stderr = str(getattr(proc, "stderr", "") or "").strip()[:200]
        return {"error": f"ffprobe_exit_{proc.returncode}" + (f":{stderr}" if stderr else ""), "file_size": file_size}

    stdout = str(getattr(proc, "stdout", "") or "").strip()
    if not stdout:
        return {"error": "ffprobe_empty_output", "file_size": file_size}

    try:
        data = json.loads(stdout)
    except (ValueError, TypeError):
        return {"error": "ffprobe_invalid_json", "file_size": file_size}

    if not isinstance(data, dict):
        return {"error": "ffprobe_malformed_payload", "file_size": file_size}

    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    streams = data.get("streams") if isinstance(data.get("streams"), list) else []
    v_streams = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"]
    a_streams = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]
    v0 = v_streams[0] if v_streams else {}
    a0 = a_streams[0] if a_streams else {}

    def _safe_float(val: Any) -> float:
        try:
            f = float(val)
            return f if (math.isfinite(f) and f >= 0.0) else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _safe_int(val: Any) -> int:
        try:
            return max(0, int(val))
        except (TypeError, ValueError):
            return 0

    video_dur = _safe_float(v0.get("duration"))
    audio_dur = _safe_float(a0.get("duration"))
    fmt_dur = _safe_float(fmt.get("duration"))
    duration = fmt_dur or video_dur or audio_dur
    width = _safe_int(v0.get("width"))
    height = _safe_int(v0.get("height"))

    return {
        "error": "",
        "file_path": str(p),
        "file_size": file_size,
        "container_format": str(fmt.get("format_name") or ""),
        "duration": duration,
        "video_duration": video_dur or duration,
        "audio_duration": audio_dur,
        "has_video": bool(v_streams),
        "has_audio": bool(a_streams),
        "video_codec": str(v0.get("codec_name") or ""),
        "audio_codec": str(a0.get("codec_name") or ""),
        "width": width,
        "height": height,
        "fps": _parse_fps(v0.get("avg_frame_rate") or v0.get("r_frame_rate")),
        "stream_count": len(streams),
    }


def validate_video_qa(
    video_path: str | Path,
    *,
    min_bytes: int = 1024,
    allowed_exts: frozenset[str] = ALLOWED_VIDEO_EXTS,
    min_duration_seconds: float = DEFAULT_MIN_DURATION_SECONDS,
    max_duration_seconds: float = DEFAULT_MAX_DURATION_SECONDS,
    require_audio: bool = True,
    max_av_drift_seconds: float = DEFAULT_MAX_AV_DRIFT_SECONDS,
    require_vertical: bool = False,
    probe_fn: Callable[[Path], dict[str, Any] | None] | None = None,
) -> tuple[bool, str]:
    """
    Strictly fail-closed pre-publishing video QA gate (Stage D.9).
    Returns `(passed, detail_message)`. Never returns True when metadata cannot be verified.
    """
    raw = str(video_path or "").strip()
    if not raw:
        return False, "qa_missing_path"
    p = Path(raw)
    if not p.is_file():
        return False, f"qa_file_not_found:{p.name}"
    if is_draft_media(p.name):
        return False, f"qa_draft_not_allowed:{p.name}"
    if p.suffix.lower() not in allowed_exts:
        return False, f"qa_unsupported_ext:{p.suffix}"
    try:
        sz = p.stat().st_size
    except OSError as exc:
        return False, f"qa_stat_error:{type(exc).__name__}"
    if sz <= 0:
        return False, "qa_empty_file"
    if sz < min_bytes:
        return False, f"qa_file_too_small:{sz}"
    try:
        with p.open("rb") as fh:
            if not fh.read(min(16, sz)):
                return False, "qa_unreadable"
    except OSError as exc:
        return False, f"qa_read_error:{type(exc).__name__}"

    info = probe_fn(p) if probe_fn is not None else probe_video_metadata(p)
    if not isinstance(info, dict):
        return False, "qa_probe_unavailable"
    if info.get("error"):
        return False, f"qa_probe_error:{info['error']}"
    if not info.get("has_video"):
        return False, "qa_missing_video_stream"
    if require_audio and not info.get("has_audio"):
        return False, "qa_missing_audio_stream"

    def _coerce_finite(val: Any) -> float | None:
        try:
            f = float(val)
        except (TypeError, ValueError):
            return None
        return f if math.isfinite(f) else None

    dur = _coerce_finite(info.get("duration") if info.get("duration") is not None else 0.0)
    if dur is None or dur <= 0.0:
        return False, f"qa_invalid_duration:{info.get('duration')}"
    if dur < float(min_duration_seconds):
        return False, f"qa_duration_too_short:{dur:.2f}s<{min_duration_seconds}s"
    if dur > float(max_duration_seconds):
        return False, f"qa_duration_too_long:{dur:.2f}s>{max_duration_seconds}s"

    has_audio_dur_field = "audio_duration" in info
    audio_dur = _coerce_finite(info.get("audio_duration") if info.get("audio_duration") is not None else 0.0)
    video_dur = _coerce_finite(info.get("video_duration") if info.get("video_duration") is not None else dur)
    if require_audio and has_audio_dur_field and (audio_dur is None or audio_dur <= 0.0):
        return False, f"qa_invalid_audio_duration:{info.get('audio_duration')}"
    if require_audio and audio_dur is not None and audio_dur > 0.0 and video_dur is not None and video_dur > 0.0:
        drift = abs(video_dur - audio_dur)
        if drift > float(max_av_drift_seconds):
            return False, f"qa_av_duration_mismatch:{drift:.2f}s>{max_av_drift_seconds}s"

    w = int(info.get("width") or 0)
    h = int(info.get("height") or 0)
    if require_vertical and (w <= 0 or h <= 0 or h <= w):
        return False, f"qa_not_vertical:{w}x{h}"

    return True, f"qa_ok:{sz}_bytes:{dur:.2f}s:{w}x{h}"
