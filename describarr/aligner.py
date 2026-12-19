"""
Wrapper around the describealaign CLI.

describealaign is invoked as a subprocess in its own session so that:
  - its own stdout/stderr are captured and logged,
  - import-time side-effects (wxPython GUI init, etc.) don't affect us,
  - on timeout we can kill the *whole process group* and avoid orphaning
    the ffmpeg children that describealaign spawns.

Each run gets a fresh per-run output directory (``output_dir/run-<uuid>``)
so the alignment of one show can never see, or be confused by, the
in-flight or stale output of any other run.

The alignment score is read from the .txt report that describealaign writes
alongside its PNG plot in alignment_dir.
"""

from __future__ import annotations

import functools
import importlib.metadata
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import threading
import sys
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

from . import interleave

logger = logging.getLogger(__name__)

# describealaign prefixes output filenames with this by default.
OUTPUT_PREFIX = "ad_"

# Below this size we never even bother running ffprobe — the file is
# obviously truncated. The real validation lives in _validate_media_output.
_MIN_OUTPUT_BYTES = 1_000_000  # 1 MB

# Matches rate-change lines in describealaign .txt reports, e.g.:
#   Rate change of  10253.9% from  0:15:20.876 to  0:15:21.467 ...
_SEG_RE = re.compile(
    r"Rate change of\s+([-\d.]+)%\s+from\s+([\d:]+\.\d+)\s+to\s+([\d:]+\.\d+)"
)

_MEDIAN_RE = re.compile(r"Median Rate Change:\s+([-\d.]+)%")

# Headline-line emitted by describealaign ≥2.1.1. When present we read it
# directly instead of re-deriving from per-segment rates.
_TRUNK_RE = re.compile(r"Stable Trunk Fraction:\s+([-\d.]+)%")

# Fallback per-segment tolerance for re-deriving stable fraction from
# pre-2.1.1 reports. Matches the constant inside describealaign so the two
# implementations stay in lockstep.
_STABLE_RATE_TOLERANCE_PP = 0.3

# How long the engine may run before it is taken for hung: the longer of an
# hour and one and a half times the video's length (see _engine_timeout). A
# flat hour was enough before describealign 2.3.0's third pass, when 3-hour PAL
# BluRay films came in under 30 minutes. On 2026-11-01 a 142-minute remux
# (Forrest Gump, 33 GB) took 59 min 34 s with its sound already decoded, 26 s
# short of the hour; decoding it first had taken another 23 minutes.
_SUBPROCESS_TIMEOUT_MIN_SEC = 3600
_SUBPROCESS_TIMEOUT_PER_VIDEO_SECOND = 1.5
# Grace window between SIGTERM and SIGKILL when we kill a runaway subprocess.
_SUBPROCESS_KILL_GRACE_SEC = 15
# How many trailing stderr lines to surface at ERROR when the engine exits
# non-zero without writing a *.fail.json diagnosis (i.e. it crashed).
_STDERR_TAIL_LINES = 25


def _read_metrics(report: Optional[Path]) -> Optional[dict]:
    """
    Load alignment metrics, preferring the JSON sibling (describealaign
    ≥3.1.0) and falling back to regex-parsing the .txt report for older
    output. Returns a dict with normalised keys regardless of source format,
    or None if the report path is missing/unreadable.

    Keys returned (any may be missing if absent from the source):
      similarity_pct, median_rate_pct, stable_trunk_fraction_pct,
      segments: [{rate_pct, video_start_sec, video_end_sec, ...}, ...]
    """
    if report is None:
        return None

    json_path = report.with_suffix(".json")
    if json_path.exists():
        try:
            return json.loads(json_path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning(
                "Could not read JSON sibling %s, falling back to text: %s",
                json_path.name, exc,
            )

    try:
        content = report.read_text(errors="replace")
    except OSError:
        return None

    metrics: dict = {}
    m = re.search(
        r"(?:similarity|match)[^\d]*(\d+(?:\.\d+)?)\s*%",
        content, re.IGNORECASE,
    )
    if m:
        metrics["similarity_pct"] = float(m.group(1))
    m = _MEDIAN_RE.search(content)
    if m:
        metrics["median_rate_pct"] = float(m.group(1))
    m = _TRUNK_RE.search(content)
    if m:
        metrics["stable_trunk_fraction_pct"] = float(m.group(1))

    segments: list = []
    for sm in _SEG_RE.finditer(content):
        rate = float(sm.group(1))
        v_start = _parse_tc(sm.group(2))
        v_end = _parse_tc(sm.group(3))
        segments.append({
            "rate_pct": rate,
            "video_start_sec": v_start,
            "video_end_sec": v_end,
        })
    metrics["segments"] = segments
    return metrics


class EngineFailure(str):
    """A failure reason meaning the engine failed, not that a candidate was refused.

    The run crashed, timed out, was killed or produced no usable output, so
    nothing was judged. Callers report it as an error: a crash told as "found,
    but it did not match" sends a listener to look again for a source that was
    never in doubt (Heartland S10E14, 2026-09-24). The engine's own
    ``*.fail.json`` diagnosis is a judgment of the inputs and stays a plain
    reason. In every other respect it is just the message.
    """


# The failure reason for a combined file that came out structurally wrong (too
# short, a stream missing). The workflow checks for it by value to tell a
# damaged source file from an engine fault.
OUTPUT_VALIDATION_FAILED = "alignment output failed validation"


class AlignResult:
    """Outputs of a describealaign run.

    On success, *output* is the validated combined media and *report* the
    metrics sidecar. On failure, *output* is None and *failure_reason* carries
    a human-readable cause — from the engine's ``*.fail.json`` diagnosis when
    available, else a generic description of the failure mode — so the caller
    can tell a blind operator *why* nothing was produced instead of a bare
    "errored".

    *returncode* is the describealaign exit status when the subprocess ran to
    an exit (None when it never launched or timed out). Negative means killed
    by a signal: under the container memory cap that's the memcg OOM SIGKILL,
    a property of the video's decode footprint rather than of the AD candidate;
    from outside the container it is a host short of memory (see
    ``host_memory.stopped_from_outside``), which says nothing about either.
    """

    __slots__ = ("output", "report", "failure_reason", "returncode", "aligned_english",
                 "diagnostic", "output_checks")

    def __init__(
        self,
        output: Optional[Path],
        report: Optional[Path],
        failure_reason: Optional[str] = None,
        returncode: Optional[int] = None,
        aligned_english: Optional[bool] = None,
        diagnostic: Optional[dict] = None,
        output_checks: Optional[Callable[[Path], bool]] = None,
    ) -> None:
        self.output = output
        self.report = report
        self.failure_reason = failure_reason
        self.returncode = returncode
        # The engine's own measurements behind a refusal (its *.fail.json,
        # cut to its scalar figures), for the decision history; the sidecar
        # itself is overwritten by the next candidate's run.
        self.diagnostic = diagnostic
        # Whether the track this run aligned against is English, from the
        # same probe that chose it (see primary_audio_is_english); None when
        # not known, and the caller probes for itself.
        self.aligned_english = aligned_english
        # The checks *output* passed, for asking the same of a rebuilt copy of
        # it (see store_description_beside_picture). None when no run made it.
        self.output_checks = output_checks


def run(
    video_path: Path,
    audio_path: Path,
    output_dir: Path,
    alignment_dir: Path,
    stretch_audio: bool = True,
    ad_default: bool = True,
) -> Optional[AlignResult]:
    """
    Run describealaign on *video_path* + *audio_path*.

    *ad_default* False keeps the video's own audio as the default track and
    adds the description as an extra one (``Config.ad_default``).

    The combined output is written into a fresh subdirectory
    ``output_dir/run-<uuid>`` and validated before being returned, so a
    crashed previous run can never leak into this run's output discovery,
    and a structurally broken output can never be returned to the caller.

    Returns an :class:`AlignResult` with the combined output and report
    paths, or ``None`` if the run failed validation.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    alignment_dir.mkdir(parents=True, exist_ok=True)

    # Per-run scratch directory. Isolated from any other run so:
    #   - orphan ffmpeg from a previous timed-out run can't pollute discovery
    #   - we can clean up the whole tree at the end without touching peers
    run_id = uuid.uuid4().hex
    run_output_dir = output_dir / f"run-{run_id}"
    run_output_dir.mkdir(parents=True, exist_ok=True)

    # PAL-timebase AD rescue (see _conform_pal_audio): PAL-mastered AD sources
    # run ~4.27% longer than a native NTSC/film video, so describealign emits an
    # output at the AD's length that overshoots the duration gate. Conform the
    # AD to the video's timebase first when the duration ratio says PAL.
    align_audio_path = _conform_pal_audio(video_path, audio_path, run_output_dir)

    # Record the wall-clock time just before we launch the subprocess so that
    # _find_output can reject any files that pre-date this run (defence in
    # depth — the per-run dir already guarantees no cross-run contamination).
    run_start = time.time()

    cmd = [
        sys.executable, "-m", "describealaign",
        str(video_path),
        str(align_audio_path),
        "--yes",
        "--output_dir", str(run_output_dir),
        "--alignment_dir", str(alignment_dir),
        "--ad_language", AD_LANGUAGE,
    ]
    # One probe of the video gives both the track to align against and the
    # length the engine's time limit is measured from.
    probe = _ffprobe_json(video_path)
    tracks = _tracks_of(probe) if probe is not None else None
    audio_stream = _reference_stream(tracks) if tracks is not None else 0
    if audio_stream:
        cmd += ["--audio_stream", str(audio_stream)]
    aligned_english = _aligned_english(tracks, audio_stream or 0)
    if stretch_audio:
        cmd.append("--stretch_audio")
    if not ad_default:
        cmd.append("--keep_original_default")
    timeout = _engine_timeout(_container_duration(probe) if probe is not None else None)

    logger.info("Running describealaign: %s", " ".join(cmd))

    try:
        returncode, stdout, stderr = _run_subprocess(cmd, timeout=timeout)
    except FileNotFoundError:
        logger.error(
            "describealaign not found. Install it with: pip install describealaign"
        )
        _cleanup_run_dir(run_output_dir)
        return AlignResult(None, None, EngineFailure("describealign is not installed"))
    except subprocess.TimeoutExpired:
        logger.error(
            "describealaign timed out after %d seconds — process group killed.",
            timeout,
        )
        _cleanup_run_dir(run_output_dir)
        return AlignResult(
            None, None,
            EngineFailure(f"alignment timed out after {timeout // 60} minutes"),
        )

    if stdout:
        for line in stdout.splitlines():
            logger.debug("[describealaign] %s", line)
    if stderr:
        for line in stderr.splitlines():
            logger.debug("[describealaign stderr] %s", line)

    if returncode != 0:
        # describealaign ≥2.1.9 writes a <stem>.fail.json diagnosing *why* an
        # alignment was rejected (wrong/truncated episode, silent AD, …).
        # Surface it at ERROR (the raw stderr stays at DEBUG) and hand the
        # human summary back so the caller can tell the operator the cause.
        reason = _read_failure_sidecar(video_path, alignment_dir, run_start)
        diagnostic = _failure_diagnostic(video_path, alignment_dir, run_start)
        if reason:
            logger.error("describealaign could not align %s: %s", video_path.name, reason)
        else:
            reason = EngineFailure(f"alignment failed (describealaign exit {returncode})")
            # No diagnosis sidecar means the engine crashed rather than rejected
            # the inputs. Its traceback is in stderr; at DEBUG nobody sees it in
            # production (Snow White, 2026-09-15: two "exit 1" runs with no cause
            # in the log). Keep the tail at ERROR so the cause is in the log.
            tail = [ln for ln in stderr.splitlines() if ln.strip()][-_STDERR_TAIL_LINES:]
            if tail:
                logger.error(
                    "describealaign stderr (last %d lines) for %s:\n%s",
                    len(tail), video_path.name, "\n".join(tail),
                )
            logger.error("describealaign exited with code %d.", returncode)
        _cleanup_run_dir(run_output_dir)
        return AlignResult(None, None, reason, returncode=returncode, diagnostic=diagnostic)

    output = _find_output(video_path, run_output_dir, run_start)
    if output is None:
        _cleanup_run_dir(run_output_dir)
        return AlignResult(None, None, EngineFailure("describealign produced no output file"))

    def passes_output_checks(candidate: Path) -> bool:
        return _validate_media_output(video_path, candidate, ad_default=ad_default,
                                      reference_stream=audio_stream or 0)

    if not passes_output_checks(output):
        # The output is structurally broken — refuse to publish it.
        _cleanup_run_dir(run_output_dir)
        return AlignResult(None, None, EngineFailure(OUTPUT_VALIDATION_FAILED))

    report = _find_report(video_path, alignment_dir, min_mtime=run_start)
    # NOTE: caller is responsible for cleaning up `output` (and its parent
    # run dir) after copying. We can't blow away the run dir here without
    # making the caller copy first; that contract is documented in workflow.
    return AlignResult(output=output, report=report, aligned_english=aligned_english,
                       output_checks=passes_output_checks)


def store_description_beside_picture(result: AlignResult) -> Optional[float]:
    """Have the description in *result*'s output stored beside the picture it
    belongs to, for a file that is about to be published.

    The engine's mux can leave it stored minutes behind (see interleave.py),
    which stalls a player that streams the file. A rebuilt copy takes the
    output's place only if it passes the checks the output itself passed.
    Returns how late the description is stored afterwards, in seconds, or None
    when that was not measured. This makes a good file better and never fails:
    whatever goes wrong, the output is left as the run made it.
    """
    if result.output is None or result.output_checks is None:
        return None
    try:
        return interleave.store_description_beside_picture(result.output, result.output_checks)
    except Exception:
        logger.exception("Could not see to where the description is stored in %s.", result.output.name)
        return None


def _engine_timeout(video_duration: Optional[float]) -> int:
    """Seconds the engine may run on a video *video_duration* seconds long
    before it is taken for hung; the hour floor when the length is unknown."""
    if video_duration is None or not math.isfinite(video_duration) or video_duration <= 0:
        return _SUBPROCESS_TIMEOUT_MIN_SEC
    scaled = math.ceil(video_duration * _SUBPROCESS_TIMEOUT_PER_VIDEO_SECOND)
    return max(_SUBPROCESS_TIMEOUT_MIN_SEC, scaled)


def _run_subprocess(cmd: list[str], timeout: int = _SUBPROCESS_TIMEOUT_MIN_SEC) -> tuple[int, str, str]:
    """
    Run describealaign in its own session so a timeout can kill the *whole*
    process group (describealaign + every ffmpeg child it spawned).

    Returns ``(returncode, stdout, stderr)``. Raises
    :class:`subprocess.TimeoutExpired` if the run outlasts *timeout* seconds
    and the kill-grace window after it — the caller treats that as a failed
    run.
    """
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,  # new session => unique process group
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # SIGTERM the whole tree; if it hasn't exited after the grace window,
        # SIGKILL it. Either way reap the child so we don't leak a zombie.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            stdout, stderr = proc.communicate(timeout=_SUBPROCESS_KILL_GRACE_SEC)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                stdout, stderr = proc.communicate(timeout=_SUBPROCESS_KILL_GRACE_SEC)
            except subprocess.TimeoutExpired:
                # Truly stuck — proc.wait would block forever. Re-raise so
                # the caller reports a timeout (the kernel will eventually
                # reap the orphan).
                raise
        raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr)
    return proc.returncode, stdout or "", stderr or ""


def _cleanup_run_dir(run_output_dir: Path) -> None:
    """Best-effort recursive delete of a per-run scratch directory."""
    shutil.rmtree(run_output_dir, ignore_errors=True)


def _find_report(
    video_path: Path,
    alignment_dir: Path,
    min_mtime: float = 0.0,
) -> Optional[Path]:
    """Return the most relevant describealaign .txt report for *video_path*.

    *min_mtime* filters out stale reports left behind by earlier runs against
    other videos — important when the same alignment_dir is reused across
    every run (which is the default; alignment_dir is shared so the prune
    job can age it out by mtime).
    """
    candidates = [
        p for p in alignment_dir.glob("*.txt")
        if p.stat().st_mtime >= min_mtime
    ]
    if not candidates:
        return None
    stem = video_path.stem.lower()
    # Prefer a file whose name contains the video stem; break ties by mtime.
    candidates.sort(key=lambda p: (stem not in p.name.lower(), -p.stat().st_mtime))
    return candidates[0]


def _failure_sidecar_data(
    video_path: Path,
    alignment_dir: Path,
    min_mtime: float = 0.0,
) -> Optional[dict]:
    """The parsed ``<stem>.fail.json`` describealaign wrote for this run, or
    None if absent/unreadable.

    Written by describealaign ≥2.1.9 when an alignment is rejected as a
    mismatch. Mirrors :func:`_find_report`'s stem+mtime matching so a stale
    sidecar from an earlier run against a different file is ignored.
    """
    candidates = [
        p for p in alignment_dir.glob("*.fail.json")
        if p.stat().st_mtime >= min_mtime
    ]
    if not candidates:
        return None
    stem = video_path.stem.lower()
    candidates.sort(key=lambda p: (stem not in p.name.lower(), -p.stat().st_mtime))
    try:
        data = json.loads(candidates[0].read_text())
    except (json.JSONDecodeError, OSError):
        return None
    return data if isinstance(data, dict) else None


def _read_failure_sidecar(
    video_path: Path,
    alignment_dir: Path,
    min_mtime: float = 0.0,
) -> Optional[str]:
    """Return the human ``summary`` from describealaign's ``<stem>.fail.json``
    for this run, or None if absent/unreadable."""
    data = _failure_sidecar_data(video_path, alignment_dir, min_mtime)
    summary = data.get("summary") if data is not None else None
    return summary or None


# A diagnosis kept in the decision history is a handful of figures; this bounds
# what an unexpected sidecar can add to one history line.
_DIAGNOSTIC_MAX_KEYS = 20
_DIAGNOSTIC_MAX_TEXT = 200


def _failure_diagnostic(
    video_path: Path,
    alignment_dir: Path,
    min_mtime: float = 0.0,
) -> Optional[dict]:
    """The engine's measurements behind this run's refusal: the sidecar's
    ``error`` code and the scalar figures of its ``diagnostic`` (durations,
    energy and quiet ratios), or None. Nested values are dropped and text is
    cut short, so a history line stays a line."""
    data = _failure_sidecar_data(video_path, alignment_dir, min_mtime)
    if data is None:
        return None
    kept: dict = {}
    if isinstance(data.get("error"), str):
        kept["error"] = data["error"][:_DIAGNOSTIC_MAX_TEXT]
    figures = data.get("diagnostic")
    if isinstance(figures, dict):
        for name, value in figures.items():
            if len(kept) >= _DIAGNOSTIC_MAX_KEYS:
                break
            if name == "summary" or not isinstance(name, str):
                continue  # the summary is already the decision's detail
            if isinstance(value, str):
                kept[name] = value[:_DIAGNOSTIC_MAX_TEXT]
            elif value is None or isinstance(value, (bool, int, float)):
                kept[name] = value
    return kept or None


@functools.lru_cache(maxsize=1)
def engine_version() -> Optional[str]:
    """The installed describealaign's version, for the decision history; None
    when it is not installed (the tests, a bare checkout)."""
    try:
        return importlib.metadata.version("describealaign")
    except importlib.metadata.PackageNotFoundError:
        return None


# The three figures the measured-sync rescue is judged on (describealign >= 2.3.0).
_SYNC_CHECK_FIELDS = ("confirmed_pct", "within_pct", "over_pct")


def _finite_number(value) -> Optional[float]:
    """*value* as a float when it is a real, finite number (not a bool, a string
    or NaN), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def sync_check(report: Optional[Path]) -> Optional[dict]:
    """
    The engine's own measurement of the map it rendered (describealign 2.3.0's
    pass 3): how much of the whole video it confirmed within 40 ms
    (``confirmed_pct``), and of its anchors the share within 40 ms
    (``within_pct``) and over 120 ms (``over_pct``). Also, for the history only,
    ``anchored_pct``, whether the recording was muxed untouched (``passthrough``)
    and what pass 3 bent (``bent``, ``max_correction_ms``).

    None when the report has no measurement, or when any of the three figures is
    missing, not a number, not finite or outside 0-100: a measurement that cannot
    be read accepts nothing.
    """
    metrics = _read_metrics(report)
    if not isinstance(metrics, dict):
        return None
    check = metrics.get("sync_check")
    if not isinstance(check, dict):
        return None
    measured: dict = {}
    for field in _SYNC_CHECK_FIELDS:
        value = _finite_number(check.get(field))
        if value is None or not 0. <= value <= 100.:
            return None
        measured[field] = value
    measured["anchored_pct"] = _finite_number(check.get("anchored_pct"))
    passthrough = metrics.get("passthrough")
    measured["passthrough"] = passthrough if isinstance(passthrough, bool) else None
    refinement = metrics.get("refinement")
    refinement = refinement if isinstance(refinement, dict) else {}
    bent = refinement.get("bent")
    measured["bent"] = bent if isinstance(bent, int) and not isinstance(bent, bool) else None
    measured["max_correction_ms"] = _finite_number(refinement.get("max_correction_ms"))
    return measured


def _segment_duration(seg: dict) -> float:
    """Duration in seconds for a normalised segment dict."""
    return seg["video_end_sec"] - seg["video_start_sec"]


def parse_score(report: Optional[Path]) -> float:
    """
    Return the describealaign similarity score (0–100), or 0.0 if missing.
    """
    metrics = _read_metrics(report)
    if metrics is None:
        logger.warning("No describealaign report to parse.")
        return 0.0
    if "similarity_pct" not in metrics:
        logger.warning("Could not find similarity in %s.", report.name if report else "?")
        return 0.0
    score = float(metrics["similarity_pct"])
    logger.info("Alignment score: %.1f%%", score)
    return score


def content_score(report: Optional[Path]) -> float:
    """
    Content-coverage score (0–100): percentage of runtime *not* identified
    as a commercial-break seam artifact (|rate| > 500% AND duration < 5 s).

    Returns 0.0 if the report is missing or contains no segment data.
    """
    metrics = _read_metrics(report)
    if metrics is None:
        return 0.0

    total_dur = 0.0
    stable_dur = 0.0
    for seg in metrics.get("segments", []):
        dur = _segment_duration(seg)
        if dur <= 0:
            continue
        total_dur += dur
        if not (abs(seg["rate_pct"]) > 500.0 and dur < 5.0):
            stable_dur += dur

    if total_dur == 0.0:
        return 0.0

    score = (stable_dur / total_dur) * 100.0
    logger.info("Content coverage score: %.1f%%", score)
    return score


def _map_segments(metrics: dict, described_only: bool) -> list[dict]:
    """The map's segments with a video span; with *described_only*, those at a
    rate the engine replaces (:func:`engine_replaces_rate`), which is where the
    description lands."""
    segments = [seg for seg in metrics.get("segments", []) if _segment_duration(seg) > 0]
    if described_only:
        segments = [seg for seg in segments if engine_replaces_rate(seg.get("rate_pct", 0.0))]
    return segments


def _weighted_median_rate(segments: list[dict]) -> float:
    """The rate half the segments' video time runs at or below."""
    pairs = sorted((seg["rate_pct"], _segment_duration(seg)) for seg in segments)
    half = sum(dur for _, dur in pairs) / 2.0
    seen = 0.0
    for rate, dur in pairs:
        seen += dur
        if seen >= half:
            return rate
    return 0.0


def slope_stability(
    report: Optional[Path], described_only: bool = False,
) -> tuple[float, float, float]:
    """
    Summarise the structural stability of an alignment report.

    Returns ``(median_rate_pct, stable_fraction_pct, total_runtime_sec)``.

    The stable-trunk fraction is read directly from the JSON sibling (or
    the ``Stable Trunk Fraction`` text line for older reports). When neither
    is present, it's re-derived locally from the per-segment rates using the
    same tolerance describealaign uses internally so both paths agree.

    With *described_only* the trunk is measured over the replaced segments
    alone, from their own duration-weighted median rate: the picture the
    recording never covers (a feature cut's extra footage, the recap between
    two joined halves, end credits) keeps its original soundtrack and is
    weighed by the undescribed gate, not here. Deep Space Nine's joined
    finale had every replaced stretch at 0.00 % and a whole-map trunk of
    89.5 % (2026-10-10).
    """
    metrics = _read_metrics(report)
    if metrics is None:
        return 0.0, 0.0, 0.0

    segments = _map_segments(metrics, described_only)
    if described_only:
        median_rate = _weighted_median_rate(segments) if segments else 0.0
    else:
        median_rate = float(metrics.get("median_rate_pct", 0.0))

    total_dur = 0.0
    stable_dur = 0.0
    for seg in segments:
        dur = _segment_duration(seg)
        total_dur += dur
        if abs(seg["rate_pct"] - median_rate) <= _STABLE_RATE_TOLERANCE_PP:
            stable_dur += dur

    if not described_only and "stable_trunk_fraction_pct" in metrics:
        fraction = float(metrics["stable_trunk_fraction_pct"])
    elif total_dur > 0.0:
        fraction = (stable_dur / total_dur) * 100.0
    else:
        fraction = 0.0

    return median_rate, fraction, total_dur


# describealaign's MAX_RATE_RATIO_DIFF_ALIGN: the engine replaces a segment
# only when the recording's length over the video's, audio/video, is within
# this of 1. A report gives each segment's rate the other way up, rate_pct =
# (video/audio - 1) * 100, so the band is not +-10 % but -9.09 % to +11.11 %
# (Phineas and Ferb S01E07's recording runs at +10.29 % and the engine
# replaced all of it, 2026-10-17, while the old +-10 % here called it
# undescribed). A JSON report's rate carries full precision, so the test is
# the engine's own limit, with no margin: a margin would credit segments the
# engine did not replace.
ENGINE_MAX_RATE_RATIO_DIFF = 0.1


def engine_replaces_rate(rate_pct: float) -> bool:
    """Whether a segment at *rate_pct* passes the engine's rate test for
    replacing it with the recording. This is the engine's RATE criterion only:
    the renderer also skips segments under 2 s that it does not fill, which a
    report's segments cannot always show."""
    if rate_pct <= -100.:
        return False
    audio_over_video = 1. / (1. + rate_pct / 100.)
    return abs(1. - audio_over_video) <= ENGINE_MAX_RATE_RATIO_DIFF


def undescribed_seconds(report: Optional[Path]) -> tuple[float, float]:
    """
    How much of an accepted alignment carries no narration, and how much
    narration it threw away.

    Returns ``(undescribed_video_sec, dropped_audio_sec)``. Both come from the
    segments at a rate the engine does not replace (:func:`engine_replaces_rate`): the video span of
    such a segment plays the original soundtrack with no description, and any
    audio span inside it is description that was never placed. Near zero for
    a same-cut source; tens of seconds when the video is a longer cut than
    the description (unrated vs theatrical), where the extra footage is
    simply undescribed — worth telling the listener, not worth rejecting.
    """
    metrics = _read_metrics(report)
    if metrics is None:
        return 0.0, 0.0
    undescribed = 0.0
    dropped = 0.0
    for seg in metrics.get("segments", []):
        if engine_replaces_rate(seg.get("rate_pct", 0.0)):
            continue
        undescribed += max(0.0, _segment_duration(seg))
        dropped += max(0.0, seg.get("audio_end_sec", 0.0) - seg.get("audio_start_sec", 0.0))
    return undescribed, dropped


def undescribed_spans(report: Optional[Path]) -> list[tuple[float, float]]:
    """
    The video spans of an accepted alignment that play with no narration, in
    playback order, as ``(start_sec, end_sec)`` pairs.

    The same segments :func:`undescribed_seconds` sums — the ones the engine
    does not replace — kept apart so the success note can say WHERE the
    picture is undescribed: "0:50–1:34" is recognisably a recap the AD
    source omits, "24:12–46:38" is half a double episode. Spans closer than
    a second are merged.
    """
    metrics = _read_metrics(report)
    if metrics is None:
        return []
    spans: list[tuple[float, float]] = []
    for seg in metrics.get("segments", []):
        if engine_replaces_rate(seg.get("rate_pct", 0.0)):
            continue
        start, end = float(seg["video_start_sec"]), float(seg["video_end_sec"])
        if end <= start:
            continue
        if spans and start - spans[-1][1] < 1.0:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
    return spans


# Head or tail time this short outside the aligned stretch is ordinary: a cold
# open before the recording starts, end credits after it stops. A film's credits
# run minutes, so the tail may also be this share of the runtime.
_END_ALLOWANCE_SEC = 60.0
_CREDITS_ALLOWANCE_FRACTION = 0.10


def described_seconds(report: Optional[Path]) -> float:
    """Video time the engine replaced with the recording: the segments at a
    rate it replaces (:func:`engine_replaces_rate`).

    Everything else in the picture, unreplaced segments, holes between
    segments, and whatever lies before the first or after the last, plays
    with no description.
    """
    metrics = _read_metrics(report)
    if metrics is None:
        return 0.0
    return sum(
        max(0.0, _segment_duration(seg)) for seg in metrics.get("segments", [])
        if engine_replaces_rate(seg.get("rate_pct", 0.0))
    )


def segment_extent(report: Optional[Path]) -> float:
    """How far into the picture the map reaches: the last segment's end, in seconds."""
    metrics = _read_metrics(report)
    if metrics is None:
        return 0.0
    return max((float(seg["video_end_sec"]) for seg in metrics.get("segments", [])), default=0.0)


def uncovered_ends(report: Optional[Path], video_duration: float) -> list[tuple[float, float]]:
    """The video before the first aligned segment and after the last, when longer than ordinary.

    For the success note: where the picture is undescribed. (The refusal
    weighs :func:`described_seconds` against the whole video instead, so
    nothing an allowance leaves out can tip it.) :func:`undescribed_spans`
    sees only the segments the engine wrote, so a
    recording that runs out before the video does leaves the rest of the
    picture out of every count. Family Guy S09E01 (2026-10-01) is 49 minutes;
    its recording was the first half alone, the segments stopped at 26:42, and
    the note said 4 minutes were undescribed. Returns ``(start_sec, end_sec)``
    pairs, empty when *video_duration* is unknown.
    """
    metrics = _read_metrics(report)
    if metrics is None or video_duration <= 0:
        return []
    segments = metrics.get("segments", [])
    if not segments:
        return []
    first = min(float(seg["video_start_sec"]) for seg in segments)
    last = max(float(seg["video_end_sec"]) for seg in segments)
    ends = []
    if first > _END_ALLOWANCE_SEC:
        ends.append((0.0, first))
    if video_duration - last > max(_END_ALLOWANCE_SEC, video_duration * _CREDITS_ALLOWANCE_FRACTION):
        ends.append((last, video_duration))
    return ends


def sync_quality(report: Optional[Path], described_only: bool = False) -> tuple[bool, str]:
    """
    Return (ok, reason) where ok=False means the alignment is likely unreliable.

    Clean alignments — including ones with many commercial-break seams —
    have a tight cluster of segments around the median rate. The check
    requires the stable trunk to dominate the runtime AND have a small
    internal rate variance. *described_only* judges the replaced segments
    alone, as :func:`slope_stability` does.
    """
    metrics = _read_metrics(report)
    if metrics is None:
        return True, ""

    segments = _map_segments(metrics, described_only)
    if described_only:
        median_rate = _weighted_median_rate(segments) if segments else 0.0
    else:
        median_rate = float(metrics.get("median_rate_pct", 0.0))
    stable: list[tuple[float, float]] = []
    total_dur = 0.0
    for seg in segments:
        dur = _segment_duration(seg)
        total_dur += dur
        if abs(seg["rate_pct"] - median_rate) <= _STABLE_RATE_TOLERANCE_PP:
            stable.append((seg["rate_pct"], dur))

    if not stable or total_dur == 0.0:
        return True, ""

    stable_dur = sum(dur for _, dur in stable)
    stable_fraction = (stable_dur / total_dur) * 100.0
    weighted_mean = sum(rate * dur for rate, dur in stable) / stable_dur
    variance = sum(dur * (rate - weighted_mean) ** 2 for rate, dur in stable) / stable_dur
    rate_std = variance ** 0.5

    problems: list[str] = []
    if stable_fraction < 80.0:
        problems.append(
            f"only {stable_fraction:.1f}% of runtime is in the stable trunk "
            f"(expected ≥80%)"
        )
    if rate_std > 0.5:
        problems.append(
            f"stable-trunk rate std dev {rate_std:.2f}pp "
            f"(expected ≤0.5pp for a consistent drift)"
        )

    if problems:
        return False, "; ".join(problems)
    return True, ""


# Broadcast time compression: a network speeds some acts of an episode up to
# fit more advertising, and an off-air description recording carries that
# while a streaming video does not. Measured 2026-09-26 on NBC shows (This Is
# Us S04-S06, Brooklyn Nine-Nine S06-S08): individual acts 0.3-1.9 % fast, the
# rest native, each act one straight segment.
_MIXED_RATE_LONG_SEGMENT_SEC = 60.0   # an act-length piece, not a seam or a jitter fragment
_MIXED_RATE_MAX_ABS_PCT = 2.0         # time compression; PAL (4.27 %) has its own rescue


def piecewise_rate_fraction(report: Optional[Path]) -> float:
    """
    Percentage of the aligned runtime that sits in long straight segments at a
    small rate — the shape per-act time compression leaves.

    The single-rate stable trunk counts only segments near the median rate, so
    an episode whose acts line up perfectly at two speeds scores 51-84 % there.
    This counts every segment of at least ``_MIXED_RATE_LONG_SEGMENT_SEC`` whose
    rate is within ``_MIXED_RATE_MAX_ABS_PCT`` of native, whatever the median.
    A wrong donor leaves short pieces at erratic rates, which count for nothing.
    """
    metrics = _read_metrics(report)
    if metrics is None:
        return 0.0
    total = 0.0
    straight = 0.0
    for seg in metrics.get("segments", []):
        dur = _segment_duration(seg)
        if dur <= 0:
            continue
        total += dur
        if dur >= _MIXED_RATE_LONG_SEGMENT_SEC and abs(seg["rate_pct"]) <= _MIXED_RATE_MAX_ABS_PCT:
            straight += dur
    return (straight / total) * 100.0 if total > 0.0 else 0.0


_ENGLISH_LANGUAGE_TAGS = frozenset({"eng", "en", "english"})
# Tags that do not say which language is spoken: none, undetermined, several,
# not coded, no speech, and the private-use range qaa-qtz ("original audio").
_UNTAGGED_LANGUAGES = frozenset({"", "und", "mul", "mis", "zxx"})

# The languages a copy can be refused for at once, with their names for the
# notification ("Portuguese", not "por"). A code not here is never proof that
# a copy has no English: a mislabelled track goes through the normal search.
LANGUAGE_NAMES = {
    "por": "Portuguese", "pt": "Portuguese", "spa": "Spanish", "es": "Spanish",
    "fre": "French", "fra": "French", "fr": "French", "ger": "German", "deu": "German",
    "de": "German", "ita": "Italian", "it": "Italian", "jpn": "Japanese", "ja": "Japanese",
    "rus": "Russian", "ru": "Russian", "pol": "Polish", "pl": "Polish", "hin": "Hindi",
    "kor": "Korean", "chi": "Chinese", "zho": "Chinese", "dut": "Dutch", "nld": "Dutch",
    "tur": "Turkish", "gre": "Greek", "ell": "Greek", "ara": "Arabic", "heb": "Hebrew",
}


def _normalise_language(tag: str) -> str:
    """'eng' for any English tag (en-US, ENG, English), else the tag's base
    subtag, casefolded ('' when untagged)."""
    base = re.split(r"[-_]", (tag or "").strip().casefold(), maxsplit=1)[0]
    return "eng" if base in _ENGLISH_LANGUAGE_TAGS else base


def _says_no_language(lang: str) -> bool:
    """A tag that does not say which language is spoken. Not a reason to
    refuse a copy, and not evidence that it is English either."""
    return lang in _UNTAGGED_LANGUAGES or (len(lang) == 3 and "qaa" <= lang <= "qtz")


# A description track a release did not flag as one, known by its title.
_DESCRIPTION_TITLE_RE = re.compile(
    r"descri(?:pt|bed)|audio description|\bAD\b|commentary", re.IGNORECASE)


def _audio_tracks(path: Path) -> Optional[list[tuple[str, bool]]]:
    """(language, extra) for each audio stream in order, *extra* marking a
    commentary, description or hearing-impaired track; None on a probe failure."""
    probe = _ffprobe_json(path)
    if probe is None:
        return None
    return _tracks_of(probe)


def _tracks_of(probe: dict) -> list[tuple[str, bool]]:
    """:func:`_audio_tracks` read from an ffprobe result already in hand."""
    tracks = []
    for stream in probe.get("streams", []):
        if stream.get("codec_type") != "audio":
            continue
        tags = stream.get("tags") or {}
        disposition = stream.get("disposition") or {}
        extra = bool(disposition.get("comment") or disposition.get("visual_impaired")
                     or disposition.get("hearing_impaired")
                     or _DESCRIPTION_TITLE_RE.search(tags.get("title") or ""))
        tracks.append((_normalise_language(tags.get("language") or ""), extra))
    return tracks


def _reference_stream(tracks: list[tuple[str, bool]]) -> Optional[int]:
    if not tracks or tracks[0][0] == "eng" or _says_no_language(tracks[0][0]):
        return 0
    english = ([i for i, (lang, extra) in enumerate(tracks) if lang == "eng" and not extra]
               or [i for i, (lang, _) in enumerate(tracks) if lang == "eng"])
    if english:
        return english[0]
    if any(_says_no_language(lang) for lang, _ in tracks):
        return 0
    return None


def _aligned_english(tracks: Optional[list[tuple[str, bool]]], stream: Optional[int]) -> bool:
    if not tracks or stream is None:
        return False
    if tracks[stream][0] == "eng":
        return True
    # Only a lone stream with no tag at all; mul, qaa and the like say nothing
    # about English (a dub can be a release's "original audio").
    return len(tracks) == 1 and tracks[0][0] in ("", "und")


def reference_audio_stream(path: Path) -> Optional[int]:
    """
    Which of the video's audio streams describealaign aligns against and fills
    the description's gaps from (its ``--audio_stream``), counting from 0.

    The first, unless it is tagged with another language and a later stream is
    English: a "Dual Audio" release can open with a dub (Friends' HDMAN
    BluRays, 2026-10-04: Portuguese first, English second), and every English
    description was compared with the Portuguese and refused. A commentary or
    description track is passed over for the programme's own English when
    there is one. None when every stream is tagged and none is English. An
    untagged first stream, a stream that does not say among foreign ones, and
    a probe failure all keep the first, as before.
    """
    tracks = _audio_tracks(path)
    return 0 if tracks is None else _reference_stream(tracks)


def foreign_only_audio(path: Path) -> list[str]:
    """The language codes of a copy with no English audio at all, else [].

    Only when every stream is tagged with a language in ``LANGUAGE_NAMES``:
    a tag that does not say, or one not known here, is not proof."""
    tracks = _audio_tracks(path)
    if not tracks or not all(lang in LANGUAGE_NAMES for lang, _ in tracks):
        return []
    return [lang for lang, _ in tracks]


def primary_audio_is_english(path: Path) -> bool:
    """
    True when the audio describealaign aligns against is English.

    That stream (see :func:`reference_audio_stream`) also fills every gap in the
    described track. A MULTi release with French first and nothing tagged
    English scores like a hard-to-match English one (This Is Us S01E12: 20.4 %
    over a straight native map), so a low-score acceptance must know which one
    it has. An untagged stream counts only when it is the only one. False on a
    probe failure. :func:`run` records the same answer for the run it made.
    """
    tracks = _audio_tracks(path)
    return _aligned_english(tracks, _reference_stream(tracks) if tracks else None)


def _parse_tc(tc: str) -> float:
    """Convert a H:MM:SS.fff or MM:SS.fff timecode string to seconds."""
    parts = tc.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


# ------------------------------------------------------------------
# Output discovery + media validation
# ------------------------------------------------------------------

def _find_output(video_path: Path, run_output_dir: Path, min_mtime: float = 0.0) -> Optional[Path]:
    """Return the *exact* expected describealaign output, or None.

    No glob fallback, no "newest file in dir" guesswork. If the expected
    ``ad_<stem><ext>`` file doesn't exist (or is older than this run, or is
    obviously a truncated stub), we return None and the caller treats the
    run as a failure rather than publishing something arbitrary.
    """
    expected = run_output_dir / f"{OUTPUT_PREFIX}{video_path.stem}{video_path.suffix}"
    if not expected.exists():
        logger.error("Expected describealaign output missing: %s", expected)
        return None
    try:
        st = expected.stat()
    except OSError as exc:
        logger.error("Cannot stat expected output %s: %s", expected, exc)
        return None
    if st.st_mtime < min_mtime:
        logger.error(
            "Expected output %s is older than this run (mtime %.0f < %.0f) — refusing.",
            expected, st.st_mtime, min_mtime,
        )
        return None
    if st.st_size < _MIN_OUTPUT_BYTES:
        logger.error(
            "Output file %s is only %d bytes — describealaign likely crashed mid-write.",
            expected.name, st.st_size,
        )
        return None
    return expected


# Container/codec validation thresholds.
_PACKET_RATIO_FLOOR = 0.95          # max fractional packet loss tolerated
_MAX_MISSING_SECONDS_OF_VIDEO = 10  # absolute floor — never lose more than ~10 s of video
# The description track may stop at most this long before the source's own
# sound does. Players end a file when the track they are playing ends:
# EchoFin treats an ending more than 5 s short as a broken stream, so an
# episode never moves on and a film ends in "Playback failed" (2026-11-11: 99
# described files, mostly recordings the engine copied in whole that stop
# before the video does; Captain Underpants 53 s short on 37 of 39 episodes).
_MAX_AD_SHORTFALL_SECONDS = 5.0
# Where a track ends is read from its last packets, so only this much of the
# end of the file is read, not the whole thing.
_TRACK_END_READ_SECONDS = 120.0
_FFPROBE_TIMEOUT_SEC = 120          # metadata probes read only headers — fast at any size
# -count_packets reads the WHOLE file: a 2160p UHD REMUX is 60-80 GB and the
# source sits on NFS, so the scan runs for minutes. With the metadata budget
# (120 s) the count timed out, returned None, and validation refused to
# publish a correct alignment — the file could never be described.
_FFPROBE_COUNT_TIMEOUT_SEC = 900


def _ffprobe_json(path: Path, extra_args: Optional[list[str]] = None) -> Optional[dict]:
    """Run ffprobe on *path* and return the parsed JSON, or None on failure."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
    ]
    if extra_args:
        cmd.extend(extra_args)
    cmd.append(str(path))
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=_FFPROBE_TIMEOUT_SEC, check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        logger.warning("ffprobe failed on %s: %s", path, exc)
        return None
    if proc.returncode != 0:
        logger.warning("ffprobe returned %d for %s: %s", proc.returncode, path, proc.stderr.strip())
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        logger.warning("ffprobe JSON parse failed for %s: %s", path, exc)
        return None


def _primary_video_stream(probe: dict) -> tuple[Optional[dict], int]:
    """Return (stream_dict, video_specifier_index) for the first non-cover-art
    video stream in *probe*.

    The video_specifier_index is the ffmpeg ``v:N`` index (i.e. position
    among video streams, NOT the absolute stream index in the container).
    Returns (None, -1) if no real video stream exists. Callers that
    select a stream via ffprobe ``-select_streams v:N`` MUST use this
    index — hardcoding ``v:0`` lets cover art at position 0 hijack the
    selection while ``_primary_video_stream`` correctly picks v:1.
    """
    video_specifier_index = 0
    for s in probe.get("streams", []):
        if s.get("codec_type") != "video":
            continue
        if s.get("codec_name") not in {"mjpeg", "png", "bmp", "gif"}:
            # mjpeg/png/etc. in a video stream slot are usually cover art, not real video.
            return s, video_specifier_index
        video_specifier_index += 1
    return None, -1


def _audio_stream_count(probe: dict) -> int:
    return sum(1 for s in probe.get("streams", []) if s.get("codec_type") == "audio")


def _subtitle_stream_count(probe: dict) -> int:
    return sum(1 for s in probe.get("streams", []) if s.get("codec_type") == "subtitle")


# The language every published AD track is given. describarr refuses narration
# in any other language (matcher._foreign_narration), so this states a fact.
# Passed to the engine explicitly rather than inherited from the video's first
# audio track, which in a MULTi release can be French.
AD_LANGUAGE = "eng"
# Containers whose audio tracks carry a language ffprobe reads back. AVI has no
# such field, so an AVI output is published without one.
_LANGUAGE_CONTAINERS = frozenset({".mkv", ".mp4", ".m4v", ".mov", ".webm"})


def _has_expected_ad_language(probe: dict, output: Path) -> bool:
    """Verify the AD track reads back as English wherever the container can say so.

    An unlabelled AD track is a default audio track with no language, which
    Jellyfin's Smart subtitle mode reads as foreign: it turns on full English
    subtitles over English audio, and EchoFin's Spoken Subtitles then read every
    line aloud over the programme. Every AD track published before engine
    v2.2.6 was unlabelled (3,149 titles, relabelled in place 2026-10-02).
    """
    if output.suffix.lower() not in _LANGUAGE_CONTAINERS:
        return True
    audio = [s for s in probe.get("streams", []) if s.get("codec_type") == "audio"]
    tags = (audio[0].get("tags") or {}) if audio else {}
    language = (tags.get("language") or "").strip().lower()
    if language != AD_LANGUAGE:
        logger.error(
            "Output a:0 language is %r, not %r: refusing to publish an unlabelled "
            "AD track, players would read it as foreign audio.",
            language or None, AD_LANGUAGE,
        )
        return False
    return True


def _has_expected_audio_disposition(probe: dict, ad_default: bool = True,
                                    reference_stream: int = 0) -> bool:
    """Verify the AD track carries the visual_impaired flag and exactly the
    track that should play first is the default.

    describealaign sets ``disposition:a:0=default+visual_impaired`` for the
    AD it just muxed in, and ``disposition:a:N=0`` for every original audio
    track. With ``--keep_original_default`` (*ad_default* False) it sets
    ``visual_impaired`` alone on the AD and ``default`` on the original it
    aligned against, which is output audio stream *reference_stream* + 1.
    A future ffmpeg-python option-ordering quirk or a manually-
    intervened mux could break that contract and produce a file that
    auto-plays the wrong track on Apple TV / webOS / Jellyfin clients —
    structurally valid, semantically wrong. Reject those before publish.
    """
    audio_streams = [s for s in probe.get("streams", []) if s.get("codec_type") == "audio"]
    if not audio_streams:
        logger.error("Output has no audio streams.")
        return False

    ad_stream = audio_streams[0]
    disp = ad_stream.get("disposition", {}) or {}
    if not disp.get("visual_impaired"):
        logger.error(
            "Output a:0 is missing visual_impaired disposition — AD muxing "
            "contract violated. disposition=%r", disp,
        )
        return False
    # Which output audio stream should be the default. The AD, unless the
    # original is kept as the default and there is one: a video with no sound
    # of its own still gets the AD as its default.
    if ad_default or len(audio_streams) == 1:
        expected_default = 0
    else:
        expected_default = reference_stream + 1
        if expected_default >= len(audio_streams):
            logger.error(
                "Output has %d audio streams, so the original aligned against "
                "(source audio %d) is missing.", len(audio_streams), reference_stream,
            )
            return False

    # Exactly one audio stream may carry the default flag. If two do, player
    # behaviour is undefined (often: the lower-index one wins, which is the
    # AD here, so it works by accident — but we refuse to rely on that).
    for i, s in enumerate(audio_streams):
        s_disp = s.get("disposition", {}) or {}
        if i == expected_default and not s_disp.get("default"):
            if i == 0:
                logger.error(
                    "Output a:0 is not default — players will not auto-play the AD. "
                    "disposition=%r", s_disp,
                )
            else:
                logger.error(
                    "Output a:%d, the original audio, is not default — players will "
                    "start on the AD. disposition=%r", i, s_disp,
                )
            return False
        if i != expected_default and s_disp.get("default"):
            logger.error(
                "Output a:%d unexpectedly has default disposition; only a:%d "
                "should. disposition=%r", i, expected_default, s_disp,
            )
            return False

    return True


def source_has_ad_track(path: Path) -> bool:
    """True if *path* already carries an audio stream flagged
    ``visual_impaired`` — i.e. an audio description has already been muxed in.

    Used to skip re-aligning an already-described file. Without this guard a
    duplicate webhook or a mid-drain restart re-aligns the file and stacks a
    *second* AD track, because ``_validate_media_output`` only requires
    ``audio_count >= source + 1`` and a double-mux satisfies that.

    Returns False on a probe failure: a transient ffprobe error must never
    block a legitimate first-time alignment.
    """
    probe = _ffprobe_json(path)
    if probe is None:
        return False
    for s in probe.get("streams", []):
        if s.get("codec_type") != "audio":
            continue
        if (s.get("disposition", {}) or {}).get("visual_impaired"):
            return True
    return False


def _container_duration(probe: dict) -> Optional[float]:
    fmt = probe.get("format") or {}
    raw = fmt.get("duration")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


# PAL/NTSC timebase gap: 25fps PAL runs 4.27% faster than 23.976fps film, so a
# PAL-mastered AD (slowed back to correct pitch) is ~4.27% *longer* than a
# native video. Conform only when the AD/video total-duration ratio is clearly
# in this band — a wider gap is a genuinely different cut and must not be
# silently time-warped onto the picture.
_PAL_CONFORM_MIN_RATIO = 1.02
_PAL_CONFORM_MAX_RATIO = 1.07
_FFMPEG_CONFORM_TIMEOUT_SEC = 600


def _conform_pal_audio(video_path: Path, audio_path: Path, work_dir: Path) -> Path:
    """Conform a PAL-timebase AD track to the video's duration.

    Returns a tempo-adjusted copy of *audio_path* (written into *work_dir*)
    whose total duration matches the video when the AD/video duration ratio
    falls in the PAL band; otherwise returns *audio_path* unchanged. The tempo
    change is pitch-preserving so narration stays natural. Any probe or encode
    failure falls back to the original AD — the rescue is best-effort and must
    never block an otherwise-normal alignment.
    """
    vprobe = _ffprobe_json(video_path)
    aprobe = _ffprobe_json(audio_path)
    if not vprobe or not aprobe:
        return audio_path
    vdur = _container_duration(vprobe)
    adur = _container_duration(aprobe)
    if not vdur or not adur or vdur <= 0:
        return audio_path
    ratio = adur / vdur
    if not (_PAL_CONFORM_MIN_RATIO <= ratio <= _PAL_CONFORM_MAX_RATIO):
        return audio_path

    # Unique per-video name so describealign's feature cache can't collide
    # across episodes that would otherwise share a generic scratch filename.
    conformed = work_dir / f"{video_path.stem}.conformed.mp3"
    logger.info(
        "AD track is %.2f%% longer than video (PAL timebase) — conforming with "
        "atempo=%.5f before alignment", (ratio - 1) * 100, ratio,
    )
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-i", str(audio_path),
        "-filter:a", f"atempo={ratio:.6f}",
        "-c:a", "libmp3lame", "-q:a", "2",
        str(conformed),
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=_FFMPEG_CONFORM_TIMEOUT_SEC, check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        logger.warning("AD conform failed (%s) — using original AD track", exc)
        return audio_path
    if proc.returncode != 0 or not conformed.exists():
        logger.warning(
            "AD conform ffmpeg exited %d — using original AD track: %s",
            proc.returncode, proc.stderr.strip()[:300],
        )
        return audio_path
    return conformed


def _parse_fps(stream: dict) -> float:
    """Best-effort frame rate parse from an ffprobe video stream dict."""
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = stream.get(key)
        if not raw or raw == "0/0":
            continue
        try:
            if "/" in raw:
                num, den = raw.split("/", 1)
                fps = float(num) / float(den)
            else:
                fps = float(raw)
            if 1.0 <= fps <= 240.0:
                return fps
        except (ValueError, ZeroDivisionError):
            continue
    return 24.0  # film-rate default; conservative for the absolute-loss floor


def _parse_seconds(raw) -> Optional[float]:
    """A finite number of seconds from an ffprobe field, or None ("N/A", missing, junk)."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _last_packet_end(
    path: Path, stream: str, duration: Optional[float], *, from_start: bool = False,
) -> Optional[float]:
    """Where stream *stream* ("a:0", "v:0") of *path* stops: its last timestamped
    packet's time plus that packet's length, on the file's own timeline.

    A container's duration does not say this: it is the longest track's, so a
    short track hides behind it. Only the last ``_TRACK_END_READ_SECONDS`` of the
    file (by *duration*) are read, or all of it with *from_start*. ffprobe's
    lines are read as they come and only the latest end is kept, so a whole
    two-hour file costs no memory. None when nothing timestamped was read or
    the probe fails.
    """
    start = 0.0 if from_start else max(0.0, (duration or 0.0) - _TRACK_END_READ_SECONDS)
    window = ["-read_intervals", f"{start:.3f}%"] if start > 0 else []
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", stream,
        *window,
        "-show_entries", "packet=pts_time,duration_time",
        "-of", "csv=p=0",
        str(path),
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except FileNotFoundError as exc:
        logger.warning("ffprobe packet read failed on %s: %s", path, exc)
        return None
    timeout = _FFPROBE_COUNT_TIMEOUT_SEC if from_start else _FFPROBE_TIMEOUT_SEC
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    end: Optional[float] = None
    try:
        # Each line is "pts_time,duration_time"; ffprobe prints them in that order.
        for line in proc.stdout:
            fields = line.strip().split(",")
            pts = _parse_seconds(fields[0]) if fields else None
            if pts is None:
                continue
            length = _parse_seconds(fields[1]) if len(fields) > 1 else None
            packet_end = pts + (length or 0.0)
            if end is None or packet_end > end:
                end = packet_end
        returncode = proc.wait()
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if returncode != 0:
        logger.warning("ffprobe packet read of %s in %s returned %d", stream, path, returncode)
        return None
    return end


def _stream_end(path: Path, stream: str, duration: Optional[float]) -> Optional[float]:
    """Where *stream* of *path* stops, or None when that cannot be established.
    The tail of the file is read first; a stream that stops before the tail,
    or has no timestamps there, is read again from the start, since a short
    description track is exactly what this is for.
    """
    end = _last_packet_end(path, stream, duration)
    tail_reads_everything = max(0.0, (duration or 0.0) - _TRACK_END_READ_SECONDS) == 0.0
    if end is None and not tail_reads_everything:
        end = _last_packet_end(path, stream, duration, from_start=True)
    return end


def _video_origin(path: Path, probe: dict) -> Optional[float]:
    """Where the primary video starts on *path*'s own timeline: the stream's
    start_time, else the container's, else its first packet's time. A remux
    usually moves a file's whole timeline (a broadcast capture starting at 10 s
    comes out starting at 0), so ends in two files are compared from here.
    """
    video, video_index = _primary_video_stream(probe)
    for raw in ((video or {}).get("start_time"), (probe.get("format") or {}).get("start_time")):
        origin = _parse_seconds(raw)
        if origin is not None:
            return origin
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", f"v:{max(video_index, 0)}",
        "-read_intervals", "%+#1",
        "-show_entries", "packet=pts_time",
        "-of", "csv=p=0",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_FFPROBE_TIMEOUT_SEC, check=False)
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        logger.warning("ffprobe first-packet read failed on %s: %s", path, exc)
        return None
    first = proc.stdout.strip().splitlines()
    return _parse_seconds(first[0].split(",")[0]) if proc.returncode == 0 and first else None


def _video_packet_count(path: Path, video_specifier_index: int = 0) -> Optional[int]:
    """Number of packets in video stream ``v:N`` of *path*, where N is
    *video_specifier_index*.

    Returns None on probe failure rather than 0, so the caller can
    distinguish "actually empty stream" (0) from "couldn't tell" (None) and
    treat the latter as a validation failure.

    The index must match the stream that ``_primary_video_stream`` picked,
    or cover art at position 0 will produce a misleading packet count
    (~1 packet) and either fail validation on good output or pass it on
    truncated output.
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", f"v:{video_specifier_index}",
        "-count_packets",
        "-show_entries", "stream=nb_read_packets",
        "-print_format", "json",
        str(path),
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=_FFPROBE_COUNT_TIMEOUT_SEC, check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        logger.warning("ffprobe -count_packets failed on %s: %s", path, exc)
        return None
    if proc.returncode != 0:
        logger.warning(
            "ffprobe -count_packets returned %d for %s: %s",
            proc.returncode, path, proc.stderr.strip(),
        )
        return None
    try:
        data = json.loads(proc.stdout)
        nb = data["streams"][0]["nb_read_packets"]
        return int(nb)
    except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValueError) as exc:
        logger.warning("ffprobe packet count parse failed for %s: %s", path, exc)
        return None


def _description_shortfall(
    source: Path, output: Path, src_probe: dict, out_probe: dict,
    src_duration: Optional[float], out_duration: Optional[float],
) -> Optional[tuple[float, float, float]]:
    """How long before the source ends the output's AD track (a:0) stops:
    ``(shortfall, description_ends, source_ends)`` in seconds from each file's
    own video origin, or None (logged) when an end or an origin cannot be read.

    The source ends at the earlier of its own sound (the track the engine
    aligned against and built the description on, so an AD track rendered
    from it ends with it) and its picture. A source whose sound stops before
    its picture already ends early in every player, whatever track plays
    (EchoFin finding D-1, 2026-11-11, seen on files describarr never touched),
    so the description is not held to more than its source; one whose sound
    runs on past its picture is done when the picture is. Each file counts from
    its own video origin, since a remux can move the whole timeline (a capture
    starting at 10 s comes out starting at 0).
    """
    reference = _reference_stream(_tracks_of(src_probe)) or 0
    src_origin = _video_origin(source, src_probe)
    out_origin = _video_origin(output, out_probe)
    src_sound_end = _stream_end(source, f"a:{reference}", src_duration)
    ad_end = _stream_end(output, "a:0", out_duration)
    if None in (src_origin, out_origin, src_sound_end, ad_end):
        logger.error(
            "Could not establish where the audio ends (source a:%d end %r origin %r, output AD end %r "
            "origin %r) — refusing to publish.", reference, src_sound_end, src_origin, ad_end, out_origin,
        )
        return None
    source_ends = src_sound_end - src_origin
    # The picture's end only ever lowers the bar, so when it cannot be read the
    # sound's end, the stricter of the two, stands.
    _, src_video_idx = _primary_video_stream(src_probe)
    src_picture_end = _stream_end(source, f"v:{max(src_video_idx, 0)}", src_duration)
    if src_picture_end is not None:
        source_ends = min(source_ends, src_picture_end - src_origin)
    description_ends = ad_end - out_origin
    return source_ends - description_ends, description_ends, source_ends


def _validate_media_output(source: Path, output: Path, ad_default: bool = True,
                           reference_stream: int = 0) -> bool:
    """
    Validate that *output* is structurally sound enough to overwrite *source*.

    Returns True if every gate passes. On any failure, logs why and returns
    False — the caller treats that as a discarded alignment.

    Gates:
      1. ffprobe both files cleanly.
      2. Output has a real video stream with matching codec/width/height.
      3. Output has at least source's audio stream count + 1 (the AD track),
         flagged visual impaired, labelled English, and the default unless
         *ad_default* is False, when the original at *reference_stream* is.
      4. Output container duration is within tolerance of source.
      5. Output video packet count is within tolerance of source — both a
         relative ratio (≥95%) AND an absolute floor (lose no more than ~10 s
         worth of frames). Catches truncation that duration alone misses
         (e.g. a container header that claims the right duration but only
         has 3 s of video packets in it).
      6. The AD track (a:0) ends no more than ``_MAX_AD_SHORTFALL_SECONDS``
         before the source does (the earlier of its own sound and its
         picture), so a player does not stop the file early while the AD
         track plays.
    """
    src_probe = _ffprobe_json(source)
    if src_probe is None:
        logger.error("Cannot ffprobe source video %s — refusing to publish output.", source)
        return False
    out_probe = _ffprobe_json(output)
    if out_probe is None:
        logger.error("Cannot ffprobe alignment output %s — refusing to publish.", output)
        return False

    src_video, src_video_idx = _primary_video_stream(src_probe)
    out_video, out_video_idx = _primary_video_stream(out_probe)
    if src_video is None:
        logger.error("Source has no primary video stream: %s", source)
        return False
    if out_video is None:
        logger.error("Output has no primary video stream: %s", output)
        return False

    # Stream-copy preserves codec and dimensions; if any of these change,
    # something has gone deeply wrong.
    for key in ("codec_name", "width", "height"):
        if src_video.get(key) != out_video.get(key):
            logger.error(
                "Output video %s mismatch: source=%r output=%r",
                key, src_video.get(key), out_video.get(key),
            )
            return False

    src_audio = _audio_stream_count(src_probe)
    out_audio = _audio_stream_count(out_probe)
    expected_audio = max(1, src_audio + 1)  # AD track on top of whatever was there
    if out_audio < expected_audio:
        logger.error(
            "Output audio stream count %d < expected %d (source had %d).",
            out_audio, expected_audio, src_audio,
        )
        return False

    # describealaign mux contract: output a:0 is the AD track with
    # `default+visual_impaired` disposition, every other audio is non-default
    # (or, with ad_default False, the original aligned against is the default).
    # If that contract is broken (e.g. ffmpeg-python option-ordering shift
    # demoted the AD track or left the source's default disposition intact),
    # Apple TV / Jellyfin clients will auto-play the wrong track even though
    # the file is structurally valid. Refuse to publish in that case.
    if not _has_expected_audio_disposition(out_probe, ad_default, reference_stream):
        return False

    # And it must say what language it is in; see _has_expected_ad_language.
    if not _has_expected_ad_language(out_probe, output):
        return False

    # describealaign maps every source subtitle stream through the mux
    # (original['s'] in each write path), so a drop means the mux went wrong
    # and would silently strip subtitles from the library file. describarr
    # only ever ADDS an audio track, so subtitle count must never regress.
    src_subs = _subtitle_stream_count(src_probe)
    out_subs = _subtitle_stream_count(out_probe)
    if out_subs < src_subs:
        logger.error(
            "Output dropped subtitle streams: source had %d, output has %d — "
            "refusing to publish.", src_subs, out_subs,
        )
        return False

    src_duration = _container_duration(src_probe)
    out_duration = _container_duration(out_probe)
    if src_duration is None or out_duration is None:
        logger.warning(
            "Could not read container duration (src=%r out=%r); skipping duration gate.",
            src_duration, out_duration,
        )
    else:
        lower_tol = max(5.0, min(30.0, src_duration * 0.005))
        upper_tol = max(30.0, min(120.0, src_duration * 0.02))
        if out_duration < src_duration - lower_tol:
            logger.error(
                "Output duration %.1fs is too short (source %.1fs, tolerance -%.1fs).",
                out_duration, src_duration, lower_tol,
            )
            return False
        if out_duration > src_duration + upper_tol:
            logger.error(
                "Output duration %.1fs is too long (source %.1fs, tolerance +%.1fs).",
                out_duration, src_duration, upper_tol,
            )
            return False

    # Count packets in the *primary* video stream — not v:0 — so a file
    # whose v:0 is cover art doesn't validate the 1-frame cover stream
    # while the real video is silently truncated.
    src_packets = _video_packet_count(source, src_video_idx)
    out_packets = _video_packet_count(output, out_video_idx)
    if src_packets is None or out_packets is None:
        logger.error(
            "Could not packet-count one of the files (src=%r out=%r) — refusing to publish.",
            src_packets, out_packets,
        )
        return False
    fps = _parse_fps(src_video)
    abs_loss_packets = max(1, int(fps * _MAX_MISSING_SECONDS_OF_VIDEO))
    required = max(int(src_packets * _PACKET_RATIO_FLOOR), src_packets - abs_loss_packets)
    if out_packets < required:
        logger.error(
            "Output has %d video packets, need ≥ %d (source %d, fps %.2f, "
            "ratio floor %.2f, absolute loss floor %ds=%d packets).",
            out_packets, required, src_packets, fps,
            _PACKET_RATIO_FLOOR, _MAX_MISSING_SECONDS_OF_VIDEO, abs_loss_packets,
        )
        return False

    # Gate 6: where the AD track stops, against where the source already stops
    # (see _description_shortfall).
    measured = _description_shortfall(source, output, src_probe, out_probe, src_duration, out_duration)
    if measured is None:
        return False
    shortfall, description_ends, source_ends = measured
    if shortfall > _MAX_AD_SHORTFALL_SECONDS:
        logger.error(
            "Output AD track ends at %.1fs, %.1fs before the source does (%.1fs); a player "
            "would stop the file there — refusing to publish.",
            description_ends, shortfall, source_ends,
        )
        return False

    logger.info(
        "Output validation passed: codec=%s %dx%d audio=%d→%d duration=%.1fs packets=%d→%d (%.1f%%)",
        out_video.get("codec_name"), out_video.get("width"), out_video.get("height"),
        src_audio, out_audio, out_duration or -1.0,
        src_packets, out_packets, 100.0 * out_packets / max(1, src_packets),
    )
    return True
