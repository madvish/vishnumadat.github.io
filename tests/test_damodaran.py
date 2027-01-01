import unittest
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

BASE_DIR = Path(__file__).resolve().parent.parent
PIPELINE_DIR = BASE_DIR / "pipeline"
if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

from fetchers.damodaran import fetch_damodaran_erp


class TestDamodaranFetcher(unittest.TestCase):

    @patch("fetchers.damodaran.urllib.request.urlopen")
    def test_fetch_damodaran_erp(self, mock_urlopen):
        row = "".join(f"<td>{c}</td>" for c in ("India", "Baa3", "1.87%", "2.85%", "7.08%"))
        resp = MagicMock()
        resp.read.return_value = f"<table><tr>{row}</tr></table>".encode()
        mock_urlopen.return_value.__enter__.return_value = resp
        self.assertEqual(fetch_damodaran_erp()["in_nifty_erp"]["value"], 7.08)

    @patch("fetchers.damodaran.urllib.request.urlopen", side_effect=OSError("down"))
    def test_failure_returns_nothing(self, _):
        self.assertEqual(fetch_damodaran_erp(), {})


if __name__ == "__main__":
    unittest.main()
