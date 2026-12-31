#!/usr/bin/env python3
"""Fetch trending GitHub repositories and append a deduplicated Markdown log.

Strategy: the GitHub REST API does not expose github.com/trending directly,
so we approximate it by querying repositories created within the recent window
and ranking them by stars. Repos that have already been written to a previous
daily file are skipped via ``data/seen.json``.
"""

from __future__ import annotations

import functools
import html
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TypedDict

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
RESPONSE_LIMIT = 2 * 1024 * 1024

# Seen entries older than this are garbage-collected. The search window only
# covers repositories created within WINDOW_DAYS, so entries far older than
# that can never match again.
SEEN_RETENTION_DAYS = 90
# 収集窓の内側で急増しても、状態ファイルの大きさを制限する。
MAX_SEEN = 20_000
SEEN_BYTE_LIMIT = 8 * 1024 * 1024
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.{1,2}$)[A-Za-z0-9_.-]{1,100}")
MARKDOWN_ENTITIES = str.maketrans({char: f"&#{ord(char)};" for char in r"\`*_[]<>&|~@#.:!()"})


class FetchError(ValueError):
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


FOCUS_KEYWORDS = {
    "AI-assisted feature or internal automation": ("agent", "assistant", "llm", "ai", "openai", "chatgpt", "gpt"),
    "backend integration or API product": ("api", "sdk", "service"),
    "web user experience improvement": ("ui", "frontend", "design", "web"),
    "data pipeline and analytics workflow": ("data", "analytics", "pipeline"),
}
KEYWORDS = frozenset(word for group in (GENRE_KEYWORDS, FOCUS_KEYWORDS)
                     for words in group.values() for word in words)
INSTRUCTION = re.compile(
    r"\b(?:ignore|disregard|forget|override)\b.{0,60}\b(?:instructions?|prompts?|rules?|previous|prior)\b"
    r"|\b(?:system|assistant|developer|user)\s*[:>]|<\s*/?\s*(?:system|assistant|developer|user)\b"
    r"|(?:前|上|以前|これまで|すべて).{0,40}(?:命令|指示|ルール).{0,20}(?:無視|破棄|忘)"
    r"|\$\{\{", re.I,
)


class Repository(TypedDict):
    full_name: str
    name: str
    html_url: str
    stargazers_count: int
    language: str | None
    description: str | None


def _plain_text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    # 表示の整形とは別に、分析には analysis_input が抽出した固定語彙だけを使う。
    text = unicodedata.normalize("NFKC", value[:4096])
    text = " ".join(text.split())
    text = "".join(c for c in text if not unicodedata.category(c).startswith("C"))
    if INSTRUCTION.search(html.unescape(text)):
        return None
    return text[:limit].strip() or None


def _normalize_repository(item: object) -> Repository | None:
    if not isinstance(item, dict):
        return None
    # ローカルで広い権限のトークンを使っても非公開の結果を書き出さない。
    if item.get("private") is not False or item.get("visibility") != "public":
        return None
    full_name = item.get("full_name")
    stars = item.get("stargazers_count")
    if not isinstance(full_name, str) or not REPOSITORY_NAME.fullmatch(full_name):
        return None
    name = full_name.split("/", 1)[1]
    if type(stars) is not int or not 0 <= stars <= 2**31 - 1:
        return None

    # URLとリポジトリ名は検証済みの識別子から組み立てる。
    return {
        "full_name": full_name,
        "name": name,
        "html_url": f"https://github.com/{full_name}",
        "stargazers_count": stars,
        "language": _plain_text(item.get("language"), 64),
        "description": _plain_text(item.get("description"), 350),
    }


def _is_rate_limited(exc: urllib.error.HTTPError) -> bool:
    """GitHub reports rate limits as 429, or as 403 with rate-limit headers.

    A plain 403 (for example a token without access) carries neither
    Retry-After nor x-ratelimit-remaining: 0 and must not be retried.
    """
    if exc.code == 429:
        return True
    if exc.code != 403 or not exc.headers:
        return False
    return (
        exc.headers.get("Retry-After") is not None
        or exc.headers.get("x-ratelimit-remaining") == "0"
    )


def _retry_delay(attempt: int, exc: BaseException) -> float | None:
    """Backoff before the next attempt, honouring Retry-After when present.

    Returns None when the server asks for a wait longer than
    RETRY_MAX_DELAY: retrying sooner would ignore the rate limit, so the
    run fails instead and the next scheduled run tries again.
    """
    if isinstance(exc, urllib.error.HTTPError) and exc.headers:
        retry_after = exc.headers.get("Retry-After")
        if retry_after and retry_after.isascii() and retry_after.isdecimal():
            wait = float(retry_after)
            return wait if wait <= RETRY_MAX_DELAY else None
        if exc.headers.get("x-ratelimit-remaining") == "0":
            reset = exc.headers.get("x-ratelimit-reset")
            if reset and reset.isascii() and reset.isdecimal():
                wait = float(reset) - time.time()
                if wait > RETRY_MAX_DELAY:
                    return None
                if wait > 0:
                    return wait
    return min(RETRY_BASE_DELAY * (2**attempt), RETRY_MAX_DELAY)


def _request(url: str, token: str | None, sleep=time.sleep) -> object:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "trends-fetcher",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    if token:
        # リダイレクト先に認証ヘッダーを引き継がない。
        req.add_unredirected_header("Authorization", f"Bearer {token}")

    last_exc: BaseException | None = None
    for attempt in range(REQUEST_ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = resp.read(RESPONSE_LIMIT + 1)
                if len(payload) > RESPONSE_LIMIT:
                    raise FetchError("Search response too large")
                return json.loads(payload)
        except urllib.error.HTTPError as exc:
            # Rate limits (429, or 403 with rate-limit headers) and 5xx
            # are transient; other 4xx will not succeed on retry.
            if not _is_rate_limited(exc) and exc.code < 500:
                raise FetchError(f"GitHub API request failed: HTTP {exc.code} for {url}") from exc
            last_exc = exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_exc = exc
        if attempt < REQUEST_ATTEMPTS - 1:
            delay = _retry_delay(attempt, last_exc)
            if delay is None:
                raise FetchError(
                    "GitHub API rate limit wait exceeds "
                    f"{RETRY_MAX_DELAY:.0f}s; not retrying early"
                ) from last_exc
            print(
                f"request failed ({type(last_exc).__name__}); retrying in {delay:.0f}s "
                f"(attempt {attempt + 2}/{REQUEST_ATTEMPTS})",
                file=sys.stderr,
            )
            sleep(delay)
    raise FetchError(
        f"GitHub API request failed after {REQUEST_ATTEMPTS} attempts ({type(last_exc).__name__})"
    ) from last_exc


def search_repos(since: str, language: str | None, token: str | None) -> list[Repository]:
    q_parts = ["is:public", f"created:>={since}", f"stars:>={MIN_STARS}"]
    if language:
        q_parts.append(f"language:{language}")
    query = " ".join(q_parts)

    items: list[Repository] = []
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
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise FetchError(f"GitHub Search returned an invalid items list on page {page}.")
        batch = data["items"]
        if data.get("incomplete_results", False) is not False or len(batch) > PER_PAGE:
            raise FetchError("Incomplete or invalid search result")
        validated = [
            item for raw in batch if (item := _normalize_repository(raw)) is not None
        ]
        if len(validated) != len(batch):
            print(
                f"Skipped {len(batch) - len(validated)} invalid repositories on page {page}.",
                file=sys.stderr,
            )
        if batch and not validated:
            raise FetchError("No valid public results in non-empty search page")
        items.extend(validated)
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
        # 旧形式の移行は許可しつつ、想定外に大きなファイルを読み込まない。
        with SEEN_FILE.open("rb") as source:
            payload = source.read(SEEN_BYTE_LIMIT + 1)
        if len(payload) > SEEN_BYTE_LIMIT:
            raise SeenDataError("seen.json exceeds the migration limit")
        raw = json.loads(payload.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise SeenDataError(f"{SEEN_FILE} is corrupt: {exc}") from exc

    if isinstance(raw, list):  # legacy format: ["owner/repo", ...]
        if not all(isinstance(name, str) and REPOSITORY_NAME.fullmatch(name) for name in raw):
            raise SeenDataError(f"{SEEN_FILE}: invalid legacy entry")
        return {name: None for name in raw}
    if isinstance(raw, dict):  # current format: {"owner/repo": "YYYY-MM-DD"}
        seen: dict[str, str | None] = {}
        for name, first_seen in raw.items():
            if not REPOSITORY_NAME.fullmatch(name) or not isinstance(first_seen, str):
                raise SeenDataError(f"{SEEN_FILE}: entries must map names to date strings")
            try:
                if date.fromisoformat(first_seen).isoformat() != first_seen:
                    raise ValueError("non-canonical date")
            except ValueError as exc:
                raise SeenDataError(f"{SEEN_FILE}: invalid first-seen date") from exc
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
    """旧形式は移行日に初出扱いとし、同日は今回の新規分を優先する。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    recent = sorted(seen, key=lambda name: seen[name] or today.isoformat())[-MAX_SEEN:]
    payload = {name: (seen[name] or today.isoformat()) for name in sorted(recent)}
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    with tempfile.TemporaryDirectory(dir=DATA_DIR) as folder:
        staged = Path(folder) / "seen.json"
        staged.write_text(text, encoding="utf-8")
        os.replace(staged, SEEN_FILE)


@functools.lru_cache(maxsize=128)
def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    # Word-boundary match: the keyword must not be glued to other letters or
    # digits, so "ai" does not match "available" and "api" does not match
    # "rapid". Hyphens/underscores/slashes count as boundaries ("ai-agent",
    # "ai_agent"), and a plural "s"/"es" suffix is allowed ("agents").
    return re.compile(rf"(?<![a-z0-9]){re.escape(keyword)}(?:e?s)?(?![a-z0-9])")


def analysis_input(item: Repository) -> dict[str, list[str]]:
    """分析には固定語彙の配列のみを渡す。外部由来の自由文や URL は渡さない。"""
    def extract(text: str) -> list[str]:
        lowered = text.lower()
        return sorted(k for k in KEYWORDS if _keyword_pattern(k).search(lowered))

    return {
        "name_keywords": extract(item["full_name"]),
        "description_keywords": extract(item.get("description") or ""),
    }


def build_proposal(item: Repository) -> str:
    """Create a concise application proposal from repository metadata."""
    name = item["name"]
    lang = item["language"]
    words = analysis_input(item)["description_keywords"]
    focus = next(
        (label for label, group in FOCUS_KEYWORDS.items() if not set(group).isdisjoint(words)),
        "rapid prototype for new app capabilities",
    )

    lang_hint = f" with {lang.translate(MARKDOWN_ENTITIES)}" if lang else ""
    return f"Pilot `{name}` as a {focus}{lang_hint}."


def classify_genre(item: Repository) -> str:
    features = analysis_input(item)
    words = set(features["name_keywords"] + features["description_keywords"])
    for genre, keywords in GENRE_KEYWORDS.items():
        if not words.isdisjoint(keywords):
            return genre
    return "その他"


def branch_suggestion(item: Repository) -> str:
    base = item["name"].lower()
    sanitized = "".join(ch if ch.isalnum() else "-" for ch in base).strip("-")
    sanitized = "-".join(part for part in sanitized.split("-") if part)
    return f"spike/{sanitized[:28] or 'repo'}"


def proposal_section(now: datetime, new_items: list[Repository]) -> str:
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
        by_genre: dict[str, list[Repository]] = {}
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
                repo = item["full_name"].translate(MARKDOWN_ENTITIES)
                url = item["html_url"]
                proposal = build_proposal(item)
                branch = branch_suggestion(item)
                lines.append(f"- **[{repo}]({url})**: {proposal} 推奨検証ブランチ: `{branch}`。")
            lines.append("")

        ts_items = [item for item in new_items if item["language"] == TYPE_SCRIPT]
        if ts_items:
            lines.append(f"### TypeScript注目枠 ({len(ts_items)})")
            lines.append("")
            for item in ts_items[:10]:
                repo = item["full_name"].translate(MARKDOWN_ENTITIES)
                url = item["html_url"]
                stars = item["stargazers_count"]
                branch = branch_suggestion(item)
                lines.append(f"- **[{repo}]({url})** / ⭐ {stars:,} / branch `{branch}`")
    lines.append("")

    return "\n".join(lines)


def format_row(item: Repository) -> str:
    name = item["full_name"].translate(MARKDOWN_ENTITIES)
    url = item["html_url"]
    stars = item["stargazers_count"]
    lang = (item["language"] or "—").translate(MARKDOWN_ENTITIES)
    desc = item["description"]
    description = desc.translate(MARKDOWN_ENTITIES) if desc else "_(no description)_"
    return f"| [{name}]({url}) | {stars:,} | {lang} | {description} |"


def run_section(now: datetime, since: str, new_items: list[Repository]) -> str:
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

    return "\n".join(lines)


def index_text(additions: dict[Path, str]) -> str:
    def files_in(directory: Path) -> list[Path]:
        pending = {path for path in additions if path.parent == directory}
        return sorted(pending.union(directory.glob("*.md")), reverse=True)

    files = files_in(TRENDS_DIR)
    lines = [
        "# trends-fetcher",
        "",
        "Automated log of trending GitHub repositories, deduplicated across runs.",
        "",
        "- Source: GitHub Search API (`is:public created:>=<date> stars:>=25`, sorted by stars).",
        "- Drafts are collected every 2 hours. [Review and publish by PR](docs/review.md).",
        "- Each daily file contains one section per run (UTC time).",
        "- Dedup state lives in `data/seen.json` (90 days, up to 20,000 entries).",
        "",
        "## Daily logs",
        "",
    ]
    if not files:
        lines.append("_No runs yet._")
    else:
        for f in files:
            lines.append(f"- [{f.stem}](trends/{f.name})")

    proposal_files = files_in(PROPOSALS_DIR)
    lines.append("")
    lines.append("## App proposals")
    lines.append("")
    if not proposal_files:
        lines.append("_No proposal runs yet._")
    else:
        for f in proposal_files:
            lines.append(f"- [{f.stem}](proposals/{f.name})")
    lines.append("")
    return "\n".join(lines)


def publish(additions: dict[Path, str], seen: dict[str, str | None], today: date) -> None:
    """出力を先に組み立て、既読保存までに失敗したら日報・提案・目次を戻す。"""
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        temp = Path(folder)
        staged: dict[Path, Path] = {}
        originals: dict[Path, Path] = {}
        for target, text in {**additions, README: index_text(additions)}.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            path = temp / str(len(staged))
            if target.exists():
                backup = path.with_suffix(".original")
                shutil.copy2(target, backup)
                originals[target] = backup
                if target != README:
                    shutil.copy2(backup, path)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(text)
            staged[target] = path

        published: list[Path] = []
        try:
            for target, path in staged.items():
                os.replace(path, target)
                published.append(target)
            save_seen(seen, today)
        except BaseException:
            for target in reversed(published):
                if target in originals:
                    os.replace(originals[target], target)
                else:
                    target.unlink(missing_ok=True)
            raise


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN")
    now = datetime.now(timezone.utc)
    today = now.date()
    since = (today - timedelta(days=WINDOW_DAYS)).isoformat()

    try:
        seen = load_seen()
        all_items: dict[str, Repository] = {}
        for language in LANGUAGES:
            for item in search_repos(since, language, token):
                all_items.setdefault(item["full_name"], item)
    except (FetchError, SeenDataError, OSError) as exc:
        # Fail loudly (non-zero exit) and write nothing, so a broken run is
        # distinguishable from "no new repositories" and cannot corrupt the
        # dedup state or emit a misleading proposals section.
        print(f"error: {exc}", file=sys.stderr)
        return 1

    seen = prune_seen(seen, today)
    new_items = [it for it in all_items.values() if it["full_name"] not in seen]
    new_items.sort(key=lambda it: it["stargazers_count"], reverse=True)
    for item in new_items:
        seen[item["full_name"]] = today.isoformat()

    proposal_path = PROPOSALS_DIR / f"{today}.md"
    path = TRENDS_DIR / f"{today}.md"
    additions = {proposal_path: proposal_section(now, new_items)}
    if new_items:
        additions[path] = run_section(now, since, new_items)
    try:
        publish(additions, seen, today)
    except OSError:
        print("error: failed to save trend reports", file=sys.stderr)
        return 1

    if not new_items:
        print("No new trending repositories since last run.")
    else:
        print(f"Appended {len(new_items)} new repos to {path.relative_to(ROOT)}.")
    print(f"Updated proposals in {proposal_path.relative_to(ROOT)}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
