#!/usr/bin/env python3
"""Fetch trending GitHub repositories and append a deduplicated Markdown log.

Strategy: the GitHub REST API does not expose github.com/trending directly,
so we approximate it by querying repositories created within the recent window
and ranking them by stars. Repos that have already been written to a previous
daily file are skipped via ``data/seen.json``.
"""

from __future__ import annotations

import functools
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRENDS_DIR = ROOT / "trends"
DATA_DIR = ROOT / "data"
SEEN_FILE = DATA_DIR / "seen.json"
README = ROOT / "README.md"
PROPOSALS_DIR = ROOT / "proposals"

WINDOW_DAYS = 7
MIN_STARS = 25
PER_PAGE = 50
MAX_PAGES = 4
LANGUAGES: tuple[str | None, ...] = (None,)  # None = all languages
TYPE_SCRIPT = "TypeScript"

# Transient API failures (429 / 5xx / connection errors) are retried with
# exponential backoff; a run that still fails exits non-zero instead of
# looking like "no new repositories".
REQUEST_ATTEMPTS = 3
RETRY_BASE_DELAY = 2.0  # seconds; doubled per attempt, capped below
RETRY_MAX_DELAY = 60.0

# Seen entries older than this are garbage-collected. The search window only
# covers repositories created within WINDOW_DAYS, so entries far older than
# that can never match again.
SEEN_RETENTION_DAYS = 90


class FetchError(RuntimeError):
    """The GitHub Search API could not be read (after retries)."""


class SeenDataError(RuntimeError):
    """data/seen.json exists but is corrupt or in an unexpected format."""


GENRE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "ゲーム": ("game", "gaming", "unity", "unreal", "retro", "steam", "rpg"),
    # "openai"/"chatgpt"/"gpt" are explicit keywords: word-boundary matching
    # would otherwise miss them now that bare "ai" no longer matches inside
    # other words.
    "AI/エージェント": ("agent", "assistant", "llm", "ai", "rag", "mcp", "openai", "chatgpt", "gpt"),
    "開発者ツール": ("cli", "sdk", "plugin", "devtool", "developer", "tooling"),
    "データ/分析": ("data", "analytics", "pipeline", "dataset", "visualization"),
    "インフラ/バックエンド": ("api", "server", "database", "postgres", "cloud", "worker"),
}


def _retry_delay(attempt: int, exc: BaseException) -> float:
    """Backoff before the next attempt, honouring Retry-After when present."""
    if isinstance(exc, urllib.error.HTTPError):
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        if retry_after:
            try:
                return min(float(retry_after), RETRY_MAX_DELAY)
            except ValueError:
                pass
    return min(RETRY_BASE_DELAY * (2**attempt), RETRY_MAX_DELAY)


def _request(url: str, token: str | None, sleep=time.sleep) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "trends-fetcher",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    if token:
        req.add_header("Authorization", f"Bearer {token}")

    last_exc: BaseException | None = None
    for attempt in range(REQUEST_ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            # 429 (rate limit) and 5xx are transient; other 4xx will not
            # succeed on retry.
            if exc.code != 429 and exc.code < 500:
                raise FetchError(f"GitHub API request failed: HTTP {exc.code} for {url}") from exc
            last_exc = exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_exc = exc
        if attempt < REQUEST_ATTEMPTS - 1:
            delay = _retry_delay(attempt, last_exc)
            print(
                f"request failed ({last_exc}); retrying in {delay:.0f}s "
                f"(attempt {attempt + 2}/{REQUEST_ATTEMPTS})",
                file=sys.stderr,
            )
            sleep(delay)
    raise FetchError(
        f"GitHub API request failed after {REQUEST_ATTEMPTS} attempts: {last_exc} ({url})"
    ) from last_exc


def search_repos(since: str, language: str | None, token: str | None) -> list[dict]:
    q_parts = [f"created:>={since}", f"stars:>={MIN_STARS}"]
    if language:
        q_parts.append(f"language:{language}")
    query = " ".join(q_parts)

    items: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
            {
                "q": query,
                "sort": "stars",
                "order": "desc",
                "per_page": PER_PAGE,
                "page": page,
            }
        )
        # FetchError propagates: a failed search must fail the run (non-zero
        # exit) rather than masquerade as "no new repositories", and no
        # partial results are written.
        data = _request(url, token)
        batch = data.get("items", [])
        items.extend(batch)
        if len(batch) < PER_PAGE:
            break
    return items


def load_seen() -> dict[str, str | None]:
    """Load dedup state as ``{full_name: first-seen date (ISO) or None}``.

    The legacy format is a plain list of names; those entries load with a
    ``None`` date and are stamped with the migration date on the next save.
    A corrupt or unexpected file raises SeenDataError instead of silently
    returning an empty state, which would re-list every known repository
    as new.
    """
    if not SEEN_FILE.exists():
        return {}
    try:
        raw = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SeenDataError(f"{SEEN_FILE} is corrupt: {exc}") from exc

    if isinstance(raw, list):  # legacy format: ["owner/repo", ...]
        if not all(isinstance(name, str) for name in raw):
            raise SeenDataError(f"{SEEN_FILE}: legacy list contains non-string entries")
        return {name: None for name in raw}
    if isinstance(raw, dict):  # current format: {"owner/repo": "YYYY-MM-DD"}
        seen: dict[str, str | None] = {}
        for name, first_seen in raw.items():
            if not isinstance(name, str) or not isinstance(first_seen, str):
                raise SeenDataError(f"{SEEN_FILE}: entries must map names to date strings")
            try:
                date.fromisoformat(first_seen)
            except ValueError as exc:
                raise SeenDataError(
                    f"{SEEN_FILE}: invalid first-seen date for {name!r}: {first_seen!r}"
                ) from exc
            seen[name] = first_seen
        return seen
    raise SeenDataError(f"{SEEN_FILE}: unexpected top-level type {type(raw).__name__}")


def prune_seen(
    seen: dict[str, str | None], today: date, retention_days: int = SEEN_RETENTION_DAYS
) -> dict[str, str | None]:
    """Drop entries first seen more than ``retention_days`` ago.

    Undated (legacy) entries are kept; they receive a date on save and
    become eligible for GC from then on.
    """
    cutoff = today - timedelta(days=retention_days)
    return {
        name: first_seen
        for name, first_seen in seen.items()
        if first_seen is None or date.fromisoformat(first_seen) >= cutoff
    }


def save_seen(seen: dict[str, str | None], today: date) -> None:
    """Persist dedup state atomically (temp file + os.replace).

    Undated legacy entries are stamped with ``today`` so they age out via
    prune_seen instead of being kept forever.
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {name: (first_seen or today.isoformat()) for name, first_seen in sorted(seen.items())}
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=DATA_DIR, prefix=".seen-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, SEEN_FILE)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise




@functools.lru_cache(maxsize=None)
def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    # Word-boundary match: the keyword must not be glued to other letters or
    # digits, so "ai" does not match "available" and "api" does not match
    # "rapid". Hyphens/underscores/slashes count as boundaries ("ai-agent",
    # "ai_agent"), and a plural "s"/"es" suffix is allowed ("agents").
    return re.compile(rf"(?<![a-z0-9]){re.escape(keyword)}(?:e?s)?(?![a-z0-9])")


def _contains_keyword(text: str, keywords: tuple[str, ...]) -> bool:
    """True if any keyword appears in lowercased ``text`` as a whole word."""
    return any(_keyword_pattern(k).search(text) for k in keywords)


def build_proposal(item: dict) -> str:
    """Create a concise application proposal from repository metadata."""
    name = item["full_name"].split("/")[-1]
    lang = item.get("language")
    desc = (item.get("description") or "").strip().lower()

    if _contains_keyword(desc, ("agent", "assistant", "llm", "ai", "openai", "chatgpt", "gpt")):
        focus = "AI-assisted feature or internal automation"
    elif _contains_keyword(desc, ("api", "sdk", "service")):
        focus = "backend integration or API product"
    elif _contains_keyword(desc, ("ui", "frontend", "design", "web")):
        focus = "web user experience improvement"
    elif _contains_keyword(desc, ("data", "analytics", "pipeline")):
        focus = "data pipeline and analytics workflow"
    else:
        focus = "rapid prototype for new app capabilities"

    lang_hint = f" with {lang}" if lang else ""
    return f"Pilot `{name}` as a {focus}{lang_hint}."


def _combined_text(item: dict) -> str:
    desc = item.get("description") or ""
    name = item.get("name") or ""
    full_name = item.get("full_name") or ""
    return f"{name} {full_name} {desc}".lower()


def classify_genre(item: dict) -> str:
    text = _combined_text(item)
    for genre, keywords in GENRE_KEYWORDS.items():
        if _contains_keyword(text, keywords):
            return genre
    return "その他"


def branch_suggestion(item: dict) -> str:
    base = (item.get("name") or "repo").lower()
    sanitized = "".join(ch if ch.isalnum() else "-" for ch in base).strip("-")
    sanitized = "-".join(part for part in sanitized.split("-") if part)
    return f"spike/{sanitized[:28] or 'repo'}"


def append_proposals_section(now: datetime, new_items: list[dict]) -> Path:
    PROPOSALS_DIR.mkdir(parents=True, exist_ok=True)
    today = now.date().isoformat()
    path = PROPOSALS_DIR / f"{today}.md"

    lines: list[str] = []
    if not path.exists():
        lines.append(f"# App repository proposals — {today}")
        lines.append("")
        lines.append("Run-by-run application proposals derived from trending repositories.")
        lines.append("")

    time_label = now.strftime("%H:%M UTC")
    lines.append(f"## {time_label} — {len(new_items)} proposals")
    lines.append("")
    if not new_items:
        lines.append("- No new repositories in this run. Revisit previous proposals and reprioritize roadmap.")
    else:
        by_genre: dict[str, list[dict]] = {}
        for item in new_items:
            genre = classify_genre(item)
            by_genre.setdefault(genre, []).append(item)

        for genre in ("ゲーム", "AI/エージェント", "開発者ツール", "データ/分析", "インフラ/バックエンド", "その他"):
            bucket = by_genre.get(genre, [])
            if not bucket:
                continue
            lines.append(f"### {genre} ({len(bucket)})")
            lines.append("")
            for item in bucket[:15]:
                repo = item["full_name"]
                url = item["html_url"]
                proposal = build_proposal(item)
                branch = branch_suggestion(item)
                lines.append(f"- **[{repo}]({url})**: {proposal} 推奨検証ブランチ: `{branch}`。")
            lines.append("")

        ts_items = [item for item in new_items if item.get("language") == TYPE_SCRIPT]
        if ts_items:
            lines.append(f"### TypeScript注目枠 ({len(ts_items)})")
            lines.append("")
            for item in ts_items[:10]:
                repo = item["full_name"]
                url = item["html_url"]
                stars = item.get("stargazers_count", 0)
                branch = branch_suggestion(item)
                lines.append(f"- **[{repo}]({url})** / ⭐ {stars:,} / branch `{branch}`")
    lines.append("")

    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    return path


def format_row(item: dict) -> str:
    name = item["full_name"]
    url = item["html_url"]
    stars = item.get("stargazers_count", 0)
    lang = item.get("language") or "—"
    desc = (item.get("description") or "").replace("\n", " ").replace("|", "\\|").strip()
    if not desc:
        desc = "_(no description)_"
    return f"| [{name}]({url}) | {stars:,} | {lang} | {desc} |"


def append_run_section(now: datetime, since: str, new_items: list[dict]) -> Path:
    TRENDS_DIR.mkdir(parents=True, exist_ok=True)
    today = now.date().isoformat()
    path = TRENDS_DIR / f"{today}.md"

    lines: list[str] = []
    if not path.exists():
        lines.append(f"# Trending repositories — {today}")
        lines.append("")
        lines.append(
            "New repositories (created within the last "
            f"{WINDOW_DAYS} days, ``stars >= {MIN_STARS}``) discovered on this "
            "date. Each section corresponds to one scheduled run; repositories "
            "already seen in prior runs are filtered out."
        )
        lines.append("")

    time_label = now.strftime("%H:%M UTC")
    lines.append(f"## {time_label} — {len(new_items)} new")
    lines.append("")
    lines.append(f"_Search window: created on or after `{since}`._")
    lines.append("")
    lines.append("| Repository | Stars | Language | Description |")
    lines.append("| --- | ---: | --- | --- |")
    for item in new_items:
        lines.append(format_row(item))
    lines.append("")

    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    return path


def rebuild_index() -> None:
    files = sorted(TRENDS_DIR.glob("*.md"), reverse=True)
    lines = [
        "# trends-fetcher",
        "",
        "Automated log of trending GitHub repositories, deduplicated across runs.",
        "",
        "- Source: GitHub Search API (`created:>=<date> stars:>=25`, sorted by stars).",
        "- Updated by `.github/workflows/fetch-trends.yml` every 2 hours.",
        "- Each daily file contains one section per run (UTC time).",
        "- Dedup state lives in `data/seen.json`.",
        "",
        "## Daily logs",
        "",
    ]
    if not files:
        lines.append("_No runs yet._")
    else:
        for f in files:
            lines.append(f"- [{f.stem}](trends/{f.name})")

    proposal_files = sorted(PROPOSALS_DIR.glob("*.md"), reverse=True)
    lines.append("")
    lines.append("## App proposals")
    lines.append("")
    if not proposal_files:
        lines.append("_No proposal runs yet._")
    else:
        for f in proposal_files:
            lines.append(f"- [{f.stem}](proposals/{f.name})")
    lines.append("")
    README.write_text("\n".join(lines))


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN")
    now = datetime.now(timezone.utc)
    today = now.date()
    since = (today - timedelta(days=WINDOW_DAYS)).isoformat()

    try:
        seen = load_seen()
        all_items: dict[str, dict] = {}
        for language in LANGUAGES:
            for item in search_repos(since, language, token):
                all_items.setdefault(item["full_name"], item)
    except (FetchError, SeenDataError) as exc:
        # Fail loudly (non-zero exit) and write nothing, so a broken run is
        # distinguishable from "no new repositories" and cannot corrupt the
        # dedup state or emit a misleading proposals section.
        print(f"error: {exc}", file=sys.stderr)
        return 1

    seen = prune_seen(seen, today)
    new_items = [it for it in all_items.values() if it["full_name"] not in seen]
    new_items.sort(key=lambda it: it.get("stargazers_count", 0), reverse=True)
    for item in new_items:
        seen[item["full_name"]] = today.isoformat()

    proposal_path = append_proposals_section(now, new_items)
    path = append_run_section(now, since, new_items) if new_items else None
    # Always persist: this also migrates the legacy list format and applies
    # GC even on runs with no new repositories.
    save_seen(seen, today)
    rebuild_index()

    if not new_items:
        print("No new trending repositories since last run.")
    else:
        print(f"Appended {len(new_items)} new repos to {path.relative_to(ROOT)}.")
    print(f"Updated proposals in {proposal_path.relative_to(ROOT)}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
