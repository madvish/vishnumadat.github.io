"""India G-Sec & T-Bill Yield Curve Scraper.

Fetches live daily Indian sovereign yields across T-Bills (91D, 182D, 364D) and
G-Sec benchmarks (1Y to 30Y) from CCIL (Clearing Corporation of India) and
TradingEconomics, with CCIL Nelson-Siegel-Svensson (NSS) curvature interpolation
for 20Y when not directly quoted.
"""

from datetime import datetime
import math
import re
from typing import Any, Dict, Optional, Tuple
import urllib.request
from bs4 import BeautifulSoup

CCIL_YIELDS_URL = "https://www.ccilindia.com/tenorwise-indicative-yields"
CCIL_ZCYC_URL = "https://www.ccilindia.com/zcyc-parameters"
TE_BONDS_URL = "https://tradingeconomics.com/india/government-bond-yield"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _fetch_html(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _nss_yield(
    maturity: float,
    b0: float,
    b1: float,
    b2: float,
    b3: float,
    tau1: float,
    tau2: float,
) -> float:
    """Compute Nelson-Siegel-Svensson zero-coupon yield at given maturity (years)."""
    x1 = maturity / tau1
    x2 = maturity / tau2
    f1 = (1.0 - math.exp(-x1)) / x1
    f2 = f1 - math.exp(-x1)
    f3 = ((1.0 - math.exp(-x2)) / x2) - math.exp(-x2)
    return b0 + b1 * f1 + b2 * f2 + b3 * f3


def parse_ccil_tenorwise_html(html: str) -> Dict[str, Dict[str, Any]]:
    """Parse CCIL Tenor-wise Indicative Yields HTML into metric observations."""
    results: Dict[str, Dict[str, Any]] = {}
    soup = BeautifulSoup(html, "html.parser")

    bucket_map = {
        "91D": "in_tbill_91d",
        "182D": "in_tbill_182d",
        "364D": "in_tbill_364d",
        "1Y-2Y": "in_gsec_2y",
        "4Y-5Y": "in_gsec_5y",
        "9Y-10Y": "in_gsec_10y",
        "13Y-15Y": "in_gsec_15y",
        "28Y-30Y": "in_gsec_30y",
    }

    for tr in soup.find_all("tr"):
        cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(cells) < 4:
            continue

        date_raw, bucket, security, ytm_raw = cells[0], cells[1], cells[2], cells[3]
        # Skip SGS (State Government Securities) rows; keep Central G-Sec and T-Bills
        if "SGS" in security.upper():
            continue

        metric_id = bucket_map.get(bucket.strip())
        if not metric_id:
            continue

        obs_date_match = re.search(r"(\d{4}-\d{2}-\d{2})", date_raw)
        obs_date = obs_date_match.group(1) if obs_date_match else datetime.now().strftime("%Y-%m-%d")

        try:
            val = round(float(ytm_raw.replace(",", "").strip()), 2)
        except ValueError:
            continue

        if 1.0 <= val <= 15.0:
            results[metric_id] = {"date": obs_date, "value": val}

    return results


def parse_ccil_zcyc_html(html: str) -> Optional[Tuple[str, Tuple[float, float, float, float, float, float]]]:
    """Parse latest CCIL NSS ZCYC parameters row from HTML."""
    soup = BeautifulSoup(html, "html.parser")
    for tr in soup.find_all("tr"):
        cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(cells) < 7:
            continue
        date_match = re.search(r"(\d{4}-\d{2}-\d{2})", cells[0])
        if not date_match:
            continue
        try:
            params = tuple(float(c.replace(",", "").strip()) for c in cells[1:7])
            if params[4] > 0 and params[5] > 0:
                return date_match.group(1), params  # type: ignore[return-value]
        except ValueError:
            continue
    return None


def _parse_te_date(date_cell: str, ref_year: int) -> str:
    """Parse TradingEconomics short date like 'Dec/08' into YYYY-MM-DD."""
    cleaned = date_cell.strip()
    for fmt in ("%b/%d", "%b %d"):
        try:
            parsed = datetime.strptime(f"{cleaned}/{ref_year}", f"{fmt}/%Y")
            # The page omits the year, so in early January "Dec/31" means last year.
            if parsed.date() > datetime.now().date():
                parsed = datetime.strptime(f"{cleaned}/{ref_year - 1}", f"{fmt}/%Y")
            return parsed.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return datetime.now().strftime("%Y-%m-%d")


def parse_tradingeconomics_yields_html(
    html: str, ref_year: Optional[int] = None
) -> Dict[str, Dict[str, Any]]:
    """Parse TradingEconomics India government bond yields table."""
    results: Dict[str, Dict[str, Any]] = {}
    soup = BeautifulSoup(html, "html.parser")
    year = ref_year or datetime.now().year

    label_map = {
        "India 3M": "in_tbill_91d",
        "India 6M": "in_tbill_182d",
        "India 52W": "in_gsec_1y",
        "India 2Y": "in_gsec_2y",
        "India 3Y": "in_gsec_3y",
        "India 5Y": "in_gsec_5y",
        "India 7Y": "in_gsec_7y",
        "India 10Y": "in_gsec_10y",
        "India 30Y": "in_gsec_30y",
    }

    for tr in soup.find_all("tr"):
        cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(cells) < 2:
            continue

        label = cells[0].strip()
        if label not in label_map:
            continue

        try:
            val = round(float(cells[1].replace(",", "").replace("%", "").strip()), 2)
        except ValueError:
            continue

        if not (1.0 <= val <= 15.0):
            continue

        obs_date = _parse_te_date(cells[-1], year) if len(cells) >= 3 else datetime.now().strftime("%Y-%m-%d")
        metric_id = label_map[label]
        results[metric_id] = {"date": obs_date, "value": val}

        # Use India 52W as fallback for 364D T-Bill as well
        if label == "India 52W":
            results.setdefault("in_tbill_364d", {"date": obs_date, "value": val})

    return results


def fetch_india_yield_curve() -> Dict[str, Dict[str, Any]]:
    """Fetch live India T-Bill and G-Sec yield curve observations."""
    ccil_data: Dict[str, Dict[str, Any]] = {}
    te_data: Dict[str, Dict[str, Any]] = {}
    nss_info: Optional[Tuple[str, Tuple[float, float, float, float, float, float]]] = None

    try:
        ccil_data = parse_ccil_tenorwise_html(_fetch_html(CCIL_YIELDS_URL))
    except Exception as exc:
        print(f"[IndiaYields] CCIL tenorwise fetch warning: {exc}")

    try:
        nss_info = parse_ccil_zcyc_html(_fetch_html(CCIL_ZCYC_URL))
    except Exception as exc:
        print(f"[IndiaYields] CCIL ZCYC fetch warning: {exc}")

    try:
        te_data = parse_tradingeconomics_yields_html(_fetch_html(TE_BONDS_URL))
    except Exception as exc:
        print(f"[IndiaYields] TradingEconomics fetch warning: {exc}")

    results: Dict[str, Dict[str, Any]] = {}

    # T-Bills: prefer official CCIL auction/market quotes, fallback to TradingEconomics
    for mid in ("in_tbill_91d", "in_tbill_182d", "in_tbill_364d"):
        if mid in ccil_data:
            results[mid] = ccil_data[mid]
        elif mid in te_data:
            results[mid] = te_data[mid]

    # Benchmark G-Secs 1Y..10Y and 30Y: prefer TradingEconomics exact tenors, fallback to CCIL
    for mid in (
        "in_gsec_1y",
        "in_gsec_2y",
        "in_gsec_3y",
        "in_gsec_5y",
        "in_gsec_7y",
        "in_gsec_10y",
        "in_gsec_30y",
    ):
        if mid in te_data:
            results[mid] = te_data[mid]
        elif mid in ccil_data:
            results[mid] = ccil_data[mid]

    # 15Y G-Sec: prefer official CCIL 13Y-15Y benchmark, fallback to NSS curve
    if "in_gsec_15y" in ccil_data:
        results["in_gsec_15y"] = ccil_data["in_gsec_15y"]
    elif nss_info is not None:
        nss_date, params = nss_info
        results["in_gsec_15y"] = {
            "date": nss_date,
            "value": round(_nss_yield(15.0, *params), 2),
        }

    # 20Y G-Sec: interpolate between 15Y and 30Y preserving CCIL NSS curvature
    if "in_gsec_15y" in results and "in_gsec_30y" in results:
        y15 = results["in_gsec_15y"]["value"]
        y30 = results["in_gsec_30y"]["value"]
        obs_date = max(results["in_gsec_15y"]["date"], results["in_gsec_30y"]["date"])
        if nss_info is not None:
            _, params = nss_info
            n15 = _nss_yield(15.0, *params)
            n20 = _nss_yield(20.0, *params)
            n30 = _nss_yield(30.0, *params)
            frac = (n20 - n15) / (n30 - n15) if abs(n30 - n15) > 1e-6 else (1.0 / 3.0)
            frac = min(max(frac, 0.0), 1.0)
        else:
            frac = 1.0 / 3.0
        results["in_gsec_20y"] = {
            "date": obs_date,
            "value": round(y15 + frac * (y30 - y15), 2),
        }
    elif nss_info is not None:
        nss_date, params = nss_info
        results["in_gsec_20y"] = {
            "date": nss_date,
            "value": round(_nss_yield(20.0, *params), 2),
        }

    print(f"[IndiaYields] Fetched {len(results)} India yield curve points.")
    return results
