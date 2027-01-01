"""Regression tests for data that was wrong, mis-dated or overwritten on the live site."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
for p in (BASE_DIR / "pipeline", BASE_DIR / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from compute import compute_metric_stats
import daily_nav
from fetchers import india_yields
from fetchers.investing import fetch_investing_macro_indicators
from fetchers.moneycontrol import fetch_moneycontrol_fii_dii
import run


def frame(rows):
    return pd.DataFrame(rows, columns=["date", "value"])


def response(text):
    cm = MagicMock()
    cm.__enter__.return_value.read.return_value = text.encode()
    return cm


class TestDates(unittest.TestCase):
    def test_december_date_read_in_january(self):
        with patch.object(india_yields, "datetime", wraps=datetime) as dt:
            dt.now.return_value = datetime(2027, 1, 1)
            self.assertEqual(india_yields._parse_te_date("Dec/31", 2027), "2026-12-31")
            self.assertEqual(india_yields._parse_te_date("Jan/01", 2027), "2027-01-01")


class TestHistory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        p = patch.object(run, "HISTORY_DIR", self.dir)
        p.start()
        self.addCleanup(p.stop)

    def test_future_rows_removed_on_save(self):
        future = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
        frame([("2026-01-02", 1.0), (future, 9.0)]).to_csv(self.dir / "m.csv", index=False)
        out = run.save_history("m", frame([("2026-01-03", 2.0), (future, 9.0)]))
        self.assertEqual(out["value"].tolist(), [1.0, 2.0])
        self.assertNotIn(future, (self.dir / "m.csv").read_text())

    def test_release_keeps_first_seen_date(self):
        frame([("2026-01-01", 5.0), ("2026-01-10", 6.0), ("2026-01-11", 6.0)]).to_csv(
            self.dir / "m.csv", index=False)
        out = run.save_release("m", "2026-01-12", 6.0)
        self.assertEqual(out["date"].tolist(), ["2026-01-01", "2026-01-10"])
        out = run.save_release("m", "2026-01-13", 7.0)
        self.assertEqual(out["date"].iloc[-1], "2026-01-13")

    def test_computed_inherits_staleness(self):
        cfg = [{"id": "a"}, {"id": "b", "compute_formula": "a - 1"},
               {"id": "c", "compute_formula": "2 * b"}, {"id": "d"}]
        stats = {k: {"stale": k == "a", "status": "stale" if k == "a" else "ok"} for k in "abcd"}
        run.mark_stale_computed(cfg, stats)
        self.assertEqual([stats[k]["status"] for k in "abcd"], ["stale", "stale", "stale", "ok"])


class TestFetchers(unittest.TestCase):
    @patch("fetchers.investing.urllib.request.urlopen")
    def test_missing_macro_figures_are_not_invented(self, urlopen):
        urlopen.return_value = response(
            "<tr><td>Inflation Rate</td><td>6.17</td></tr><tr><td>Services PMI</td><td>n/a</td></tr>")
        self.assertEqual(list(fetch_investing_macro_indicators()), ["in_macro_cpi"])

    @patch("fetchers.moneycontrol.urllib.request.urlopen")
    def test_cut_off_oldest_week_is_skipped(self, urlopen):
        days = ["2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24"]
        items = [{"date": d, "fiiNet": "1,000", "diiNet": "-5"} for d in days]
        payload = {"props": {"pageProps": {"FiiDiiData": {"fiiDiiData": items}}}}
        urlopen.return_value = response(
            f'<script id="__NEXT_DATA__" type="x">{json.dumps(payload)}</script>')
        out = fetch_moneycontrol_fii_dii()["in_fpi_equity"]
        self.assertEqual(out.values.tolist(), [["2026-11-24", 2000.0]])


class TestStats(unittest.TestCase):
    def test_weekly_running_totals_counted_once(self):
        df = frame([("2026-11-20", 100.0), ("2026-11-23", 10.0), ("2026-11-25", 30.0),
                    ("2026-11-30", 5.0), ("2026-12-02", 7.0)])
        s = compute_metric_stats({"id": "in_fpi_equity", "display_type": "flow"}, df, 2026)
        self.assertEqual((s["this_value"], s["last_value"], s["ytd"]), (7.0, 30.0, 137.0))

    def test_week_straddling_new_year(self):
        df = frame([("2026-12-31", 70.0), ("2027-01-01", 100.0), ("2027-01-08", 5.0)])
        s = compute_metric_stats({"id": "in_fpi_equity", "display_type": "flow"}, df, 2027)
        self.assertEqual(s["ytd"], 35.0)

    def test_price_ytd_uses_prior_year_close(self):
        df = frame([("2026-12-31", 100.0), ("2027-01-01", 110.0)])
        s = compute_metric_stats({"id": "x", "display_type": "price"}, df, 2027)
        self.assertEqual((s["base_date"], s["ytd"]), ("2026-12-31", 10.0))


class TestDailyNav(unittest.TestCase):
    """Runs the tracker against fake Yahoo closes: one stock, 10 shares, 1000 capital."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        (d / "transactions.csv").write_text("date,ticker,action,qty,price,change_id\n2026-03-20,AAA,BUY,10,100,I\n")
        names = {"TXN_PATH": "transactions.csv", "PRICES_DAILY_PATH": "p.csv", "NAV_DAILY_PATH": "n.csv",
                 "NAV_CSV_PATH": "nav.csv", "META_PATH": "meta.json", "HOLDINGS_PATH": "h.csv",
                 "SECTORS_PATH": "s.csv"}
        patches = [patch.object(daily_nav, k, d / v) for k, v in names.items()]
        patches += [patch.object(daily_nav, "DATA_DIR", d),
                    patch.object(daily_nav, "load_workbook_settings_and_securities", return_value=(
                        datetime(2026, 3, 20).date(), 1000.0, {"AAA": "AAA.NS"}, None, {}))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.dir = d

    def track(self, closes, *argv):
        idx = pd.to_datetime([c[0] for c in closes])
        bench = pd.DataFrame({"Close": [c[2] for c in closes]}, index=idx)
        prices = pd.concat({"Close": pd.DataFrame(
            {"AAA.NS": [c[1] for c in closes], "^CRSLDX": bench["Close"]}, index=idx)}, axis=1)
        yf = MagicMock()
        yf.Ticker.return_value.history.side_effect = lambda **k: bench.copy()
        yf.download.side_effect = lambda *a, **k: prices.copy()
        with patch.object(daily_nav, "yf", yf), patch.object(sys, "argv", ["daily_nav", *argv]):
            daily_nav.main()
        return pd.read_csv(self.dir / "n.csv").set_index("date")

    DAYS = [("2026-03-20", 100.0, 200.0), ("2026-03-23", 110.0, 210.0)]

    def test_close_replaces_intraday_price(self):
        self.track(self.DAYS + [("2026-03-24", 150.0, 260.0)])
        nav = self.track(self.DAYS + [("2026-03-24", 120.0, 220.0)])
        self.assertEqual(len(nav), 3)
        self.assertEqual(nav.loc["2026-03-24", ["portfolio_index", "benchmark_index"]].tolist(), [120.0, 110.0])
        self.assertEqual(nav.loc["2026-03-24", "drawdown_pct"], 0.0)

    def test_rebuild_repairs_older_days(self):
        days = self.DAYS + [("2026-03-24", 120.0, 220.0)]
        self.track([days[0], ("2026-03-23", 999.0, 210.0), days[2]])
        nav = self.track(days, "--rebuild-from", "2026-03-23")
        self.assertEqual(nav["portfolio_index"].tolist(), [100.0, 110.0, 120.0])

    def test_saved_price_kept_when_yahoo_has_none(self):
        self.track(self.DAYS)
        nav = self.track([self.DAYS[0], ("2026-03-23", float("nan"), 210.0)])
        self.assertEqual(nav.loc["2026-03-23", "portfolio_index"], 110.0)


if __name__ == "__main__":
    unittest.main()
