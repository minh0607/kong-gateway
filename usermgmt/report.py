"""Usage report aggregation over the Kong request log.

Reads the file-log plugin output (`requests.log` + logrotate's dated
`requests.log-YYYYMMDD[.gz]` files) and aggregates per request to the finest
grain the portal pivots on: consumer x source-IP x model x day. The browser
sums these rows into whatever grouping the viewer selects.

All three dimensions + tokens are already present per log line
(`client_ip`, `consumer.username`, `service.name`, `tokens_*`, `started_at`);
this module only filters by `started_at` and tallies. Timestamps are epoch-ms;
day labels use the project's fixed Vietnam offset (UTC+7, no DST), matching the
audit log's bucketing convention.

Guardrails (the single gunicorn worker also answers /auth/check, so a runaway
report must never monopolise it): a non-blocking lock serialises reports
(concurrent callers get 503), the scan has both a line cap and a wall-clock
deadline, and the result cardinality is hard-capped even after the day-collapse
fallback. Any of these trip `meta.truncated` so the UI can warn.
"""

from __future__ import annotations

import datetime
import glob
import gzip
import json
import os
import re
import threading
import time
import zlib
from typing import Any, Optional

from flask import Blueprint, jsonify, request

_cfg = None

# Vietnam is a fixed UTC+7 offset with no DST (same convention as audit.py).
_VN_TZ = datetime.timezone(datetime.timedelta(hours=7))

# Safety caps: a report query must never exhaust the worker, however wide the
# range or large the logs.
_MAX_SCAN_LINES = 5_000_000       # stop scanning after this many lines
_SCAN_DEADLINE_SEC = 8.0          # ...or this much wall-clock, whichever first
_MAX_ROWS = 20_000                # collapse the day dimension past this
_MAX_ROWS_HARD = 60_000           # ...and stop entirely past this (post-collapse)

_DAY_MS = 86_400_000
_MAX_EPOCH_MS = 4_102_444_800_000  # 2100-01-01; rejects absurd inputs cheaply

_DATED_RE = re.compile(r"requests\.log-(\d{8})(?:\.gz)?$")
_DATE_ARG_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Only one report scan at a time — the worker also serves auth.
_scan_lock = threading.Lock()


def configure(cfg) -> None:
    global _cfg
    _cfg = cfg


def _reqlog_dir() -> str:
    return _cfg.reqlog_dir


def _vn_day(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000, _VN_TZ).strftime("%Y-%m-%d")


def _vn_midnight_ms(date_str: str) -> int:
    d = datetime.datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=_VN_TZ)
    return int(d.timestamp() * 1000)


def _parse_range(from_s: Optional[str], to_s: Optional[str]) -> tuple[int, int, Optional[str]]:
    """Resolve from/to args to [from_ms, to_ms). Accepts epoch-ms or YYYY-MM-DD.

    Defaults: last 30 days ending now. Rejects malformed dates and out-of-range
    epochs with an error string rather than raising.
    """
    now_ms = int(time.time() * 1000)

    def one(v: Optional[str], *, is_to: bool) -> tuple[Optional[int], Optional[str]]:
        label = "to" if is_to else "from"
        if v is None or v == "":
            return None, None
        v = v.strip()
        if _DATE_ARG_RE.match(v):
            try:
                base = _vn_midnight_ms(v)
            except ValueError:
                return None, f"bad {label} date"
            # inclusive end-of-day for a bare 'to' date
            return (base + _DAY_MS if is_to else base), None
        if re.fullmatch(r"[0-9]{1,16}", v):  # ASCII digits only; cap length so int() can't choke
            ms = int(v)
            if ms > _MAX_EPOCH_MS:
                return None, f"{label} out of range"
            return ms, None
        return None, f"bad {label} value"

    from_ms, e1 = one(from_s, is_to=False)
    to_ms, e2 = one(to_s, is_to=True)
    if e1:
        return 0, 0, e1
    if e2:
        return 0, 0, e2
    if to_ms is None:
        to_ms = now_ms
    if from_ms is None:
        from_ms = to_ms - 30 * _DAY_MS
    if from_ms < 0:
        from_ms = 0
    if from_ms >= to_ms:
        return 0, 0, "from must be before to"
    return from_ms, to_ms, None


def _candidate_files(from_ms: int, to_ms: int) -> list[str]:
    """Current log first, then dated files (newest day first) whose name-day
    overlaps [from-1d, to+1d].

    Newest-first means that if the scan is truncated, the data dropped is the
    oldest — deterministic rather than arbitrary. The 1-day margin absorbs
    logrotate's rename timing (a dated file's name is the rotation day, not the
    exact span of its contents); correctness comes from the per-line started_at
    filter, not the filename.
    """
    d = _reqlog_dir()
    out: list[str] = []
    cur = os.path.join(d, "requests.log")
    if os.path.exists(cur):
        out.append(cur)
    lo = _vn_day(max(0, from_ms - _DAY_MS))
    hi = _vn_day(min(_MAX_EPOCH_MS, to_ms + _DAY_MS))
    dated: list[tuple[str, str]] = []  # (date-key, path), sortable
    unknown: list[str] = []
    for p in glob.glob(os.path.join(d, "requests.log-*")):
        m = _DATED_RE.search(os.path.basename(p))
        if not m:
            unknown.append(p)  # unknown naming -> include rather than risk dropping data
            continue
        dt = m.group(1)
        dstr = f"{dt[0:4]}-{dt[4:6]}-{dt[6:8]}"
        if lo <= dstr <= hi:
            dated.append((dstr, p))
    dated.sort(reverse=True)  # newest day first
    out.extend(p for _d, p in dated)
    out.extend(unknown)
    return out


def _open_text(path: str):
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, "r", encoding="utf-8", errors="replace")


def _blank() -> dict[str, int]:
    return {"req": 0, "err": 0, "tt": 0, "tp": 0, "tc": 0, "ing": 0, "eg": 0}


def _collapse_day(agg: dict) -> dict:
    """Re-key an aggregate dropping the day dimension, summing collisions."""
    merged: dict = {}
    for (consumer, ip, model, _day), o in agg.items():
        k = (consumer, ip, model, "")
        m = merged.get(k)
        if m is None:
            merged[k] = dict(o)
        else:
            for f in m:
                m[f] += o[f]
    return merged


def aggregate(from_ms: int, to_ms: int) -> dict[str, Any]:
    agg: dict = {}
    scanned = 0
    truncated = False
    collapsed = False
    earliest: Optional[int] = None
    deadline = time.monotonic() + _SCAN_DEADLINE_SEC

    for path in _candidate_files(from_ms, to_ms):
        if truncated:
            break
        try:
            with _open_text(path) as f:
                for line in f:
                    s = line.strip()
                    if not s or s[0] != "{":
                        continue
                    scanned += 1
                    if scanned > _MAX_SCAN_LINES or (
                        scanned % 2000 == 0 and time.monotonic() > deadline
                    ):
                        truncated = True
                        break
                    try:
                        d = json.loads(s)
                    except json.JSONDecodeError:
                        continue
                    t = d.get("started_at") or 0
                    if not isinstance(t, (int, float)) or not (0 < t <= _MAX_EPOCH_MS):
                        continue
                    if earliest is None or t < earliest:
                        earliest = t
                    if t < from_ms or t >= to_ms:
                        continue
                    consumer = (d.get("consumer") or {}).get("username") or ""
                    model = (d.get("service") or {}).get("name") or ""
                    ip = d.get("client_ip") or ""
                    day = "" if collapsed else _vn_day(t)
                    key = (consumer, ip, model, day)
                    o = agg.get(key)
                    if o is None:
                        if not collapsed and len(agg) >= _MAX_ROWS:
                            agg = _collapse_day(agg)
                            collapsed = True
                            key = (consumer, ip, model, "")
                            o = agg.get(key)
                        if collapsed and o is None and len(agg) >= _MAX_ROWS_HARD:
                            truncated = True
                            break
                        if o is None:
                            o = _blank()
                            agg[key] = o
                    o["req"] += 1
                    rs = d.get("response") or {}
                    st = rs.get("status") or 0
                    if st >= 500:
                        o["err"] += 1
                    o["tt"] += d.get("tokens_total") or 0
                    o["tp"] += d.get("tokens_prompt") or 0
                    o["tc"] += d.get("tokens_completion") or 0
                    o["ing"] += (d.get("request") or {}).get("size") or 0
                    o["eg"] += rs.get("size") or 0
        except (OSError, EOFError, zlib.error):
            # unreadable / truncated-gz (e.g. caught mid-compression) -> skip file
            continue

    rows = [
        {
            "consumer": k[0],
            "ip": k[1],
            "model": k[2],
            "day": k[3],
            "req": o["req"],
            "err": o["err"],
            "tok_total": o["tt"],
            "tok_prompt": o["tp"],
            "tok_completion": o["tc"],
            "ingress": o["ing"],
            "egress": o["eg"],
        }
        for k, o in agg.items()
    ]
    return {
        "meta": {
            "from": from_ms,
            "to": to_ms,
            "generated_at": int(time.time() * 1000),
            "earliest_retained": earliest,
            "daily_collapsed": collapsed,
            "truncated": truncated,
            "rows_scanned": scanned,
        },
        "rows": rows,
    }


bp = Blueprint("report", __name__)


@bp.route("/report/api")
def report_api():
    from auth import get_session_user, require_admin

    @require_admin
    def inner():
        from_ms, to_ms, err = _parse_range(
            request.args.get("from"), request.args.get("to")
        )
        if err:
            return jsonify({"error": err}), 400

        # The single worker also serves /auth/check — never run two scans at once.
        if not _scan_lock.acquire(blocking=False):
            return jsonify({"error": "a report is already running, try again"}), 503
        try:
            result = aggregate(from_ms, to_ms)
        finally:
            _scan_lock.release()

        import audit
        from utils import client_ip

        s = get_session_user() or {"u": "anonymous", "r": None}
        audit.write(
            "report.view",
            actor=s["u"],
            actor_role=s["r"],
            ip=client_ip(),
            details={
                "from": from_ms,
                "to": to_ms,
                "rows": len(result["rows"]),
            },
        )
        return jsonify(result)

    return inner()
