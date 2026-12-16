"""Daily JSONL request log, terminal warning stream, and feedback summary for the proxy."""

from __future__ import annotations

import json
import logging
import math
import re
import statistics
import threading
from collections import Counter
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any, TextIO

from llmswitch.translate.common import RequestRecord

logger = logging.getLogger(__name__)

_COUNT_KEYS = ("requests", "input_failed", "breaker_open", "remedy_failed", "upstream_errors")
_LOG_FILE_RE = re.compile(r"^proxy-(\d{8})\.jsonl$")
_STANDARD_KINDS = ("alias", "internal", "pass")


def _format_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return "%.1f" % value


def _percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, max(0, math.ceil(fraction * len(sorted_values)) - 1))
    return sorted_values[index]


def _format_counter(counter: Counter[str]) -> str:
    return " ".join("%s=%d" % (key, count) for key, count in sorted(counter.items()))


class ProxyLog:
    """Writes one JSON line per request to daily proxy logs and formats terminal warnings."""

    def __init__(self, folder: Path, log_text: bool, warn_stream: TextIO) -> None:
        self.folder = Path(folder)
        self.log_text = log_text
        self.warn_stream = warn_stream
        self.counts: Counter[str] = Counter({name: 0 for name in _COUNT_KEYS})
        self._lock = threading.Lock()

    def write(self, rec: RequestRecord) -> None:
        day_stamp = datetime.now().strftime("%Y%m%d")
        line = rec.to_json(self.log_text) + "\n"
        with self._lock:
            self.folder.mkdir(parents=True, exist_ok=True)
            target = self.folder / ("proxy-%s.jsonl" % day_stamp)
            with open(target, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
            self._update_counts(rec)

    def _update_counts(self, rec: RequestRecord) -> None:
        self.counts["requests"] += 1
        if rec.input.startswith("failed:"):
            self.counts["input_failed"] += 1
            if rec.input == "failed:circuit-open":
                self.counts["breaker_open"] += 1
        if rec.remedy.startswith("failed:"):
            self.counts["remedy_failed"] += 1
        if (rec.upstream_status is not None and rec.upstream_status >= 500) or (
            rec.error is not None and rec.error.startswith("upstream")
        ):
            self.counts["upstream_errors"] += 1

    def warn(self, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self.warn_stream.write("%s %s\n" % (timestamp, message))
            if hasattr(self.warn_stream, "flush"):
                self.warn_stream.flush()


def read_records(folder: Path, days: int = 7, now: datetime | None = None) -> list[dict]:
    """Read proxy JSONL records from the last ``days`` calendar days inclusive of ``now``."""
    root = Path(folder)
    if days <= 0 or not root.is_dir():
        return []

    today = (now or datetime.now()).date()
    matching_files: list[Path] = []
    for entry in root.iterdir():
        if not entry.is_file():
            continue
        match = _LOG_FILE_RE.fullmatch(entry.name)
        if not match:
            continue
        stamp = match.group(1)
        try:
            file_date = date(int(stamp[0:4]), int(stamp[4:6]), int(stamp[6:8]))
        except ValueError:
            continue
        age_days = (today - file_date).days
        if 0 <= age_days < days:
            matching_files.append(entry)

    matching_files.sort(key=lambda item: item.name)
    records: list[dict] = []
    for file_path in matching_files:
        try:
            with open(file_path, encoding="utf-8", errors="replace") as handle:
                for line_number, raw_line in enumerate(handle, start=1):
                    text = raw_line.strip()
                    if not text:
                        continue
                    try:
                        parsed = json.loads(text)
                    except ValueError:
                        logger.debug("Skipping malformed proxy log line %s:%d", file_path, line_number)
                        continue
                    if isinstance(parsed, dict):
                        records.append(parsed)
        except OSError as exc:
            logger.warning("Failed to read proxy log %s: %s", file_path, exc)
    return records


def summarize(records: list[dict], cache_stats: Mapping[str, Any] | None) -> str:
    """Format the body of the ``== translation proxy ==`` section for feedback bundles."""
    total = len(records)
    kind_counts: Counter[str] = Counter()
    alias_counts: Counter[str] = Counter()
    korean_turns = 0

    input_translated = 0
    input_cached = 0
    input_skipped_low = 0
    input_failed_reasons: Counter[str] = Counter()
    translate_ms_values: list[float] = []
    parts_translated = 0
    parts_skipped_payload = 0

    answer_counts: Counter[str] = Counter()
    hold_ms_values: list[float] = []
    remedy_translated = 0
    remedy_rewritten = 0
    remedy_failed_reasons: Counter[str] = Counter()

    mid_switch_count = 0
    english_preface_tool_turn_count = 0
    client_disconnected_count = 0
    upstream_midstream_count = 0
    other_error_count = 0

    for record in records:
        kind = str(record.get("kind") or "unknown")
        kind_counts[kind] += 1

        model_name = record.get("model")
        if isinstance(model_name, str) and model_name:
            alias_counts[model_name] += 1

        if record.get("korean_turn"):
            korean_turns += 1

        input_status = str(record.get("input") or "none")
        if input_status == "translated":
            input_translated += 1
        elif input_status == "cached":
            input_cached += 1
        elif input_status == "skipped-low-hangul":
            input_skipped_low += 1
        elif input_status.startswith("failed:"):
            reason = input_status.split(":", 1)[1] or "unknown"
            input_failed_reasons[reason] += 1

        translate_ms = record.get("translate_ms")
        if isinstance(translate_ms, (int, float)) and not isinstance(translate_ms, bool) and translate_ms > 0:
            translate_ms_values.append(float(translate_ms))

        parts_translated += int(record.get("input_parts_translated") or 0)
        parts_skipped_payload += int(record.get("input_parts_skipped_payload") or 0)

        answer = record.get("answer")
        if isinstance(answer, str) and answer:
            answer_counts[answer] += 1

        hold_ms = record.get("hold_ms")
        if isinstance(hold_ms, (int, float)) and not isinstance(hold_ms, bool):
            hold_ms_values.append(float(hold_ms))

        remedy = str(record.get("remedy") or "off")
        if remedy == "translated":
            remedy_translated += 1
        elif remedy == "rewritten":
            remedy_rewritten += 1
        elif remedy.startswith("failed:"):
            remedy_reason = remedy.split(":", 1)[1] or "unknown"
            remedy_failed_reasons[remedy_reason] += 1

        if record.get("mid_switch"):
            mid_switch_count += 1

        if record.get("english_preface_tool_turn") or answer == "english-preface-tool-turn":
            english_preface_tool_turn_count += 1

        error = record.get("error")
        if isinstance(error, str) and error:
            if error == "client-disconnected":
                client_disconnected_count += 1
            elif error.startswith("upstream-midstream"):
                upstream_midstream_count += 1
            else:
                other_error_count += 1

    kind_parts = ["%s=%d" % (name, kind_counts[name]) for name in _STANDARD_KINDS]
    for extra_kind in sorted(kind_counts):
        if extra_kind not in _STANDARD_KINDS:
            kind_parts.append("%s=%d" % (extra_kind, kind_counts[extra_kind]))

    korean_pct = (100.0 * korean_turns / total) if total > 0 else 0.0

    input_failed_total = sum(input_failed_reasons.values())
    cache_attempts = input_cached + input_translated + input_failed_total
    if cache_attempts > 0:
        cache_hit_text = "%.1f%% (%d/%d)" % (100.0 * input_cached / cache_attempts, input_cached, cache_attempts)
    else:
        cache_hit_text = "n/a"

    input_line = "input: translated=%d cached=%d" % (input_translated, input_cached)
    if input_skipped_low > 0:
        input_line += " skipped_low_hangul=%d" % input_skipped_low
    input_line += " failed=%d" % input_failed_total
    if input_failed_reasons:
        input_line += " (%s)" % _format_counter(input_failed_reasons)
    input_line += " cache_hit=%s" % cache_hit_text

    if translate_ms_values:
        translate_ms_line = "translate_ms: median=%s" % _format_number(statistics.median(translate_ms_values))
    else:
        translate_ms_line = "translate_ms: n/a"

    answers_line = "answers: %s" % (_format_counter(answer_counts) if answer_counts else "(none)")

    if hold_ms_values:
        sorted_holds = sorted(hold_ms_values)
        hold_line = "hold_ms: median=%s p95=%s max=%s" % (
            _format_number(statistics.median(sorted_holds)),
            _format_number(_percentile(sorted_holds, 0.95)),
            _format_number(sorted_holds[-1]),
        )
    else:
        hold_line = "hold_ms: n/a"

    remedy_failed_total = sum(remedy_failed_reasons.values())
    remedy_line = "remedy: translated=%d rewritten=%d failed=%d" % (
        remedy_translated,
        remedy_rewritten,
        remedy_failed_total,
    )
    if remedy_failed_reasons:
        remedy_line += " (%s)" % _format_counter(remedy_failed_reasons)

    error_line = "errors: client_disconnected=%d upstream_midstream=%d" % (
        client_disconnected_count,
        upstream_midstream_count,
    )
    if other_error_count > 0:
        error_line += " other=%d" % other_error_count

    if cache_stats is not None:
        cache_line = "cache: rows=%d bytes=%d" % (
            int(cache_stats.get("rows", 0)),
            int(cache_stats.get("bytes", 0)),
        )
        journal_mode = cache_stats.get("journal_mode")
        if isinstance(journal_mode, str) and journal_mode:
            cache_line += " journal_mode=%s" % journal_mode
    else:
        cache_line = "cache: 캐시 없음"

    aliases_line = "aliases: %s" % (_format_counter(alias_counts) if alias_counts else "(none)")

    lines = [
        "requests: total=%d %s" % (total, " ".join(kind_parts)),
        aliases_line,
        "korean_turns: %d/%d (%.1f%%)" % (korean_turns, total, korean_pct),
        input_line,
        translate_ms_line,
        "input_parts: translated=%d skipped_payload=%d" % (parts_translated, parts_skipped_payload),
        answers_line,
        hold_line,
        remedy_line,
        "mid_switch: %d" % mid_switch_count,
        "english_preface_tool_turn: %d" % english_preface_tool_turn_count,
        error_line,
        cache_line,
    ]
    return "\n".join(lines)
