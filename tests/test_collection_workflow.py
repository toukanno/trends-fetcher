"""取得結果とワークフローの境界を、通信や実際の成果物の変更なしで確認する。"""
import io
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import fetch_trends as ft


class CollectionWorkflowTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            ft, ROOT=root, README=root / "README.md", SEEN_FILE=root / "data/seen.json",
            DATA_DIR=root / "data", PROPOSALS_DIR=root / "proposals", TRENDS_DIR=root / "trends",
        ))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.dict("os.environ", {"GITHUB_TOKEN": ""}))

    def test_failed_api_call_is_a_failed_job_and_publishes_nothing(self):
        for code in (429, 503):
            error = urllib.error.HTTPError("https://example.invalid", code, "unavailable", {}, None)
            with self.subTest(code=code), patch.object(ft.urllib.request, "urlopen", side_effect=error), \
                    patch.object(ft, "REQUEST_ATTEMPTS", 1, create=True):
                self.assertEqual(ft.main(), 1)
                self.assertFalse(list(ft.ROOT.iterdir()))

    def test_generated_readme_preserves_human_review_instructions(self):
        with patch.object(ft, "_request", return_value={"items": []}):
            self.assertEqual(ft.main(), 0)
        header = ft.README.read_text().split("## Daily logs")[0]
        tracked = Path(__file__).resolve().parents[1] / "README.md"
        self.assertIn("[Review and publish by PR](docs/review.md)", header)
        self.assertEqual(header, tracked.read_text().split("## Daily logs")[0])
