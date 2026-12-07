import datetime
import gzip
import json
import os

import pytest

import report
from config import Config

pytestmark = pytest.mark.unit

_VN_TZ = datetime.timezone(datetime.timedelta(hours=7))


@pytest.fixture(autouse=True)
def _cfg(tmp_data_dir, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "mail.internal")
    reqlog = os.path.join(tmp_data_dir, "reqlog")
    os.makedirs(reqlog, exist_ok=True)
    monkeypatch.setenv("REQLOG_DIR", reqlog)
    cfg = Config.from_env()
    report.configure(cfg)
    yield cfg


def _ms(y, mo, d, h=12, mi=0, *, tz=datetime.timezone.utc) -> int:
    return int(datetime.datetime(y, mo, d, h, mi, tzinfo=tz).timestamp() * 1000)


def _line(**over) -> str:
    row = {
        "started_at": over.get("started_at", _ms(2026, 12, 3)),
        "client_ip": over.get("ip", "10.1.1.20"),
        "consumer": {"username": over["consumer"]} if over.get("consumer") else None,
        "service": {"name": over.get("model", "svc-gemma-27b")},
        "response": {"status": over.get("status", 200), "size": over.get("egress", 800)},
        "request": {"size": over.get("ingress", 400)},
        "tokens_total": over.get("tt", 500),
        "tokens_prompt": over.get("tp", 300),
        "tokens_completion": over.get("tc", 200),
    }
    return json.dumps(row)


def _write(name, lines, *, gz=False):
    path = os.path.join(os.environ["REQLOG_DIR"], name)
    if gz:
        with gzip.open(path, "wt", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    else:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return path


def _row(rows, consumer, ip, model):
    for r in rows:
        if r["consumer"] == consumer and r["ip"] == ip and r["model"] == model:
            return r
    return None


def test_aggregates_by_consumer_ip_model():
    _write("requests.log", [
        _line(consumer="proj-a", ip="10.0.0.1", model="svc-x", tt=100),
        _line(consumer="proj-a", ip="10.0.0.1", model="svc-x", tt=50),
        _line(consumer="proj-a", ip="10.0.0.2", model="svc-x", tt=10),
        _line(consumer="proj-b", ip="10.0.0.1", model="svc-y", tt=7),
    ])
    out = report.aggregate(_ms(2026, 12, 1), _ms(2026, 12, 10))
    rows = out["rows"]
    a1 = _row(rows, "proj-a", "10.0.0.1", "svc-x")
    assert a1["req"] == 2 and a1["tok_total"] == 150
    assert _row(rows, "proj-a", "10.0.0.2", "svc-x")["req"] == 1
    assert _row(rows, "proj-b", "10.0.0.1", "svc-y")["tok_total"] == 7


def test_filters_by_started_at():
    _write("requests.log", [
        _line(consumer="p", started_at=_ms(2026, 11, 1)),   # before
        _line(consumer="p", started_at=_ms(2026, 12, 3)),   # inside
        _line(consumer="p", started_at=_ms(2027, 1, 1)),    # after
    ])
    out = report.aggregate(_ms(2026, 12, 1), _ms(2026, 12, 31))
    total_req = sum(r["req"] for r in out["rows"])
    assert total_req == 1
    # earliest_retained still reflects the oldest line seen, even if out of range
    assert out["meta"]["earliest_retained"] == _ms(2026, 11, 1)


def test_day_bucket_uses_vietnam_offset():
    # 2026-12-03 20:00 UTC == 2026-12-04 03:00 in VN (+7)
    t = _ms(2026, 12, 3, 20, 0)
    _write("requests.log", [_line(consumer="p", started_at=t)])
    out = report.aggregate(_ms(2026, 12, 1), _ms(2026, 12, 10))
    assert out["rows"][0]["day"] == "2026-12-04"


def test_counts_5xx_errors_only():
    _write("requests.log", [
        _line(consumer="p", status=200),
        _line(consumer="p", status=404),
        _line(consumer="p", status=500),
        _line(consumer="p", status=503),
    ])
    out = report.aggregate(_ms(2026, 12, 1), _ms(2026, 12, 10))
    r = out["rows"][0]
    assert r["req"] == 4 and r["err"] == 2


def test_unauthenticated_rows_have_empty_consumer():
    _write("requests.log", [_line(consumer=None, ip="10.9.9.9")])
    out = report.aggregate(_ms(2026, 12, 1), _ms(2026, 12, 10))
    assert out["rows"][0]["consumer"] == ""


def test_reads_gzip_dated_file():
    _write("requests.log-20261203", [_line(consumer="plain", tt=42)])
    _write("requests.log-20261202.gz", [_line(consumer="gz", tt=9, started_at=_ms(2026, 12, 2))], gz=True)
    out = report.aggregate(_ms(2026, 12, 1), _ms(2026, 12, 10))
    assert _row(out["rows"], "gz", "10.1.1.20", "svc-gemma-27b")["tok_total"] == 9
    assert _row(out["rows"], "plain", "10.1.1.20", "svc-gemma-27b")["tok_total"] == 42


def test_ignores_dated_files_out_of_range():
    _write("requests.log-20260101.gz", [_line(consumer="jan", started_at=_ms(2026, 1, 1))], gz=True)
    _write("requests.log", [_line(consumer="now", started_at=_ms(2026, 12, 3))])
    out = report.aggregate(_ms(2026, 12, 1), _ms(2026, 12, 10))
    names = {r["consumer"] for r in out["rows"]}
    assert "now" in names and "jan" not in names


def test_bytes_summed():
    _write("requests.log", [
        _line(consumer="p", ingress=100, egress=900),
        _line(consumer="p", ingress=50, egress=50),
    ])
    out = report.aggregate(_ms(2026, 12, 1), _ms(2026, 12, 10))
    r = out["rows"][0]
    assert r["ingress"] == 150 and r["egress"] == 950


# ---- _parse_range ----

def test_parse_range_date_strings():
    f, t, err = report._parse_range("2026-11-01", "2026-11-30")
    assert err is None
    assert f == report._vn_midnight_ms("2026-11-01")
    # 'to' date is inclusive end-of-day
    assert t == report._vn_midnight_ms("2026-11-30") + report._DAY_MS


def test_parse_range_epoch_ms_passthrough():
    f, t, err = report._parse_range("1764700000000", "1764800000000")
    assert (f, t, err) == (1764700000000, 1764800000000, None)


def test_parse_range_defaults_last_30_days():
    f, t, err = report._parse_range(None, None)
    assert err is None
    assert 29 * report._DAY_MS <= (t - f) <= 31 * report._DAY_MS


def test_parse_range_rejects_inverted():
    _, _, err = report._parse_range("2026-12-10", "2026-12-01")
    assert err is not None


def test_parse_range_rejects_garbage():
    _, _, err = report._parse_range("not-a-date", None)
    assert err is not None


# ---- _collapse_day ----

def test_collapse_day_merges_same_dimension():
    agg = {
        ("p", "i", "m", "2026-12-01"): {"req": 1, "err": 0, "tt": 10, "tp": 6, "tc": 4, "ing": 1, "eg": 2},
        ("p", "i", "m", "2026-12-02"): {"req": 2, "err": 1, "tt": 20, "tp": 12, "tc": 8, "ing": 3, "eg": 4},
    }
    merged = report._collapse_day(agg)
    assert len(merged) == 1
    o = merged[("p", "i", "m", "")]
    assert o["req"] == 3 and o["tt"] == 30 and o["err"] == 1 and o["eg"] == 6


# ---- _parse_range hardening (review findings) ----

def test_parse_range_rejects_impossible_date():
    _, _, err = report._parse_range("2026-02-30", None)  # Feb 30 — passes regex, fails strptime
    assert err is not None


def test_parse_range_rejects_oversized_epoch():
    _, _, err = report._parse_range("99999999999999999999", None)
    assert err is not None


# ---- aggregate safety paths ----

def test_aggregate_collapses_day_past_row_cap(monkeypatch):
    monkeypatch.setattr(report, "_MAX_ROWS", 3)
    # 8 distinct (consumer,ip,model) combos on one day > cap -> day dimension collapses
    lines = [_line(consumer=f"p{i}", ip=f"10.0.0.{i}", model=f"svc-{i}") for i in range(8)]
    _write("requests.log", lines)
    out = report.aggregate(_ms(2026, 12, 1), _ms(2026, 12, 10))
    assert out["meta"]["daily_collapsed"] is True
    assert all(r["day"] == "" for r in out["rows"])


def test_aggregate_truncates_on_line_cap(monkeypatch):
    monkeypatch.setattr(report, "_MAX_SCAN_LINES", 5)
    _write("requests.log", [_line(consumer="p") for _ in range(20)])
    out = report.aggregate(_ms(2026, 12, 1), _ms(2026, 12, 10))
    assert out["meta"]["truncated"] is True
    assert out["meta"]["rows_scanned"] <= 6


def test_aggregate_skips_corrupt_and_garbage_lines():
    path = os.path.join(os.environ["REQLOG_DIR"], "requests.log")
    with open(path, "w", encoding="utf-8") as f:
        f.write(_line(consumer="ok") + "\n")
        f.write("not json at all\n")
        f.write('{"started_at": "bad", "client_ip": "x"}\n')  # non-numeric started_at
        f.write('{"broken json\n')
    out = report.aggregate(_ms(2026, 12, 1), _ms(2026, 12, 10))
    assert sum(r["req"] for r in out["rows"]) == 1
