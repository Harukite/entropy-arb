"""The statistics analyze.py and monitor.py must agree on.

Run:  python3 -m pytest tests/  (or  python3 tests/test_premium.py)
"""
import csv
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

from entropy_arb.premium import (  # noqa: E402
    Thresholds, firings, load_rows, measure_midline, rooms, suggest, summarize)
from entropy_arb.recorder import HEADER  # noqa: E402

T0 = 1_700_000_000 // 60
E_SPREAD, H_SPREAD = 3.0, 1.2


def write_csv(path, prems, samples=60, px=100.0):
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(HEADER)
        for i, prem in enumerate(prems):
            h_bid, h_ask = px * (1 - H_SPREAD / 2e4), px * (1 + H_SPREAD / 2e4)
            e_mid = px * (1 + prem / 1e4)
            e_bid = e_mid * (1 - E_SPREAD / 2e4)
            e_ask = e_mid * (1 + E_SPREAD / 2e4)
            w.writerow([(T0 + i) * 60, "x", f"{e_bid:.10g}", f"{e_ask:.10g}",
                        f"{h_bid:.10g}", f"{h_ask:.10g}",
                        prem, prem, prem, prem, prem, 0.0,
                        f"{(e_bid / h_ask - 1) * 1e4:.4f}",
                        f"{(e_bid / h_ask - 1) * 1e4:.4f}",
                        f"{(h_bid / e_ask - 1) * 1e4:.4f}",
                        f"{(h_bid / e_ask - 1) * 1e4:.4f}", samples])
    return path


def test_hurdles_match_the_engine_definition():
    """midline+upper and lower-midline, exactly as engine._eff_threshold."""
    t = Thresholds(midline_bps=5.0, upper_bps=4.0, lower_bps=4.0)
    assert t.sell_hurdle == 9.0
    assert t.buy_hurdle == -1.0          # negative is intentional, not a bug


def test_firings_add_fees_on_top_of_the_hurdle():
    from entropy_arb.premium import Stats
    st = Stats(n=3, sell_max=[5.0, 9.0, 12.0], buy_max=[0.0, 2.0, 4.0])
    thr = Thresholds(5.0, 4.0, 4.0)
    assert firings(st, thr, 0.0) == (2, 3)
    assert firings(st, thr, 1.0) == (1, 3)


def test_rooms_and_suggest_are_one_definition():
    """suggest() must be the p90 of exactly the rooms analyze.py tabulates —
    if these drift apart, the monitor contradicts the analysis it points at."""
    path = write_csv(os.path.join(tempfile.mkdtemp(), "m.csv"),
                     [5.0 + (i % 11) - 5 for i in range(110)])
    st = summarize(load_rows(path, 0, 10, now=(T0 + 200) * 60))
    mid = measure_midline(st)
    sell_room, buy_room = rooms(st, 0.0, mid)
    sug = suggest(st, 0.0, mid)
    # every minute at or above the suggested band is one the table would count
    assert sum(1 for x in sell_room if x >= sug.upper_bps) > 0
    assert sug.midline_bps == mid


def test_analyze_and_monitor_report_the_same_midline():
    """The whole point of the shared module: one number, two tools."""
    d = tempfile.mkdtemp()
    path = write_csv(os.path.join(d, "m.csv"),
                     [5.0 + (i % 9) - 4 for i in range(24 * 60)])
    cfg = os.path.join(d, "config.yaml")
    with open(cfg, "w") as fh:
        fh.write("thresholds:\n  midline_bps: 0.0\n  upper_bps: 4.0\n"
                 "  lower_bps: 4.0\n")
    out = subprocess.run(
        [sys.executable, os.path.join(REPO, "tools", "analyze.py"),
         "--csv", path, "--config", cfg],
        capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    st = summarize(load_rows(path, 0, 10, now=(T0 + 24 * 60 + 5) * 60))
    assert f"midline_bps: {measure_midline(st)}" in out.stdout


def test_analyze_reads_fees_from_the_config():
    """The old --fees-bps 0.0 default silently shifted every firing count."""
    d = tempfile.mkdtemp()
    path = write_csv(os.path.join(d, "m.csv"), [5.0] * 120)
    cfg = os.path.join(d, "config.yaml")
    with open(cfg, "w") as fh:
        fh.write("thresholds:\n  midline_bps: 0.0\n  upper_bps: 4.0\n"
                 "  lower_bps: 4.0\nentropy:\n  taker_fee_bps: 0.0\n"
                 "hedge:\n  taker_fee_bps: 1.0\n")
    out = subprocess.run(
        [sys.executable, os.path.join(REPO, "tools", "analyze.py"),
         "--csv", path, "--config", cfg],
        capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert "1.0 bps round-trip taker fees (from" in out.stdout


def test_analyze_warns_on_a_short_window():
    d = tempfile.mkdtemp()
    path = write_csv(os.path.join(d, "m.csv"), [5.0 + (i % 5) for i in range(90)])
    out = subprocess.run(
        [sys.executable, os.path.join(REPO, "tools", "analyze.py"),
         "--csv", path, "--config", os.path.join(d, "missing.yaml")],
        capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert "WARNING" in out.stdout and "intraday" in out.stdout


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"{name:50s} OK")
