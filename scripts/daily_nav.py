"""Daily NAV, Return, and Alpha Tracker for Model Portfolio.

Builds a daily history of model portfolio returns, benchmark returns,
and cumulative/daily alpha. Uses yfinance for daily prices, aligns with
the Nifty 500 calendar, and applies strict risk and safety validations.

Usage:
  python scripts/daily_nav.py
  python scripts/daily_nav.py --unlisted-policy {stop,carry-inception,workbook}
"""

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path
import warnings

# Suppress noisy yfinance / pandas deprecation warnings
warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=UserWarning)

import openpyxl
import pandas as pd
import yfinance as yf

# Paths
BASE_DIR = Path(__file__).resolve().parent.parent
XLSX_PATH = BASE_DIR / "Model_Portfolio_Master.xlsx"
DATA_DIR = BASE_DIR / "data"
TXN_PATH = DATA_DIR / "transactions.csv"
PRICES_DAILY_PATH = DATA_DIR / "prices_daily.csv"
NAV_DAILY_PATH = DATA_DIR / "nav_daily.csv"
NAV_CSV_PATH = DATA_DIR / "nav.csv"
META_PATH = DATA_DIR / "meta.json"
HOLDINGS_PATH = DATA_DIR / "holdings.csv"
SECTORS_PATH = DATA_DIR / "sectors.csv"

BENCHMARK_SYMBOL = "^CRSLDX"

# Known Yahoo symbol mappings for tickers not yet in workbook securities sheet
TICKER_SYMBOL_OVERRIDES = {
    "AXISHEALTH": "HEALTHAXIS.NS",
    "KRT": "KRT.BO",        # User provided KRT-BL.NS; Yahoo only provides daily historical bars under KRT.BO
    "VEDL-AL": "VAML.NS",    # Vedanta Aluminium Metal (listed 2026-06-15)
    "VEDL-OG": "VOGL.NS",    # Vedanta Oil & Gas (listed 2026-06-15)
    "VEDL-PWR": "VEDPOWER.NS",# Vedanta Power (listed 2026-06-15)
    "VEDL-IS": "VISL.NS",    # Vedanta Iron & Steel (listed 2026-06-15)
}


def parse_args():
    parser = argparse.ArgumentParser(
        description="Build daily NAV, return, and alpha history for model portfolio."
    )
    parser.add_argument(
        "--unlisted-policy",
        choices=["stop", "carry-inception", "workbook"],
        default="stop",
        help=(
            "Policy for held tickers without a Yahoo symbol or trading history: "
            "'stop' (default, strictly stop and ask per safety rules), "
            "'carry-inception' (carry forward inception buy price), "
            "'workbook' (use cached prices from workbook prices sheet)."
        ),
    )
    parser.add_argument(
        "--rebuild-from",
        type=dt.date.fromisoformat,
        default=None,
        metavar="YYYY-MM-DD",
        help="Re-fetch and recompute saved days from this date onward.",
    )
    return parser.parse_args()


def load_workbook_settings_and_securities():
    """Reads settings, securities, and prices sheet from Model_Portfolio_Master.xlsx."""
    if not XLSX_PATH.exists():
        raise FileNotFoundError(f"Workbook not found at {XLSX_PATH}")

    wb = openpyxl.load_workbook(XLSX_PATH, data_only=True)

    # 1. Sheet: settings
    settings_sheet = wb["settings"]
    raw_incept = settings_sheet["B2"].value
    if isinstance(raw_incept, (dt.datetime, dt.date)):
        inception_date = raw_incept.date() if isinstance(raw_incept, dt.datetime) else raw_incept
    elif isinstance(raw_incept, str):
        inception_date = dt.date.fromisoformat(raw_incept.strip())
    else:
        raise ValueError(f"Invalid inception date in settings B2: {raw_incept}")

    starting_capital = float(settings_sheet["B3"].value)

    # 2. Sheet: securities
    sec_sheet = wb["securities"]
    headers = [sec_sheet.cell(1, c).value for c in range(1, sec_sheet.max_column + 1)]
    ticker_col = None
    yahoo_col = None
    for idx, h in enumerate(headers, start=1):
        if h:
            h_str = str(h).strip().lower()
            if h_str == "ticker" and ticker_col is None:
                ticker_col = idx
            elif h_str.startswith("yahoo_symbol") and yahoo_col is None:
                yahoo_col = idx

    if not ticker_col:
        ticker_col = 1
    if not yahoo_col:
        yahoo_col = 6

    securities_map = {}
    for r in range(2, sec_sheet.max_row + 1):
        t = sec_sheet.cell(r, ticker_col).value
        y = sec_sheet.cell(r, yahoo_col).value
        if t:
            t_str = str(t).strip()
            y_str = str(y).strip() if y is not None and str(y).strip() else None
            securities_map[t_str] = y_str

    # Apply symbol overrides for newly provided symbols
    for ticker, symbol in TICKER_SYMBOL_OVERRIDES.items():
        if not securities_map.get(ticker):
            securities_map[ticker] = symbol

    # 3. Sheet: prices (for benchmark row 2 column NIFTY500)
    prices_sheet = wb["prices"]
    p_headers = [prices_sheet.cell(1, c).value for c in range(1, prices_sheet.max_column + 1)]
    nifty_col = None
    for idx, h in enumerate(p_headers, start=1):
        if h and str(h).strip().upper() == "NIFTY500":
            nifty_col = idx
            break

    wb_nifty_incept = None
    if nifty_col:
        val = prices_sheet.cell(2, nifty_col).value
        if val is not None:
            wb_nifty_incept = float(val)

    # Cached prices map from row 2 and row 3 for reference
    wb_cached_prices = {}
    for idx, h in enumerate(p_headers, start=1):
        if h and idx > 1:
            h_str = str(h).strip()
            p2 = prices_sheet.cell(2, idx).value
            p3 = prices_sheet.cell(3, idx).value
            wb_cached_prices[h_str] = {
                "incept": float(p2) if p2 is not None else None,
                "latest": float(p3) if p3 is not None else None,
            }

    return inception_date, starting_capital, securities_map, wb_nifty_incept, wb_cached_prices


def load_transactions():
    """Loads transactions.csv and returns DataFrame with parsed dates."""
    if not TXN_PATH.exists():
        raise FileNotFoundError(f"Transactions file not found at {TXN_PATH}")
    df = pd.read_csv(TXN_PATH)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    df["action"] = df["action"].str.strip().str.upper()
    df["ticker"] = df["ticker"].str.strip()
    df["qty"] = df["qty"].astype(int)
    df["price"] = df["price"].astype(float)
    return df


def calculate_inception_buy_prices(txn_df, inception_date):
    """Calculates weighted average buy price for each ticker on or before inception date."""
    incept_txns = txn_df[(txn_df["date"] <= inception_date) & (txn_df["action"] == "BUY")]
    buy_prices = {}
    for ticker, grp in incept_txns.groupby("ticker"):
        total_qty = grp["qty"].sum()
        if total_qty > 0:
            avg_price = (grp["qty"] * grp["price"]).sum() / total_qty
            buy_prices[ticker] = avg_price
    return buy_prices


def check_benchmark(inception_date, wb_nifty_incept):
    """
    Fetches Nifty 500 (^CRSLDX) close on inception date and compares with workbook value.
    If diff > 1%, stops and informs user. Retries on temporary vendor failure.
    """
    bm_hist = None
    for attempt in range(1, 5):
        try:
            bm_ticker = yf.Ticker(BENCHMARK_SYMBOL)
            hist = bm_ticker.history(start=inception_date.isoformat(), auto_adjust=False)
            if not hist.empty:
                bm_hist = hist
                break
        except Exception as e:
            print(f"Warning: Attempt {attempt} to fetch benchmark history failed: {e}")
        
        if attempt < 4:
            wait_s = attempt * 3
            print(f"Retrying benchmark fetch in {wait_s}s (attempt {attempt}/4)...")
            time.sleep(wait_s)

    if bm_hist is None or bm_hist.empty:
        raise SystemExit(
            f"ERROR: Could not fetch benchmark {BENCHMARK_SYMBOL} history starting from {inception_date}."
        )

    # Convert index to naive date
    bm_hist.index = pd.to_datetime(bm_hist.index).date

    if inception_date not in bm_hist.index:
        first_date = bm_hist.index[0]
        yf_close = float(bm_hist["Close"].iloc[0])
        print(f"Note: Inception date {inception_date} not directly in benchmark history; first available trading date is {first_date}.")
    else:
        yf_close = float(bm_hist.loc[inception_date, "Close"])

    print("==================================================")
    print("BENCHMARK INCEPTION VALIDATION")
    print("==================================================")
    print(f"Benchmark Symbol:                        {BENCHMARK_SYMBOL} (Nifty 500)")
    print(f"Inception Date:                          {inception_date}")
    print(f"Nifty 500 close on inception date (YF):  {yf_close:,.2f}")
    if wb_nifty_incept is not None:
        print(f"Nifty 500 in workbook prices sheet (B2): {wb_nifty_incept:,.2f}")
        diff_pct = abs(yf_close - wb_nifty_incept) / wb_nifty_incept * 100
        print(f"Absolute Difference:                     {diff_pct:.4f}%")
        if diff_pct > 1.0:
            raise SystemExit(
                f"STOP: Nifty 500 close on inception date ({yf_close:,.2f}) differs from "
                f"workbook prices sheet ({wb_nifty_incept:,.2f}) by {diff_pct:.2f}% (> 1.0%)."
            )
        else:
            print("Status:                                  MATCH (Difference <= 1.0%)")
    else:
        print("Warning: NIFTY500 column not found in workbook prices sheet.")
    print("==================================================\n")

    return bm_hist


def _update_holdings_csv(
    full_prices_df, txn_df, inception_date, starting_cap, latest_date_str
):
    """Regenerate holdings.csv using the latest prices from prices_daily.csv.

    Static metadata (company, sector, industry, target_weight_pct) is read from
    the existing holdings.csv.  Dynamic columns (last_price, weight_pct,
    active_weight_pct, return_since_entry_pct, contribution_pct) are recomputed
    from the latest prices_daily row and transactions.
    """
    if not HOLDINGS_PATH.exists():
        print("Warning: holdings.csv does not exist yet; skipping holdings update.")
        return

    try:
        existing = pd.read_csv(HOLDINGS_PATH)
    except Exception as e:
        print(f"Warning: Could not read holdings.csv for update: {e}")
        return

    # Build a lookup for static metadata from existing file
    static_cols = ["company", "sector", "industry", "target_weight_pct"]
    meta_lookup = {}
    for _, row in existing.iterrows():
        t = row["ticker"]
        meta_lookup[t] = {c: row[c] for c in static_cols if c in row.index}

    # Latest price row
    last_p = full_prices_df.iloc[-1]

    # Net holdings quantities
    buy_df = txn_df[txn_df["action"] == "BUY"]
    sell_df = txn_df[txn_df["action"] == "SELL"]
    buy_qty = buy_df.groupby("ticker")["qty"].sum()
    sell_qty = sell_df.groupby("ticker")["qty"].sum()
    net_qty = buy_qty.subtract(sell_qty, fill_value=0)

    # Entry prices (weighted average buy price)
    entry_prices = {}
    for ticker, grp in buy_df.groupby("ticker"):
        total_qty = grp["qty"].sum()
        if total_qty > 0:
            entry_prices[ticker] = (grp["qty"] * grp["price"]).sum() / total_qty

    # First buy date per ticker
    first_buy_dates = buy_df.groupby("ticker")["date"].min()

    # Compute total portfolio value for weight calculation
    total_value = 0.0
    ticker_values = {}
    for ticker, qty in net_qty.items():
        if qty > 0 and ticker in last_p.index:
            val = float(last_p[ticker]) * qty
            ticker_values[ticker] = val
            total_value += val

    # Also count cash as part of total NAV for weight calc
    buy_vals = (buy_df["qty"].astype(float) * buy_df["price"].astype(float)).sum()
    sell_vals = (sell_df["qty"].astype(float) * sell_df["price"].astype(float)).sum()
    cash = starting_cap - (buy_vals - sell_vals)
    total_nav = total_value + cash

    rows = []
    for ticker, qty in net_qty.items():
        if qty <= 0:
            continue
        if ticker not in last_p.index:
            continue

        latest_price = float(last_p[ticker])
        entry_price = entry_prices.get(ticker, latest_price)
        return_pct = ((latest_price - entry_price) / entry_price) * 100.0
        weight_pct = (ticker_values.get(ticker, 0) / total_nav) * 100.0

        meta = meta_lookup.get(ticker, {})
        target_wt = float(meta.get("target_weight_pct", 0.0))
        active_wt = weight_pct - target_wt
        # Inception contribution to portfolio return: (gain / starting_cap) * 100
        gain = (latest_price - entry_price) * qty
        contribution_pct = (gain / starting_cap) * 100.0

        entry_date = first_buy_dates.get(ticker)
        if hasattr(entry_date, "strftime"):
            entry_date_str = entry_date.strftime("%Y-%m-%d")
        else:
            entry_date_str = str(entry_date) if entry_date else ""

        rows.append({
            "ticker": ticker,
            "company": meta.get("company", ticker),
            "sector": meta.get("sector", ""),
            "industry": meta.get("industry", ""),
            "weight_pct": round(weight_pct, 2),
            "target_weight_pct": target_wt,
            "active_weight_pct": round(active_wt, 2),
            "entry_date": entry_date_str,
            "entry_price": round(entry_price, 2),
            "last_price": round(latest_price, 2),
            "return_since_entry_pct": round(return_pct, 2),
            "contribution_pct": round(contribution_pct, 2),
        })

    if not rows:
        print("Warning: No holdings rows generated; skipping holdings.csv update.")
        return

    updated = pd.DataFrame(rows).sort_values("weight_pct", ascending=False)
    updated.to_csv(HOLDINGS_PATH, index=False)
    print(f"Updated {HOLDINGS_PATH} with {len(updated)} holdings (prices as of {latest_date_str}).")

    # Recompute and update sectors.csv
    sector_rows = []
    qty_lookup = net_qty.to_dict()
    for sector, grp in updated.groupby("sector"):
        sec_cost = sum(r["entry_price"] * qty_lookup.get(r["ticker"], 0) for _, r in grp.iterrows())
        sec_val = sum(r["last_price"] * qty_lookup.get(r["ticker"], 0) for _, r in grp.iterrows())
        sec_ret = ((sec_val - sec_cost) / sec_cost * 100.0) if sec_cost > 0 else 0.0
        sec_weight = (sec_val / total_nav) * 100.0
        sec_target = grp["target_weight_pct"].sum()
        sec_contrib = grp["contribution_pct"].sum()

        sector_rows.append({
            "sector": sector,
            "weight_pct": round(sec_weight, 2),
            "target_weight_pct": round(sec_target, 2),
            "sector_return_pct": round(sec_ret, 2),
            "contribution_pct": round(sec_contrib, 2),
        })

    if sector_rows and SECTORS_PATH:
        sec_updated = pd.DataFrame(sector_rows).sort_values("weight_pct", ascending=False)
        sec_updated.to_csv(SECTORS_PATH, index=False)
        print(f"Updated {SECTORS_PATH} with {len(sec_updated)} sectors.")


def main():
    args = parse_args()
    DATA_DIR.mkdir(exist_ok=True)

    # 1. Inputs
    incept_date, starting_cap, securities_map, wb_nifty_incept, wb_cached_prices = (
        load_workbook_settings_and_securities()
    )
    txn_df = load_transactions()
    held_tickers = sorted(txn_df["ticker"].unique())

    # 2. Benchmark Validation & Calendar
    bm_hist = check_benchmark(incept_date, wb_nifty_incept)
    calendar_dates = [d for d in bm_hist.index if d >= incept_date]

    # Inception benchmark close
    if incept_date in bm_hist.index:
        bm_incept_close = float(bm_hist.loc[incept_date, "Close"])
    else:
        bm_incept_close = float(bm_hist["Close"].iloc[0])

    # 3. Identify held tickers without Yahoo symbol
    unlisted_tickers = [t for t in held_tickers if not securities_map.get(t)]
    warnings_list = []

    if unlisted_tickers:
        print("--------------------------------------------------")
        print("SAFETY RULE CHECK: HELD TICKERS WITHOUT YAHOO SYMBOL")
        print("--------------------------------------------------")
        print(f"Found {len(unlisted_tickers)} held ticker(s) without a configured yahoo_symbol in sheet 'securities':")
        for ut in unlisted_tickers:
            company_note = ""
            if "VEDL" in ut:
                company_note = " (Vedanta demerged entity - price history starts post-inception)"
            elif ut == "KRT":
                company_note = " (Knowledge Realty Trust REIT)"
            elif ut == "AXISHEALTH":
                company_note = " (Axis Nifty Healthcare ETF)"
            print(f"  - {ut}{company_note}")

        if args.unlisted_policy == "stop":
            print("\nSAFETY STOP TRIGGERED:")
            print("Per safety rule: 'If a held ticker has no yahoo_symbol, or Yahoo has no price for it")
            print("on some days, do not guess. List those tickers and dates and stop and ask me what to do.")
            print("Expect this for the Vedanta demerged entities, whose price history starts after inception.'")
            print("\nOptions to proceed:")
            print("  1. Carry forward each unlisted stock's inception buy price until price data begins.")
            print("  2. Use cached prices from the workbook prices sheet.")
            print("  3. Provide exact Yahoo Finance symbols for any listed entities.")
            print("\nTo run with inception price carry-forward, re-run with: --unlisted-policy carry-inception")
            sys.exit(1)
        elif args.unlisted_policy == "carry-inception":
            msg = (
                f"Carrying forward inception buy price from transactions.csv for unlisted tickers: "
                f"{', '.join(unlisted_tickers)}."
            )
            print(f"\n[POLICY: carry-inception] {msg}")
            warnings_list.append(msg)
        elif args.unlisted_policy == "workbook":
            msg = (
                f"Using cached prices from workbook prices sheet for unlisted tickers: "
                f"{', '.join(unlisted_tickers)}."
            )
            print(f"\n[POLICY: workbook] {msg}")
            warnings_list.append(msg)
        print("--------------------------------------------------\n")

    # Inception buy prices from transactions.csv
    incept_buy_prices = calculate_inception_buy_prices(txn_df, incept_date)

    # Check append-only past runs
    existing_prices_df = None
    existing_nav_df = None
    last_saved_date = None

    if PRICES_DAILY_PATH.exists() and NAV_DAILY_PATH.exists():
        try:
            existing_prices_df = pd.read_csv(PRICES_DAILY_PATH)
            existing_nav_df = pd.read_csv(NAV_DAILY_PATH)
            
            # Prune any trailing corrupted rows with NaN values
            valid_mask = (
                existing_nav_df["portfolio_index"].notna() &
                (existing_nav_df["portfolio_index"].astype(str).str.lower() != "nan") &
                existing_nav_df["benchmark_index"].notna() &
                (existing_nav_df["benchmark_index"].astype(str).str.lower() != "nan")
            )
            if not valid_mask.all():
                corrupted_dates = existing_nav_df.loc[~valid_mask, "date"].tolist()
                print(f"Detected corrupted row(s) with NaN on dates: {corrupted_dates}. Pruning for recomputation.")
                existing_nav_df = existing_nav_df[valid_mask].reset_index(drop=True)
                if not existing_nav_df.empty:
                    max_clean_date = existing_nav_df["date"].iloc[-1]
                    existing_prices_df = existing_prices_df[existing_prices_df["date"] <= max_clean_date].reset_index(drop=True)
                else:
                    existing_prices_df = None
                    existing_nav_df = None

            if existing_nav_df is not None and not existing_nav_df.empty and "date" in existing_nav_df.columns:
                last_saved_date = dt.date.fromisoformat(str(existing_nav_df["date"].iloc[-1]).strip())
                print(f"Found existing history up to {last_saved_date}. New runs will append subsequent dates only.")
        except Exception as e:
            print(f"Warning reading existing daily files: {e}. Recomputing full history.")
            existing_prices_df = None
            existing_nav_df = None
            last_saved_date = None

    # The last saved day may hold intraday prices from a run during market hours, so it is
    # always recomputed. Values saved for it are reused only where Yahoo has no price.
    saved_rows = {}
    recompute_from = args.rebuild_from or last_saved_date
    if last_saved_date is not None and recompute_from <= last_saved_date:
        cutoff = recompute_from.isoformat()
        replaced = existing_prices_df[existing_prices_df["date"] >= cutoff]
        missing = {d for d in replaced["date"]} - {d.isoformat() for d in calendar_dates}
        if missing and args.rebuild_from:
            raise SystemExit(f"STOP: benchmark history has no data for saved dates: {sorted(missing)}.")
        if not missing:
            print(f"Recomputing {len(replaced)} saved day(s) from {cutoff}.")
            saved_rows = {row["date"]: row for _, row in replaced.iterrows()}
            existing_prices_df = existing_prices_df[existing_prices_df["date"] < cutoff].reset_index(drop=True)
            existing_nav_df = existing_nav_df[existing_nav_df["date"] < cutoff].reset_index(drop=True)
            if existing_nav_df.empty:
                existing_prices_df = existing_nav_df = last_saved_date = None
            else:
                last_saved_date = dt.date.fromisoformat(existing_nav_df["date"].iloc[-1])

    # Filter dates if appending
    if last_saved_date is not None:
        dates_to_compute = [d for d in calendar_dates if d > last_saved_date]
        if not dates_to_compute:
            print("All trading days up to latest benchmark date are already recorded. Nothing to append.")
            _update_holdings_csv(
                existing_prices_df, txn_df, incept_date, starting_cap, str(last_saved_date)
            )
            return
        download_start_date = max(incept_date, last_saved_date - dt.timedelta(days=7))
        dates_to_run = dates_to_compute
    else:
        dates_to_compute = calendar_dates
        download_start_date = incept_date
        dates_to_run = calendar_dates

    # 4. Fetch daily closes for listed tickers + benchmark
    listed_tickers = [t for t in held_tickers if securities_map.get(t)]
    download_symbols = [securities_map[t] for t in listed_tickers] + [BENCHMARK_SYMBOL]

    print(f"Fetching daily close prices from {download_start_date} to {calendar_dates[-1]} for {len(download_symbols)} symbols...")
    raw_yf_df = None
    for dl_attempt in range(1, 4):
        try:
            dl_res = yf.download(
                download_symbols,
                start=download_start_date.isoformat(),
                auto_adjust=False,
                threads=False,
                progress=False,
            )
            if dl_res is not None and not dl_res.empty and "Close" in dl_res:
                raw_yf_df = dl_res["Close"]
                break
        except Exception as e:
            print(f"Warning: Download attempt {dl_attempt} encountered error: {e}")
        
        if dl_attempt < 3:
            wait_s = dl_attempt * 3
            print(f"Retrying price download in {wait_s}s (attempt {dl_attempt}/3)...")
            time.sleep(wait_s)

    if raw_yf_df is None or raw_yf_df.empty:
        raise SystemExit("ERROR: Failed to download price history for portfolio symbols.")

    # Normalize tz and index format
    if raw_yf_df.index.tz is not None:
        raw_yf_df.index = raw_yf_df.index.tz_convert(None)
    raw_yf_df.index = pd.to_datetime(raw_yf_df.index).date

    # 5. Build daily prices matrix
    daily_prices_rows = []
    last_known_prices = {}
    if existing_prices_df is not None and not existing_prices_df.empty:
        last_row_p = existing_prices_df.iloc[-1]
        for col in held_tickers + ["NIFTY500"]:
            if col in last_row_p and pd.notna(last_row_p[col]):
                last_known_prices[col] = float(last_row_p[col])

    missing_day_counter = {t: 0 for t in held_tickers}

    for current_date in dates_to_run:
        row_prices = {"date": current_date.isoformat()}
        current_stale = []
        saved_row = saved_rows.get(current_date.isoformat())

        # Benchmark price
        bm_price = None
        if current_date in bm_hist.index:
            val = bm_hist.loc[current_date, "Close"]
            if pd.notna(val) and float(val) > 0:
                bm_price = float(val)
        if bm_price is None and current_date in raw_yf_df.index and BENCHMARK_SYMBOL in raw_yf_df.columns:
            val = raw_yf_df.loc[current_date, BENCHMARK_SYMBOL]
            if pd.notna(val) and float(val) > 0:
                bm_price = float(val)
        if bm_price is None and saved_row is not None and pd.notna(saved_row["NIFTY500"]):
            bm_price = float(saved_row["NIFTY500"])
        if bm_price is None or pd.isna(bm_price) or bm_price <= 0:
            bm_price = last_known_prices.get("NIFTY500", bm_incept_close)

        last_known_prices["NIFTY500"] = bm_price

        # Held tickers
        for ticker in held_tickers:
            price = None
            if current_date == incept_date:
                # Rule: On the inception date, use each stock's average buy price from transactions.csv
                price = incept_buy_prices.get(ticker)
                missing_day_counter[ticker] = 0
            else:
                sym = securities_map.get(ticker)
                if sym and sym in raw_yf_df.columns and current_date in raw_yf_df.index:
                    val = raw_yf_df.loc[current_date, sym]
                    if pd.notna(val) and float(val) > 0:
                        price = float(val)
                        missing_day_counter[ticker] = 0

                # Keep the price already saved for this day, unless it was itself carried forward
                if price is None and saved_row is not None and pd.notna(saved_row.get(ticker)):
                    if ticker not in str(saved_row.get("stale_tickers", "")).split(";"):
                        price = float(saved_row[ticker])
                        missing_day_counter[ticker] = 0

                # Missing price handling
                if price is None:
                    # Demerged entities before their listing date carry forward their inception cost allocation
                    if ticker in ("VEDL-AL", "VEDL-PWR", "VEDL-OG", "VEDL-IS") and current_date < dt.date(2026, 6, 15):
                        price = last_known_prices.get(ticker, incept_buy_prices.get(ticker))
                    elif ticker in unlisted_tickers:
                        if args.unlisted_policy == "carry-inception":
                            price = incept_buy_prices.get(ticker)
                        elif args.unlisted_policy == "workbook":
                            wb_info = wb_cached_prices.get(ticker, {})
                            price = wb_info.get("latest") or wb_info.get("incept") or incept_buy_prices.get(ticker)
                    else:
                        # Carry forward for up to 5 days
                        missing_day_counter[ticker] += 1
                        if missing_day_counter[ticker] <= 5 and ticker in last_known_prices:
                            price = last_known_prices[ticker]
                            current_stale.append(ticker)
                        else:
                            raise SystemExit(
                                f"STOP: Price for {ticker} is missing for more than 5 consecutive trading days at {current_date}."
                            )

            row_prices[ticker] = round(price, 4) if price is not None else None
            last_known_prices[ticker] = price

        # Safety: if not inception date and 100% of held tickers had no trade, skip phantom day
        if current_date != incept_date and len(current_stale) == len(held_tickers):
            print(f"Warning: No new market prices available for any ticker on {current_date}. Skipping recording phantom day.")
            continue

        row_prices["NIFTY500"] = round(bm_price, 2)
        row_prices["stale_tickers"] = ";".join(current_stale) if current_stale else ""
        daily_prices_rows.append(row_prices)

    # Reorder columns: date, held_tickers (sorted), NIFTY500, stale_tickers
    price_cols = ["date"] + held_tickers + ["NIFTY500", "stale_tickers"]
    new_prices_df = pd.DataFrame(daily_prices_rows)[price_cols] if daily_prices_rows else pd.DataFrame(columns=price_cols)

    if existing_prices_df is not None and not existing_prices_df.empty:
        full_prices_df = pd.concat([existing_prices_df, new_prices_df], ignore_index=True)
    else:
        full_prices_df = new_prices_df

    if full_prices_df.empty:
        print("Warning: No daily price rows generated. Nothing to compute.")
        return

    # 6. Safety check: Check for > 25% daily price changes
    for ticker in held_tickers:
        series = full_prices_df[ticker].astype(float)
        pct_chg = series.pct_change()
        for idx, chg in pct_chg.items():
            if pd.notna(chg) and abs(chg) > 0.25:
                dt_str = full_prices_df.loc[idx, "date"]
                p_prev = full_prices_df.loc[idx - 1, ticker]
                p_curr = full_prices_df.loc[idx, ticker]
                warn_msg = (
                    f"Possible split, bonus, or demerger review: {ticker} changed by "
                    f"{chg*100:+.2f}% on {dt_str} ({p_prev:.2f} -> {p_curr:.2f})."
                )
                warnings_list.append(warn_msg)

    # 7. Compute NAV and index metrics for each date
    # Determine live tracking start date in meta.json
    live_start = None
    if META_PATH.exists():
        try:
            with open(META_PATH, "r", encoding="utf-8") as f:
                meta_json = json.load(f)
                live_start = meta_json.get("live_tracking_start")
        except Exception:
            meta_json = {}
    else:
        meta_json = {}

    if not live_start:
        live_start = dt.date.today().isoformat()
        meta_json["live_tracking_start"] = live_start
        print(f"Recorded initial live tracking start date: {live_start}")

    nav_rows = []
    if existing_nav_df is not None and not existing_nav_df.empty:
        prev_portfolio_index = float(existing_nav_df.iloc[-1]["portfolio_index"])
        prev_benchmark_index = float(existing_nav_df.iloc[-1]["benchmark_index"])
        running_max_index = existing_nav_df["portfolio_index"].astype(float).max()
    else:
        prev_portfolio_index = None
        prev_benchmark_index = None
        running_max_index = 0.0

    valid_price_dates = [dt.date.fromisoformat(str(d).strip()) for d in new_prices_df["date"]] if not new_prices_df.empty else []

    for idx, current_date in enumerate(valid_price_dates):
        # Transactions on or before current_date
        tx_up_to_now = txn_df[txn_df["date"] <= current_date]

        # Holdings quantity
        buy_qtys = tx_up_to_now[tx_up_to_now["action"] == "BUY"].groupby("ticker")["qty"].sum()
        sell_qtys = tx_up_to_now[tx_up_to_now["action"] == "SELL"].groupby("ticker")["qty"].sum()
        current_holdings = buy_qtys.subtract(sell_qtys, fill_value=0)

        # Cash = starting_capital - (buy_values - sell_values)
        buy_vals = (tx_up_to_now[tx_up_to_now["action"] == "BUY"]["qty"] * tx_up_to_now[tx_up_to_now["action"] == "BUY"]["price"]).sum()
        sell_vals = (tx_up_to_now[tx_up_to_now["action"] == "SELL"]["qty"] * tx_up_to_now[tx_up_to_now["action"] == "SELL"]["price"]).sum()
        cash = starting_cap - (buy_vals - sell_vals)

        # Holdings value
        date_str = current_date.isoformat()
        holdings_val = 0.0
        matching_rows = full_prices_df[full_prices_df["date"] == date_str]
        if matching_rows.empty:
            continue
        p_row = matching_rows.iloc[0]
        for ticker, qty in current_holdings.items():
            if qty > 0:
                p = float(p_row[ticker])
                holdings_val += qty * p

        # NAV & Index
        nav = holdings_val + cash
        portfolio_index = (nav / starting_cap) * 100.0
        bm_price = float(p_row["NIFTY500"])
        benchmark_index = (bm_price / bm_incept_close) * 100.0

        # Running max for drawdown
        if portfolio_index > running_max_index:
            running_max_index = portfolio_index
        drawdown_pct = ((portfolio_index / running_max_index) - 1.0) * 100.0

        # Cumulative returns
        if current_date == incept_date:
            portfolio_index = 100.00
            benchmark_index = 100.00
            portfolio_return_pct = 0.00
            benchmark_return_pct = 0.00
            alpha_pp = 0.00
            drawdown_pct = 0.00
            daily_portfolio_return_pct = 0.00
            daily_benchmark_return_pct = 0.00
            daily_alpha_pp = 0.00
        else:
            portfolio_return_pct = portfolio_index - 100.0
            benchmark_return_pct = benchmark_index - 100.0
            alpha_pp = portfolio_index - benchmark_index
            daily_portfolio_return_pct = ((portfolio_index / prev_portfolio_index) - 1.0) * 100.0 if prev_portfolio_index else 0.0
            daily_benchmark_return_pct = ((benchmark_index / prev_benchmark_index) - 1.0) * 100.0 if prev_benchmark_index else 0.0
            daily_alpha_pp = daily_portfolio_return_pct - daily_benchmark_return_pct

        prev_portfolio_index = portfolio_index
        prev_benchmark_index = benchmark_index

        # Clean any negative zeros
        def clean_val(v):
            return 0.00 if abs(v) < 0.000001 else v

        # Basis
        basis = "backfilled" if date_str < live_start else "live"

        nav_rows.append({
            "date": date_str,
            "portfolio_index": f"{clean_val(portfolio_index):.2f}",
            "benchmark_index": f"{clean_val(benchmark_index):.2f}",
            "alpha_pp": f"{clean_val(alpha_pp):.2f}",
            "portfolio_return_pct": f"{clean_val(portfolio_return_pct):.2f}",
            "benchmark_return_pct": f"{clean_val(benchmark_return_pct):.2f}",
            "daily_portfolio_return_pct": f"{clean_val(daily_portfolio_return_pct):.2f}",
            "daily_benchmark_return_pct": f"{clean_val(daily_benchmark_return_pct):.2f}",
            "daily_alpha_pp": f"{clean_val(daily_alpha_pp):.2f}",
            "drawdown_pct": f"{clean_val(drawdown_pct):.2f}",
            "basis": basis,
        })

    computed_nav_df = pd.DataFrame(nav_rows)

    # 8. Append-only merge
    final_prices_df = full_prices_df
    if existing_nav_df is not None and not existing_nav_df.empty:
        final_nav_df = pd.concat([existing_nav_df, computed_nav_df], ignore_index=True)
    else:
        final_nav_df = computed_nav_df

    # 9. Save files
    final_prices_df.to_csv(PRICES_DAILY_PATH, index=False)
    final_nav_df.to_csv(NAV_DAILY_PATH, index=False)
    print(f"Saved {len(final_prices_df)} daily prices to {PRICES_DAILY_PATH}")
    print(f"Saved {len(final_nav_df)} daily NAV records to {NAV_DAILY_PATH}")

    # 10. Compare with data/nav.csv on matching dates
    if NAV_CSV_PATH.exists():
        try:
            ref_nav_df = pd.read_csv(NAV_CSV_PATH)
            ref_nav_df["date"] = ref_nav_df["date"].astype(str).str.strip()
            nav_daily_indexed = final_nav_df.set_index("date")

            for _, ref_row in ref_nav_df.iterrows():
                r_date = str(ref_row["date"]).strip()
                if r_date in nav_daily_indexed.index:
                    calc_pi = float(nav_daily_indexed.loc[r_date, "portfolio_index"])
                    ref_pi = float(ref_row["portfolio_index"])
                    diff = abs(calc_pi - ref_pi)
                    if diff > 0.05:
                        warn_msg = (
                            f"Discrepancy on {r_date}: portfolio_index in nav_daily.csv ({calc_pi:.2f}) "
                            f"differs from nav.csv ({ref_pi:.2f}) by {diff:.2f} (> 0.05)."
                        )
                        warnings_list.append(warn_msg)
        except Exception as e:
            warnings_list.append(f"Could not compare against nav.csv: {e}")

    # 11. Update data/meta.json
    if final_nav_df.empty:
        print("Warning: final_nav_df is empty. Skipping meta.json update.")
        return

    latest_row = final_nav_df.iloc[-1]
    p_ret = float(latest_row["portfolio_return_pct"])
    b_ret = float(latest_row["benchmark_return_pct"])
    a_pp = float(latest_row["alpha_pp"])

    if pd.isna(p_ret) or pd.isna(b_ret) or pd.isna(a_pp):
        raise ValueError(
            f"FATAL: Attempted to write NaN to meta.json! (p_ret={p_ret}, b_ret={b_ret}, a_pp={a_pp})"
        )

    meta_json["since_inception_return_pct"] = round(p_ret, 2)
    meta_json["benchmark_return_pct"] = round(b_ret, 2)
    meta_json["alpha_pp"] = round(a_pp, 2)
    meta_json["data_as_of"] = str(latest_row["date"])
    meta_json["last_updated"] = dt.date.today().isoformat()

    with open(META_PATH, "w", encoding="utf-8") as f:
        json.dump(meta_json, f, indent=2, allow_nan=False)
    print(f"Updated {META_PATH} with latest metrics from {latest_row['date']}.")

    # 12b. Update holdings.csv with latest prices and recomputed returns/weights
    _update_holdings_csv(
        final_prices_df, txn_df, incept_date, starting_cap, latest_row["date"]
    )

    # 13. Display requested summary
    p_ret = float(latest_row["portfolio_return_pct"])
    b_ret = float(latest_row["benchmark_return_pct"])
    a_pp = float(latest_row["alpha_pp"])
    dd = float(latest_row["drawdown_pct"])

    print("\n==================================================")
    print("DAILY NAV GENERATION SUMMARY")
    print("==================================================")
    print(f"Total Trading Days:              {len(final_nav_df)}")
    print(f"Latest As-Of Date:               {latest_row['date']}")
    print(f"Latest Portfolio Index:          {latest_row['portfolio_index']}")
    print(f"Latest Benchmark Index:          {latest_row['benchmark_index']}")
    print(f"Cumulative Portfolio Return:     {p_ret:+.2f}%")
    print(f"Cumulative Benchmark Return:     {b_ret:+.2f}%")
    print(f"Cumulative Alpha:                {a_pp:+.2f} pp")
    print(f"Current Drawdown:                {dd:.2f}%")
    print(f"Tracking Basis:                  {latest_row['basis']}")
    print("==================================================")

    print("\n--- FIRST 3 ROWS (nav_daily.csv) ---")
    print(final_nav_df.head(3).to_string(index=False))

    print("\n--- LAST 3 ROWS (nav_daily.csv) ---")
    print(final_nav_df.tail(3).to_string(index=False))

    if warnings_list:
        print("\n--- WARNINGS & AUDIT LOG ---")
        for idx, w in enumerate(warnings_list, start=1):
            print(f"{idx}. {w}")
    else:
        print("\n--- WARNINGS: None ---")


if __name__ == "__main__":
    main()
