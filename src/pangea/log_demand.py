"""Client-side log timestamp parsing, filtering, and follow diff helpers."""
from datetime import datetime, timezone
import re
import time

PREFIX = 'log-demand:'
PREVIOUS_PREFIX = 'logs-previous:'
INTEREST_SECONDS = 60
REFRESH_SECONDS = 2
LOG_MAX_BYTES = 65536
LOG_MAX_LINES = 500
MAX_SINCE_SECONDS = 30 * 86400

_RELATIVE_SINCE_RE = re.compile(r'^([1-9][0-9]{0,5})(s|m|h|d)$')
_RFC3339_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})$'
)
_UNIT_SECONDS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}


def parse_rfc3339(value: str) -> float:
    """Parse an RFC3339 timestamp (with up to nanosecond precision) to UTC epoch seconds."""
    match = _RFC3339_RE.fullmatch(value)
    if not match:
        raise ValueError('Invalid RFC3339 timestamp')
    date_part, time_part, frac, tz_part = match.groups()
    micro = ('.' + frac[:6].ljust(6, '0')) if frac else ''
    tz = '+00:00' if tz_part == 'Z' else tz_part
    dt = datetime.fromisoformat(f'{date_part}T{time_part}{micro}{tz}')
    return dt.astimezone(timezone.utc).timestamp()


def parse_since(value: str, now: float | None = None) -> float:
    """Parse relative duration (e.g. 15m, 2h, 1d) or RFC3339 timestamp to UTC epoch seconds."""
    if not isinstance(value, str):
        raise ValueError('since must be a string')
    rel = _RELATIVE_SINCE_RE.fullmatch(value)
    if rel:
        amount = int(rel.group(1))
        seconds = amount * _UNIT_SECONDS[rel.group(2)]
        if seconds > MAX_SINCE_SECONDS:
            raise ValueError('since duration exceeds 30d limit')
        base = time.time() if now is None else now
        return base - seconds
    return parse_rfc3339(value)


def parse_line_timestamp(line: str) -> float | None:
    """Extract leading RFC3339 timestamp emitted by `kubectl logs --timestamps`, if present."""
    if not line:
        return None
    head = line.split(' ', 1)[0]
    try:
        return parse_rfc3339(head)
    except ValueError:
        return None


def filter_log_text(
    text: str,
    *,
    tail: int | None = None,
    since_ts: float | None = None,
    max_bytes: int = LOG_MAX_BYTES,
) -> tuple[str, bool, int]:
    """Filter log text by optional timestamp cutoff, line count, and trailing UTF-8 byte budget."""
    if not text:
        return ('', False, 0)
    trailing_nl = text.endswith('\n')
    lines = text.splitlines()
    if since_ts is not None and lines:
        parsed = [parse_line_timestamp(line) for line in lines]
        if any(ts is not None for ts in parsed):
            kept: list[str] = []
            keep_cont = False
            for line, ts in zip(lines, parsed):
                if ts is not None:
                    keep_cont = ts >= since_ts
                    if keep_cont:
                        kept.append(line)
                elif keep_cont:
                    kept.append(line)
            lines = kept
    if tail is not None:
        lines = lines[-tail:] if tail > 0 else []
    out = '\n'.join(lines) + ('\n' if trailing_nl and lines else '')
    encoded = out.encode('utf-8', errors='replace')
    truncated = len(encoded) > max_bytes
    if truncated:
        out = encoded[-max_bytes:].decode('utf-8', errors='ignore')
    line_count = len(out.splitlines()) if out else 0
    return (out, truncated, line_count)


def diff_follow_lines(previous_lines: list[str], current_lines: list[str]) -> list[str]:
    """Return newly added lines when polling snapshots in `pangea logs --follow`."""
    if not current_lines:
        return []
    if not previous_lines:
        return list(current_lines)
    max_overlap = min(len(previous_lines), len(current_lines))
    for k in range(max_overlap, 0, -1):
        if previous_lines[-k:] == current_lines[:k]:
            return list(current_lines[k:])
    last_prev_ts: float | None = None
    for line in reversed(previous_lines):
        ts = parse_line_timestamp(line)
        if ts is not None:
            last_prev_ts = ts
            break
    if last_prev_ts is not None:
        parsed = [parse_line_timestamp(line) for line in current_lines]
        if any(ts is not None for ts in parsed):
            kept: list[str] = []
            keep_cont = False
            for line, ts in zip(current_lines, parsed):
                if ts is not None:
                    keep_cont = ts > last_prev_ts
                    if keep_cont:
                        kept.append(line)
                elif keep_cont:
                    kept.append(line)
            return kept
    return list(current_lines)


