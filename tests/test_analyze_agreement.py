"""monitor.py and tools/analyze.py must not disagree.

They hold separate implementations of the same statistics on purpose:
analyze.py is the project's existing one-shot tool and is left alone, monitor
adapts to it. That is only safe while the two agree, so these tests run
analyze.py as a black box and pin its output to monitor's numbers. If either
side's definition drifts, this fails rather than the monitor quietly
contradicting the analysis its own remedy tells you to run.

Run:  python3 -m pytest tests/  (or  python3 tests/test_analyze_agreement.py)
"""
import csv
import os
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ANALYZE = os.path.join(REPO, "tools", "analyze.py")

from tools.monitor import (  # noqa: E402
    firings, load_rows, measure_midline, suggest, summarize)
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
            sell, buy = (e_bid / h_ask - 1) * 1e4, (h_bid / e_ask - 1) * 1e4
            w.writerow([(T0 + i) * 60, "x", f"{e_bid:.10g}", f"{e_ask:.10g}",
                        f"{h_bid:.10g}", f"{h_ask:.10g}",
                        prem, prem, prem, prem, prem, 0.0,
                        f"{sell:.4f}", f"{sell:.4f}",
                        f"{buy:.4f}", f"{buy:.4f}", samples])
    return path


def run_analyze(path, *args):
    out = subprocess.run([sys.executable, ANALYZE, "--csv", path, *args],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return out.stdout


def parsed(stdout):
    got = {}
    for key in ("midline_bps", "upper_bps", "lower_bps"):
        m = re.search(rf"^\s+{key}:\s*(-?[\d.]+)\s*$", stdout, re.M)
        assert m, f"{key} missing from analyze.py output"
        got[key] = float(m.group(1))
    return got


PREMS = [5.0 + (i % 13) - 6 for i in range(600)]


def test_suggested_thresholds_match_monitor():
    path = write_csv(os.path.join(tempfile.mkdtemp(), "m.csv"), PREMS)
    st = summarize(load_rows(path, 0, 10, now=(T0 + 700) * 60))
    mine = suggest(st, 0.0)
    theirs = parsed(run_analyze(path))
    assert theirs["midline_bps"] == mine.midline_bps
    assert theirs["upper_bps"] == mine.upper_bps
    assert theirs["lower_bps"] == mine.lower_bps


def test_agreement_holds_with_fees():
    """analyze.py takes fees on the command line and monitor reads them from
    the config — the arithmetic underneath must still be identical, which is
    what lets monitor print a correct --fees-bps for the user."""
    path = write_csv(os.path.join(tempfile.mkdtemp(), "m.csv"), PREMS)
    st = summarize(load_rows(path, 0, 10, now=(T0 + 700) * 60))
    mine = suggest(st, 1.0)
    theirs = parsed(run_analyze(path, "--fees-bps", "1.0"))
    assert theirs["upper_bps"] == mine.upper_bps
    assert theirs["lower_bps"] == mine.lower_bps


def test_firing_counts_match_the_analyzer_table():
    """monitor's firings() must count the same minutes the table's rows do."""
    path = write_csv(os.path.join(tempfile.mkdtemp(), "m.csv"), PREMS)
    st = summarize(load_rows(path, 0, 10, now=(T0 + 700) * 60))
    mid = measure_midline(st)
    stdout = run_analyze(path)
    rows = re.findall(r"^\s+([\d.]+) \|\s+(\d+)\s+[\d.]+ \|\s+(\d+)\s+[\d.]+$",
                      stdout, re.M)
    assert rows, "no table rows parsed from analyze.py"
    from tools.monitor import Thresholds
    for band, s_hits, b_hits in rows:
        band = float(band)
        # the table's band is measured from the midline, exactly as the
        # engine's hurdles are: midline+upper and lower-midline
        thr = Thresholds(mid, band, band)
        assert firings(st, thr, 0.0) == (int(s_hits), int(b_hits)), band


def test_monitor_hands_out_a_runnable_analyze_command():
    """The remedy must carry --fees-bps: analyze.py defaults it to 0, and a
    forgotten ~1 bp on a tradexyz hedge shifts every count in its table."""
    from tools.monitor import Windows, Params, Thresholds, build_parser, evaluate
    path = write_csv(os.path.join(tempfile.mkdtemp(), "m.csv"), [12.0] * 200)
    st = summarize(load_rows(path, 0, 10, now=(T0 + 200) * 60))
    o = build_parser().parse_args([])
    o.now, o.csv, o.hours, o.fees_bps = (T0 + 200) * 60, path, 0.0, 1.0
    thr = Thresholds(0.0, 1.0, 1.0)
    band = [a for a in evaluate(Windows(st, st), thr, suggest(st, 1.0),
                                Params(), None, o)
            if "analyze.py" in a.action]
    assert band, "no remedy points at analyze.py"
    m = re.search(r"(python3 tools/analyze\.py .*?)(?: / |$)", band[0].action)
    assert m, band[0].action
    cmd = m.group(1).strip()
    assert "--fees-bps 1" in cmd, cmd
    out = subprocess.run([sys.executable] + cmd.split()[1:],
                         capture_output=True, text=True,
                         cwd=REPO, timeout=120,
                         env={**os.environ, "PYTHONPATH": REPO})
    assert out.returncode == 0, out.stderr


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"{name:50s} OK")
