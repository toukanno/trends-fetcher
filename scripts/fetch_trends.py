#!/usr/bin/env python3
"""Fetch trending GitHub repositories and append a deduplicated Markdown log.

Strategy: the GitHub REST API does not expose github.com/trending directly,
so we approximate it by querying repositories created within the recent window
and ranking them by stars. Repos that have already been written to a previous
daily file are skipped via ``data/seen.json``.
"""

from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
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
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
MARKDOWN_ENTITIES = str.maketrans({char: f"&#{ord(char)};" for char in r"\`*_[]<>&|~@#.:!()"})

GENRE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "ゲーム": ("game", "gaming", "unity", "unreal", "retro", "steam", "rpg"),
    "AI/エージェント": ("agent", "assistant", "llm", "ai", "rag", "mcp"),
    "開発者ツール": ("cli", "sdk", "plugin", "devtool", "developer", "tooling"),
    "データ/分析": ("data", "analytics", "pipeline", "dataset", "visualization"),
    "インフラ/バックエンド": ("api", "server", "database", "postgres", "cloud", "worker"),
}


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
    # 外部テキストを単一行に整形し、制御文字や表示方向の切替を除く。
    text = "".join(
        " " if unicodedata.category(char) in {"Cc", "Cf", "Cs"} else char
        for char in value[:limit]
    )
    return " ".join(text.split()) or None


def _normalize_repository(item: object) -> Repository | None:
    if not isinstance(item, dict):
        return None
    full_name = item.get("full_name")
    stars = item.get("stargazers_count")
    if not isinstance(full_name, str) or not REPOSITORY_NAME.fullmatch(full_name):
        return None
    name = full_name.split("/", 1)[1]
    if name in {".", ".."} or type(stars) is not int or stars < 0:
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


def _request(url: str, token: str | None) -> object:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "trends-fetcher",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    if token:
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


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
        # 部分取得を成功とせず、通知ジョブが失敗を検知できるよう呼び出し元へ返す。
        data = _request(url, token)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError(f"GitHub Search returned an invalid items list on page {page}.")
        if data.get("incomplete_results", False) is not False:
            raise ValueError("Incomplete search result")
        batch = data["items"]
        validated = [
            item for raw in batch if (item := _normalize_repository(raw)) is not None
        ]
        if len(validated) != len(batch):
            print(
                f"Skipped {len(batch) - len(validated)} invalid repositories on page {page}.",
                file=sys.stderr,
            )
        items.extend(validated)
        if len(batch) < PER_PAGE:
            break
    return items


def load_seen() -> set[str]:
    if not SEEN_FILE.exists():
        return set()
    try:
        return set(json.loads(SEEN_FILE.read_text()))
    except json.JSONDecodeError:
        return set()


def save_seen(seen: set[str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SEEN_FILE.write_text(json.dumps(sorted(seen), indent=2) + "\n")




def build_proposal(item: Repository) -> str:
    """Create a concise application proposal from repository metadata."""
    name = item["name"]
    lang = item["language"]
    desc = item["description"] or ""

    if any(k in desc.lower() for k in ("agent", "assistant", "llm", "ai")):
        focus = "AI-assisted feature or internal automation"
    elif any(k in desc.lower() for k in ("api", "sdk", "service")):
        focus = "backend integration or API product"
    elif any(k in desc.lower() for k in ("ui", "frontend", "design", "web")):
        focus = "web user experience improvement"
    elif any(k in desc.lower() for k in ("data", "analytics", "pipeline")):
        focus = "data pipeline and analytics workflow"
    else:
        focus = "rapid prototype for new app capabilities"

    lang_hint = f" with {lang.translate(MARKDOWN_ENTITIES)}" if lang else ""
    return f"Pilot `{name}` as a {focus}{lang_hint}."


def _combined_text(item: Repository) -> str:
    desc = item["description"] or ""
    name = item["name"]
    full_name = item["full_name"]
    return f"{name} {full_name} {desc}".lower()


def classify_genre(item: Repository) -> str:
    text = _combined_text(item)
    for genre, keywords in GENRE_KEYWORDS.items():
        if any(k in text for k in keywords):
            return genre
    return "その他"


def branch_suggestion(item: Repository) -> str:
    base = item["name"].lower()
    sanitized = "".join(ch if ch.isalnum() else "-" for ch in base).strip("-")
    sanitized = "-".join(part for part in sanitized.split("-") if part)
    return f"spike/{sanitized[:28] or 'repo'}"


def append_proposals_section(now: datetime, new_items: list[Repository]) -> Path:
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

    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    return path


def format_row(item: Repository) -> str:
    name = item["full_name"].translate(MARKDOWN_ENTITIES)
    url = item["html_url"]
    stars = item["stargazers_count"]
    lang = (item["language"] or "—").translate(MARKDOWN_ENTITIES)
    desc = item["description"]
    description = desc.translate(MARKDOWN_ENTITIES) if desc else "_(no description)_"
    return f"| [{name}]({url}) | {stars:,} | {lang} | {description} |"


def append_run_section(now: datetime, since: str, new_items: list[Repository]) -> Path:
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
        "- Source: GitHub Search API (`is:public created:>=<date> stars:>=25`, sorted by stars).",
        "- Drafts are collected every 2 hours. [Review and publish by PR](docs/review.md).",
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
    since = (now.date() - timedelta(days=WINDOW_DAYS)).isoformat()

    all_items: dict[str, Repository] = {}
    try:
        for language in LANGUAGES:
            for item in search_repos(since, language, token):
                all_items.setdefault(item["full_name"], item)
    except (OSError, ValueError):
        print("error: GitHub Search failed", file=sys.stderr)
        return 1

    seen = load_seen()
    new_items = [it for it in all_items.values() if it["full_name"] not in seen]
    new_items.sort(key=lambda it: it["stargazers_count"], reverse=True)

    proposal_path = append_proposals_section(now, new_items)

    if not new_items:
        print("No new trending repositories since last run.")
        rebuild_index()
        print(f"Updated proposals in {proposal_path.relative_to(ROOT)}.")
        return 0

    path = append_run_section(now, since, new_items)
    seen.update(it["full_name"] for it in new_items)
    save_seen(seen)
    rebuild_index()
    print(f"Appended {len(new_items)} new repos to {path.relative_to(ROOT)}.")
    print(f"Updated proposals in {proposal_path.relative_to(ROOT)}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
