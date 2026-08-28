"""Minute recorder: aggregation, rollover, CSV output.

Run:  python3 -m pytest tests/  (or  python3 tests/test_recorder.py)
"""
import csv
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from entropy_arb.book import OrderBook  # noqa: E402
from entropy_arb.recorder import HEADER, MinuteRecorder  # noqa: E402


def set_book(book, bid, ask):
    book.apply_hl([[{"px": str(bid), "sz": "10"}],
                   [{"px": str(ask), "sz": "10"}]])


def test_minute_aggregation_and_rollover():
    e_book, h_book = OrderBook(), OrderBook()
    path = os.path.join(tempfile.mkdtemp(), "minutes.csv")
    rec = MinuteRecorder(path, e_book, h_book, staleness_sec=1e9)

    t0 = 1_700_000_000.0            # 20s into a minute (boundary at ...020)
    # minute 1: entropy 10 bps rich, then 20 bps rich
    set_book(e_book, 100.09, 100.11)   # mid 100.10
    set_book(h_book, 99.99, 100.01)    # mid 100.00
    rec.sample(t0)
    set_book(e_book, 100.19, 100.21)   # mid 100.20
    rec.sample(t0 + 10)
    # next minute: back to 10 bps rich -> flushes minute 1
    set_book(e_book, 100.09, 100.11)
    rec.sample(t0 + 45)
    rec.close()                        # flushes the partial minute 2

    with open(path, newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert [*rows[0]] == HEADER
    assert len(rows) == 2
    m1, m2 = rows
    assert int(m1["samples"]) == 2 and int(m2["samples"]) == 1
    assert abs(float(m1["premium_open_bps"]) - 10.0) < 0.2
    assert abs(float(m1["premium_high_bps"]) - 20.0) < 0.2
    assert abs(float(m1["premium_close_bps"]) - 20.0) < 0.2
    assert abs(float(m1["premium_mean_bps"]) - 15.0) < 0.2
    # executable edges: sell = bid_e/ask_h - 1, buy = bid_h/ask_e - 1
    assert abs(float(m2["sell_edge_max_bps"])
               - ((100.09 / 100.01 - 1) * 1e4)) < 0.05
    assert abs(float(m2["buy_edge_max_bps"])
               - ((99.99 / 100.11 - 1) * 1e4)) < 0.05
    # closes carry the last books
    assert float(m2["entropy_bid"]) == 100.09
    assert float(m2["hedge_ask"]) == 100.01


def test_stale_books_are_skipped():
    e_book, h_book = OrderBook(), OrderBook()
    path = os.path.join(tempfile.mkdtemp(), "minutes.csv")
    rec = MinuteRecorder(path, e_book, h_book, staleness_sec=1e9)
    rec.sample(1_700_000_000.0)        # both books empty -> nothing recorded
    set_book(e_book, 100.0, 100.02)    # only one side fresh
    rec.sample(1_700_000_001.0)
    rec.close()
    assert rec.rows_written == 0
    assert not os.path.exists(path)    # no row, no file


def test_append_keeps_single_header():
    e_book, h_book = OrderBook(), OrderBook()
    path = os.path.join(tempfile.mkdtemp(), "minutes.csv")
    set_book(e_book, 100.0, 100.02)
    set_book(h_book, 100.0, 100.02)
    for start in (1_700_000_000.0, 1_700_000_060.0):
        rec = MinuteRecorder(path, e_book, h_book, staleness_sec=1e9)
        rec.sample(start)
        rec.close()
    with open(path) as fh:
        lines = fh.read().strip().splitlines()
    assert len(lines) == 3             # one header + two rows
    assert lines[0].startswith("minute_ts,")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"{name:40s} OK")


def test_prune_drops_only_rows_past_the_retention_window():
    e_book, h_book = OrderBook(), OrderBook()
    path = os.path.join(tempfile.mkdtemp(), "minutes.csv")
    set_book(e_book, 100.09, 100.11)
    set_book(h_book, 99.99, 100.01)
    now = 1_700_000_000.0
    rec = MinuteRecorder(path, e_book, h_book, staleness_sec=1e9,
                         retain_hours=48.0)
    # one row per minute across four days
    for m in range(0, 96 * 60, 30):
        rec.sample(now - (96 * 60 - m) * 60)
    rec.close()
    before = len(list(csv.DictReader(open(path))))

    rec = MinuteRecorder(path, e_book, h_book, staleness_sec=1e9,
                         retain_hours=48.0)
    dropped = rec.prune(now=now)
    rec.close()
    rows = list(csv.DictReader(open(path)))
    assert dropped > 0 and len(rows) == before - dropped
    cutoff = now - 48 * 3600
    assert all(float(r["minute_ts"]) >= cutoff for r in rows)
    assert [*rows[0]] == HEADER            # header survives the rewrite


def test_prune_keeps_writing_to_the_same_file_afterwards():
    """The recorder reopens its own handle: rows written after a prune must
    land in the file readers see, not in a replaced inode."""
    e_book, h_book = OrderBook(), OrderBook()
    path = os.path.join(tempfile.mkdtemp(), "minutes.csv")
    set_book(e_book, 100.09, 100.11)
    set_book(h_book, 99.99, 100.01)
    now = 1_700_000_000.0
    rec = MinuteRecorder(path, e_book, h_book, staleness_sec=1e9,
                         retain_hours=48.0)
    for m in range(0, 96 * 60, 30):
        rec.sample(now - (96 * 60 - m) * 60)
    rec._flush_agg()
    assert rec.prune(now=now) > 0
    rec.sample(now)                        # new minute after the rewrite
    rec.close()
    rows = list(csv.DictReader(open(path)))
    assert float(rows[-1]["minute_ts"]) == int(now // 60) * 60


def test_prune_is_disabled_by_zero_and_leaves_foreign_files_alone():
    e_book, h_book = OrderBook(), OrderBook()
    d = tempfile.mkdtemp()
    path = os.path.join(d, "minutes.csv")
    now = 1_700_000_000.0
    set_book(e_book, 100.09, 100.11)
    set_book(h_book, 99.99, 100.01)
    rec = MinuteRecorder(path, e_book, h_book, staleness_sec=1e9,
                         retain_hours=0.0)
    rec.sample(now - 999 * 3600)
    rec.close()
    rec = MinuteRecorder(path, e_book, h_book, staleness_sec=1e9,
                         retain_hours=0.0)
    assert rec.prune(now=now) == 0         # 0 = keep everything
    assert len(list(csv.DictReader(open(path)))) == 1

    other = os.path.join(d, "someone_elses.csv")
    with open(other, "w") as fh:
        fh.write("a,b\n1,2\n")
    rec = MinuteRecorder(other, e_book, h_book, staleness_sec=1e9,
                         retain_hours=1.0)
    assert rec.prune(now=now) == 0         # wrong header: not ours to rewrite
    rec.close()
    assert open(other).read() == "a,b\n1,2\n"


def test_prune_runs_automatically_and_bounds_the_file():
    import entropy_arb.recorder as R
    e_book, h_book = OrderBook(), OrderBook()
    path = os.path.join(tempfile.mkdtemp(), "minutes.csv")
    set_book(e_book, 100.09, 100.11)
    set_book(h_book, 99.99, 100.01)
    every = R.PRUNE_EVERY_ROWS
    R.PRUNE_EVERY_ROWS = 10
    try:
        # a fake clock walking forward one minute at a time for 8 hours,
        # retaining 2 -> the file must stop growing, not grow for 8h
        rec = MinuteRecorder(path, e_book, h_book, staleness_sec=1e9,
                             retain_hours=2.0)
        t = 1_700_000_000.0
        for m in range(8 * 60):
            rec.sample(t + m * 60)
        rec.close()
    finally:
        R.PRUNE_EVERY_ROWS = every
    rows = list(csv.DictReader(open(path)))
    assert rec.rows_pruned > 0
    assert len(rows) <= 2 * 60 + R.PRUNE_EVERY_ROWS, len(rows)
