"""定期収集の権限と通知の回帰テスト。GitHub CLI はスタブに差し替える。"""
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/fetch-trends.yml").read_text(encoding="utf-8")


class WorkflowTests(unittest.TestCase):
    def test_review_only(self):
        fetch, notify = WORKFLOW.split("\n  notify:\n")
        self.assertNotRegex(WORKFLOW, r"contents:\s*write|git\s+(?:push|commit|tag)\b")
        self.assertIn("contents: read", fetch)
        self.assertNotIn("issues: write", fetch)
        self.assertIn("persist-credentials: false", fetch)
        self.assertIn("actions/upload-artifact@", fetch)
        self.assertIn("'proposals/*.md'", fetch)
        self.assertIn("issues: write", notify)
        self.assertIn("github.event_name == 'schedule'", notify)
        self.assertIn("needs.fetch.result != 'success'", notify)
        self.assertNotIn("actions/checkout", notify)

    @unittest.skipUnless(shutil.which("bash"), "requires bash")
    def test_notify_once_and_fail_closed(self):
        notify = WORKFLOW.split("\n  notify:\n")[1]
        script = textwrap.dedent(notify.split("        run: |\n")[1])
        for scenario, expected, posted in [("new", 0, True), ("existing", 0, False), ("error", 1, False)]:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                stub = Path(tmp, "gh")
                # 外部の実行ファイルとトークンは使用しない。
                stub.write_text("""#!/bin/sh
case "$2" in
  --paginate)
    case "$SCENARIO" in
      error) exit 1 ;;
      existing) echo 24 ;;
    esac ;;
  --method) test "$3" = POST || exit 2
    printf '%s\\n' "$*" >> posted ;;
  *) exit 3 ;;
esac
""", encoding="utf-8")
                stub.chmod(0o700)
                result = subprocess.run(
                    [shutil.which("bash"), "--noprofile", "--norc"], input=script, text=True,
                    capture_output=True, timeout=5, cwd=tmp,
                    env={"PATH": tmp, "GH_REPO": "owner/repo", "GITHUB_RUN_ID": "100",
                         "GITHUB_SERVER_URL": "https://example.invalid", "SCENARIO": scenario},
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                log = Path(tmp, "posted")
                self.assertEqual(log.exists(), posted)
                if posted:
                    self.assertEqual(log.read_text().count("owner/repo/actions/runs/100"), 1)
