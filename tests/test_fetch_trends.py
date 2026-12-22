"""Regression tests for scripts/fetch_trends.py.

Run with: python -m pytest tests/
"""

from __future__ import annotations

import importlib.util
import io
import json
import urllib.error
from datetime import date
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "fetch_trends.py"
_spec = importlib.util.spec_from_file_location("fetch_trends", SCRIPT)
ft = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ft)


def item(name="owner/repo", description="", language=None, stars=100):
    return {
        "name": name.split("/")[-1],
        "full_name": name,
        "html_url": f"https://github.com/{name}",
        "description": description,
        "language": language,
        "stargazers_count": stars,
    }


# --- keyword matching: word boundaries, not substrings ---------------------


@pytest.mark.parametrize(
    "description",
    [
        "Now available for everyone",  # "ai" inside "available"
        "He said it maintains itself",  # "ai" inside "said"/"maintains"
        "A rapid prototyping kit",  # "api" inside "rapid"
    ],
)
def test_classify_genre_no_substring_false_positives(description):
    assert ft.classify_genre(item(description=description)) == "その他"


def test_classify_genre_database_is_infra_not_data():
    # "data" must not match inside "database"; the infra keyword wins.
    assert ft.classify_genre(item(description="A fast database engine")) == "インフラ/バックエンド"


@pytest.mark.parametrize(
    "name,description,genre",
    [
        ("owner/ai-agent", "", "AI/エージェント"),  # hyphen boundary
        ("owner/ai_agent", "", "AI/エージェント"),  # underscore boundary
        ("owner/tool", "An LLM assistant", "AI/エージェント"),
        ("owner/tool", "Powered by OpenAI models", "AI/エージェント"),
        ("owner/tool", "Multiple agents collaborating", "AI/エージェント"),  # plural
        ("owner/tool", "A retro game engine", "ゲーム"),
        ("owner/tool", "REST APIs for your server", "インフラ/バックエンド"),
        ("owner/tool", "Data pipelines and analytics", "データ/分析"),
    ],
)
def test_classify_genre_word_matches(name, description, genre):
    assert ft.classify_genre(item(name=name, description=description)) == genre


def test_build_proposal_no_substring_false_positives():
    # "ai" in "available" and "ui" in "build"/"guide" must not steer the focus.
    proposal = ft.build_proposal(item(description="Available now: build guide included"))
    assert "rapid prototype" in proposal


def test_build_proposal_ai_focus():
    proposal = ft.build_proposal(item(description="An AI assistant for teams"))
    assert "AI-assisted" in proposal


# --- seen.json: formats, corruption, GC, atomic save ------------------------


@pytest.fixture()
def seen_file(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = data_dir / "seen.json"
    monkeypatch.setattr(ft, "DATA_DIR", data_dir)
    monkeypatch.setattr(ft, "SEEN_FILE", path)
    return path


def test_load_seen_missing_file(seen_file):
    assert ft.load_seen() == {}


def test_load_seen_legacy_list_format(seen_file):
    seen_file.write_text(json.dumps(["a/b", "c/d"]))
    assert ft.load_seen() == {"a/b": None, "c/d": None}


def test_load_seen_dated_format(seen_file):
    seen_file.write_text(json.dumps({"a/b": "2026-06-01"}))
    assert ft.load_seen() == {"a/b": "2026-06-01"}


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        json.dumps({"a/b": "not-a-date"}),
        json.dumps({"a/b": 123}),
        json.dumps(["a/b", 123]),
        json.dumps("just a string"),
    ],
)
def test_load_seen_corrupt_raises_instead_of_empty(seen_file, content):
    seen_file.write_text(content)
    with pytest.raises(ft.SeenDataError):
        ft.load_seen()


def test_save_seen_roundtrip_and_legacy_migration(seen_file):
    today = date(2026, 6, 30)
    ft.save_seen({"a/b": None, "c/d": "2026-06-01"}, today)
    # Legacy (undated) entries are stamped with the migration date.
    assert json.loads(seen_file.read_text()) == {"a/b": "2026-06-30", "c/d": "2026-06-01"}
    assert ft.load_seen() == {"a/b": "2026-06-30", "c/d": "2026-06-01"}
    # Atomic save leaves no temp files behind.
    assert [p.name for p in seen_file.parent.iterdir()] == ["seen.json"]


def test_prune_seen_gc():
    today = date(2026, 6, 30)
    seen = {
        "old/repo": "2026-01-01",  # > 90 days ago: dropped
        "edge/repo": "2026-04-01",  # exactly 90 days ago: kept
        "new/repo": "2026-06-29",
        "legacy/repo": None,  # undated: kept until stamped on save
    }
    assert ft.prune_seen(seen, today) == {
        "edge/repo": "2026-04-01",
        "new/repo": "2026-06-29",
        "legacy/repo": None,
    }


# --- API requests: retry transient failures, fail loudly --------------------


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def http_error(code, headers=None):
    return urllib.error.HTTPError(
        "https://api.github.com/search/repositories", code, "err", headers or {}, None
    )


def test_request_retries_urlerror_then_succeeds(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout):
        calls.append(1)
        if len(calls) < 3:
            raise urllib.error.URLError("connection reset")
        return FakeResponse(json.dumps({"items": []}).encode())

    monkeypatch.setattr(ft.urllib.request, "urlopen", fake_urlopen)
    sleeps = []
    assert ft._request("https://example.invalid", None, sleep=sleeps.append) == {"items": []}
    assert len(calls) == 3
    assert len(sleeps) == 2


def test_request_retries_5xx_and_honours_retry_after(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise http_error(503, {"Retry-After": "7"})
        return FakeResponse(b"{}")

    monkeypatch.setattr(ft.urllib.request, "urlopen", fake_urlopen)
    sleeps = []
    assert ft._request("https://example.invalid", None, sleep=sleeps.append) == {}
    assert sleeps == [7.0]


def test_request_gives_up_after_attempts(monkeypatch):
    def fake_urlopen(req, timeout):
        raise urllib.error.URLError("dns failure")

    monkeypatch.setattr(ft.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ft.FetchError):
        ft._request("https://example.invalid", None, sleep=lambda s: None)


def test_request_does_not_retry_client_errors(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout):
        calls.append(1)
        raise http_error(422)

    monkeypatch.setattr(ft.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ft.FetchError):
        ft._request("https://example.invalid", None, sleep=lambda s: None)
    assert len(calls) == 1


def test_search_repos_propagates_failure(monkeypatch):
    def failing_request(url, token):
        raise ft.FetchError("boom")

    monkeypatch.setattr(ft, "_request", failing_request)
    with pytest.raises(ft.FetchError):
        ft.search_repos("2026-06-23", None, None)


# --- main(): failure is non-zero and writes nothing -------------------------


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    for attr, sub in [
        ("TRENDS_DIR", "trends"),
        ("PROPOSALS_DIR", "proposals"),
        ("DATA_DIR", "data"),
    ]:
        path = tmp_path / sub
        path.mkdir()
        monkeypatch.setattr(ft, attr, path)
    monkeypatch.setattr(ft, "SEEN_FILE", tmp_path / "data" / "seen.json")
    monkeypatch.setattr(ft, "README", tmp_path / "README.md")
    monkeypatch.setattr(ft, "ROOT", tmp_path)
    return tmp_path


def test_main_fetch_failure_exits_nonzero_and_writes_nothing(workspace, monkeypatch):
    def failing_search(since, language, token):
        raise ft.FetchError("api down")

    monkeypatch.setattr(ft, "search_repos", failing_search)
    assert ft.main() == 1
    assert list(workspace.rglob("*.md")) == []
    assert not (workspace / "data" / "seen.json").exists()


def test_main_corrupt_seen_exits_nonzero_and_preserves_file(workspace, monkeypatch):
    seen_path = workspace / "data" / "seen.json"
    seen_path.write_text("{corrupt")
    monkeypatch.setattr(ft, "search_repos", lambda since, language, token: [])
    assert ft.main() == 1
    assert seen_path.read_text() == "{corrupt"


def test_main_new_repo_flow_and_dedup(workspace, monkeypatch):
    found = [item(name="owner/new-repo", description="An AI agent")]
    monkeypatch.setattr(ft, "search_repos", lambda since, language, token: list(found))

    assert ft.main() == 0
    seen = json.loads((workspace / "data" / "seen.json").read_text())
    assert list(seen) == ["owner/new-repo"]
    assert list((workspace / "trends").glob("*.md"))
    assert list((workspace / "proposals").glob("*.md"))

    # Second run: already seen, so no new trend section is appended, but the
    # run still succeeds.
    trends_before = next((workspace / "trends").glob("*.md")).read_text()
    assert ft.main() == 0
    assert next((workspace / "trends").glob("*.md")).read_text() == trends_before


def test_main_no_new_still_migrates_and_gcs_seen(workspace, monkeypatch):
    seen_path = workspace / "data" / "seen.json"
    seen_path.write_text(json.dumps(["legacy/repo"]))  # legacy list format
    monkeypatch.setattr(ft, "search_repos", lambda since, language, token: [])
    assert ft.main() == 0
    migrated = json.loads(seen_path.read_text())
    assert list(migrated) == ["legacy/repo"]
    # Stamped with a real date so it can age out via GC.
    date.fromisoformat(migrated["legacy/repo"])
