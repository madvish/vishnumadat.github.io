"""Unit tests for India G-Sec yield curve and RBI MMO scrapers."""

from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

BASE_DIR = Path(__file__).resolve().parent.parent
PIPELINE_DIR = BASE_DIR / "pipeline"
if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

from fetchers.india_yields import (
    fetch_india_yield_curve,
    parse_ccil_tenorwise_html,
    parse_ccil_zcyc_html,
    parse_tradingeconomics_yields_html,
)
from fetchers.rbi import fetch_latest_rbi_mmo


SAMPLE_CCIL_TENORWISE = """
<table>
  <tr><th>Date</th><th>Tenor Bucket</th><th>Security</th><th>YTM (%)</th></tr>
  <tr><td>2026-12-08 00:00:00.0</td><td>91D</td><td>91 DTB (04/03/2027)</td><td>6.1081</td></tr>
  <tr><td>2026-12-08 00:00:00.0</td><td>182D</td><td>182 DTB (03/06/2027)</td><td>6.6413</td></tr>
  <tr><td>2026-12-08 00:00:00.0</td><td>364D</td><td>364 DTB (02/12/2027)</td><td>6.7450</td></tr>
  <tr><td>2026-12-08 00:00:00.0</td><td>1Y-2Y</td><td>7.06% GS 2028</td><td>6.7944</td></tr>
  <tr><td>2026-12-08 00:00:00.0</td><td>4Y-5Y</td><td>6.53% GS 2031</td><td>7.1195</td></tr>
  <tr><td>2026-12-08 00:00:00.0</td><td>9Y-10Y</td><td>6.94% GS 2036</td><td>7.2579</td></tr>
  <tr><td>2026-12-08 00:00:00.0</td><td>13Y-15Y</td><td>7.06% GS 2041</td><td>7.4265</td></tr>
  <tr><td>2026-12-08 00:00:00.0</td><td>28Y-30Y</td><td>7.63% GS 2056</td><td>7.6900</td></tr>
  <tr><td>2026-12-08 00:00:00.0</td><td>10Y</td><td>7.99% KARNATAKA SGS 2037</td><td>7.9900</td></tr>
</table>
"""

SAMPLE_CCIL_ZCYC = """
<table>
  <tr><th>Date</th><th>b0</th><th>b1</th><th>b2</th><th>b3</th><th>t1</th><th>t2</th></tr>
  <tr><td>2026-12-08 00:00:00.0</td><td>7.2315</td><td>-1.6838</td><td>4.6165</td><td>2.7428</td><td>20.0</td><td>1.9739</td></tr>
</table>
"""

SAMPLE_TE_YIELDS = """
<table>
  <tr><th>Bonds</th><th>Yield</th><th></th><th>Day</th><th>Month</th><th>Year</th><th>Date</th></tr>
  <tr><td>India 10Y</td><td>7.27</td><td></td><td>-0.002%</td><td>0.095%</td><td>0.672%</td><td>Dec/08</td></tr>
  <tr><td>India 52W</td><td>6.80</td><td></td><td>-0.030%</td><td>0.029%</td><td>1.230%</td><td>Dec/08</td></tr>
  <tr><td>India 2Y</td><td>6.74</td><td></td><td>-0.302%</td><td>-0.123%</td><td>0.966%</td><td>Dec/08</td></tr>
  <tr><td>India 30Y</td><td>7.70</td><td></td><td>0.006%</td><td>-0.029%</td><td>0.312%</td><td>Dec/09</td></tr>
  <tr><td>India 3M</td><td>6.11</td><td></td><td>-0.010%</td><td>0.410%</td><td>0.860%</td><td>Dec/09</td></tr>
  <tr><td>India 3Y</td><td>6.91</td><td></td><td>-0.106%</td><td>0.045%</td><td>1.149%</td><td>Dec/09</td></tr>
  <tr><td>India 5Y</td><td>7.12</td><td></td><td>-0.024%</td><td>0.114%</td><td>0.800%</td><td>Dec/09</td></tr>
  <tr><td>India 6M</td><td>6.56</td><td></td><td>-0.004%</td><td>0.261%</td><td>1.122%</td><td>Dec/09</td></tr>
  <tr><td>India 7Y</td><td>7.21</td><td></td><td>-0.023%</td><td>0.034%</td><td>0.615%</td><td>Dec/09</td></tr>
</table>
"""


class TestIndiaYields(unittest.TestCase):
    def test_parse_ccil_tenorwise_skips_sgs_and_parses_buckets(self):
        parsed = parse_ccil_tenorwise_html(SAMPLE_CCIL_TENORWISE)
        self.assertEqual(parsed["in_tbill_91d"], {"date": "2026-12-08", "value": 6.11})
        self.assertEqual(parsed["in_tbill_182d"], {"date": "2026-12-08", "value": 6.64})
        self.assertEqual(parsed["in_tbill_364d"], {"date": "2026-12-08", "value": 6.75})
        self.assertEqual(parsed["in_gsec_10y"], {"date": "2026-12-08", "value": 7.26})
        self.assertEqual(parsed["in_gsec_15y"], {"date": "2026-12-08", "value": 7.43})

    def test_parse_tradingeconomics_yields(self):
        parsed = parse_tradingeconomics_yields_html(SAMPLE_TE_YIELDS, ref_year=2026)
        self.assertEqual(parsed["in_gsec_1y"], {"date": "2026-12-08", "value": 6.8})
        self.assertEqual(parsed["in_gsec_2y"], {"date": "2026-12-08", "value": 6.74})
        self.assertEqual(parsed["in_gsec_3y"], {"date": "2026-12-09", "value": 6.91})
        self.assertEqual(parsed["in_gsec_5y"], {"date": "2026-12-09", "value": 7.12})
        self.assertEqual(parsed["in_gsec_7y"], {"date": "2026-12-09", "value": 7.21})
        self.assertEqual(parsed["in_gsec_10y"], {"date": "2026-12-08", "value": 7.27})
        self.assertEqual(parsed["in_gsec_30y"], {"date": "2026-12-09", "value": 7.7})

    def test_parse_ccil_zcyc_html(self):
        parsed = parse_ccil_zcyc_html(SAMPLE_CCIL_ZCYC)
        self.assertIsNotNone(parsed)
        obs_date, params = parsed
        self.assertEqual(obs_date, "2026-12-08")
        self.assertEqual(params[0], 7.2315)

    @patch("fetchers.india_yields._fetch_html")
    def test_fetch_india_yield_curve_combines_all_12_points(self, mock_fetch):
        mock_fetch.side_effect = [
            SAMPLE_CCIL_TENORWISE,
            SAMPLE_CCIL_ZCYC,
            SAMPLE_TE_YIELDS,
        ]
        res = fetch_india_yield_curve()
        self.assertEqual(len(res), 12)
        self.assertEqual(res["in_tbill_91d"]["value"], 6.11)
        self.assertEqual(res["in_gsec_1y"]["value"], 6.80)
        self.assertEqual(res["in_gsec_10y"]["value"], 7.27)
        self.assertEqual(res["in_gsec_15y"]["value"], 7.43)
        self.assertGreater(res["in_gsec_20y"]["value"], res["in_gsec_15y"]["value"])
        self.assertLess(res["in_gsec_20y"]["value"], res["in_gsec_30y"]["value"])

    @patch("fetchers.rbi.requests.Session")
    def test_rbi_mmo_ignores_outer_wrapper_rows(self, mock_session_cls):
        index_html = '<a href="BS_PressReleaseDisplay.aspx?prid=64152">Money Market Operations as on December 08, 2026</a>'
        detail_html = """
        <table>
          <tr><td>
            <table>
              <tr><td>A. Overnight Segment</td><td>7,70,654</td><td>5.88</td><td>4.90-7.75</td></tr>
              <tr><td>3. MSF #</td><td>Tue, 08/12/2026</td><td>1</td><td>Wed</td><td>702.00</td><td>6.25</td></tr>
              <tr><td>4. SDF Δ#</td><td>Tue, 08/12/2026</td><td>1</td><td>Wed</td><td>1,30,445.00</td><td>5.75</td></tr>
            </table>
          </td></tr>
        </table>
        """
        resp_index = MagicMock(status_code=200, text=index_html)
        resp_detail = MagicMock(status_code=200, text=detail_html)
        session = MagicMock()
        session.get.side_effect = [resp_index, resp_detail]
        mock_session_cls.return_value = session

        res = fetch_latest_rbi_mmo()
        self.assertEqual(res["in_msf"]["value"], 6.25)
        self.assertEqual(res["in_sdf"]["value"], 5.75)
        self.assertEqual(res["in_repo"]["value"], 6.0)
        self.assertEqual(res["in_wacr"]["value"], 5.88)


if __name__ == "__main__":
    unittest.main()
