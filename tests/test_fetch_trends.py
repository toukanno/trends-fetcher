import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from scripts import fetch_trends


class RepositoryValidationTests(unittest.TestCase):
    def test_search_only_returns_validated_fields(self):
        response = {"items": [
            {
                "full_name": "example/demo_repo",
                "name": "other-name",
                "html_url": "https://example.org/other-name",
                "stargazers_count": 35,
                "language": "TypeScript",
                "description": "  AI\r\n tool\x00 for\u202e developers. ",
                "extra": "ignored",
            },
            {"full_name": "missing-slash", "stargazers_count": 28},
            {"full_name": "example/..", "stargazers_count": 28},
            {"full_name": "example/unknown-stars", "stargazers_count": True},
            "invalid structure",
        ]}

        with patch.object(fetch_trends, "_request", return_value=response):
            with redirect_stderr(io.StringIO()) as log:
                items = fetch_trends.search_repos("2026-06-01", None, None)

        self.assertEqual(items, [{
            "full_name": "example/demo_repo",
            "name": "demo_repo",
            "html_url": "https://github.com/example/demo_repo",
            "stargazers_count": 35,
            "language": "TypeScript",
            "description": "AI tool for developers.",
        }])
        self.assertIn("Skipped 4 invalid repositories", log.getvalue())
        self.assertEqual(fetch_trends.classify_genre(items[0]), "AI/エージェント")

    def test_invalid_page_is_reported(self):
        with patch.object(fetch_trends, "_request", return_value={"items": {}}):
            with self.assertRaisesRegex(ValueError, "invalid items list"):
                fetch_trends.search_repos("2026-06-01", None, None)

    def test_optional_text_is_type_checked_and_bounded(self):
        response = {"items": [{
            "full_name": "example/project",
            "stargazers_count": 32,
            "language": ["TypeScript"],
            "description": "あ" * 500,
        }]}
        with patch.object(fetch_trends, "_request", return_value=response):
            item, = fetch_trends.search_repos("2026-06-01", None, None)

        self.assertIsNone(item["language"])
        self.assertEqual(len(item["description"]), 350)

    def test_markdown_preserves_display_text_without_formatting(self):
        item = fetch_trends._normalize_repository({
            "full_name": "example/project",
            "stargazers_count": 32,
            "language": "C#",
            "description": "**Note** | <sample> & more",
        })
        self.assertIsNotNone(item)
        self.assertEqual(
            fetch_trends.format_row(item),
            "| [example/project](https://github.com/example/project) | 32 | C&#35; | "
            "&#42;&#42;Note&#42;&#42; &#124; &#60;sample&#62; &#38; more |",
        )
        self.assertTrue(fetch_trends.build_proposal(item).endswith("with C&#35;."))


if __name__ == "__main__":
    unittest.main()
