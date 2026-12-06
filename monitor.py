#!/usr/bin/env python3
"""War Thunder 公式ニュース（日本語DMM版・英語版）の新着記事を Discord に通知する。

v3 の仕様
- 通知するのは新着記事だけ（記事更新の通知はしない）。
- 記事の同一性は URL 文字列ではなく「記事番号」で判定する。
  http/https・末尾スラッシュ・クエリ・英語版スラッグの違いがあっても同じ記事として扱う。
- 記事ページを取得するのは新着記事だけ（既知の記事は一覧で番号を確認するのみ）。
- 新着記事のページ取得に失敗したら、その記事だけ次回の実行で再試行する。
- 初回（state.json なし）は既存記事を記録するだけで通知しない。
  全件通知したい場合は環境変数 NOTIFY_ON_FIRST_RUN=1。
- v2 の state.json は自動で移行する（移行時に再通知はしない）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

STATE_FILE = Path("state.json")
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

TIMEOUT = 25
DELAY_SECONDS = 0.5
STATE_VERSION = 3

FALLBACK_TITLE = "新しい記事を検出しました"

# 初回（state.json なし／未知の形式）に既存記事を全件通知するか
NOTIFY_ON_FIRST_RUN = os.environ.get("NOTIFY_ON_FIRST_RUN", "").strip() == "1"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; WarThunderNewsMonitor/3.0)",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

SITES = [
    {
        "key": "dmm",
        "name": "War Thunder 日本語公式 (DMM)",
        "language": "日本語",
        "flag": "🇯🇵",
        "url": "https://warthunder.dmm.com/news",
        "host": "warthunder.dmm.com",
        # グループ1 = 記事番号
        "article_pattern": re.compile(r"^/news/detail/(\d+)/?$"),
    },
    {
        "key": "en",
        "name": "War Thunder English Official",
        "language": "ENGLISH",
        "flag": "🇺🇸",
        "url": "https://warthunder.com/en/news",
        "host": "warthunder.com",
        "article_pattern": re.compile(r"^/en/news/(\d+)-[^/]+/?$"),
    },
]

# ページの <title> などに付くサイト名の接尾辞（表示の前に取り除く）
TITLE_SUFFIXES = [
    re.compile(r"\s+[-|｜]\s+News\s+[-|｜]\s+War Thunder\s*$", re.IGNORECASE),
]

MONTHS = (
    "January|February|March|April|May|June|July|"
    "August|September|October|November|December"
)

DATE_PATTERNS = [
    re.compile(r"20\d{2}-\d{1,2}-\d{1,2}(?:\s+\d{1,2}:\d{2})?"),
    re.compile(r"20\d{2}[./]\d{1,2}[./]\d{1,2}(?:\s+\d{1,2}:\d{2})?"),
    re.compile(r"20\d{2}年\s?\d{1,2}月\s?\d{1,2}日"),
    re.compile(rf"\b\d{{1,2}}\s+(?:{MONTHS})\s+20\d{{2}}\b"),
]

session = requests.Session()
session.headers.update(HEADERS)


# ---------------------------------------------------------------- 文字列処理

def clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def valid_title(value: str) -> str:
    value = clean_text(value)

    if 4 <= len(value) <= 250:
        return value

    return ""


def strip_title_suffix(title: str) -> str:
    for pattern in TITLE_SUFFIXES:
        title = pattern.sub("", title)

    return title.strip()


# ---------------------------------------------------------------- URL / ID

def parse_article_url(url: str, site: dict) -> tuple[str, int] | None:
    """記事URLなら (正規化URL, 記事番号) を返す。"""
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        return None

    host = parsed.netloc.lower().split(":")[0]

    if host != site["host"]:
        return None

    match = site["article_pattern"].fullmatch(parsed.path)

    if not match:
        return None

    canonical = f"https://{host}{parsed.path}".rstrip("/")

    return canonical, int(match.group(1))


def make_id(site: dict, number: int) -> str:
    return f"{site['key']}:{number}"


# ---------------------------------------------------------------- 取得

def get_page(url: str) -> BeautifulSoup:
    response = session.get(url, timeout=TIMEOUT)
    response.raise_for_status()

    # サーバーが文字コードを宣言していればそれに従う。
    # apparent_encoding（推測）は内容によって結果が揺れることがあるので使わない。
    content_type = response.headers.get("Content-Type", "").lower()

    if "charset=" not in content_type:
        response.encoding = "utf-8"

    return BeautifulSoup(response.text, "html.parser")


def extract_listing_title(anchor) -> str:
    """一覧ページのリンクからタイトルを推定（記事ページからタイトルが取れないときの予備）。"""
    title = valid_title(anchor.get_text(" ", strip=True))

    if title:
        return title

    parent = anchor

    for _ in range(3):
        if parent.parent is None:
            break

        parent = parent.parent
        heading = parent.find(["h1", "h2", "h3", "h4"])

        if heading:
            title = valid_title(heading.get_text(" ", strip=True))

            if title:
                return title

    return ""


def extract_listing(site: dict) -> list[dict]:
    soup = get_page(site["url"])
    found: dict[str, dict] = {}

    for anchor in soup.select("a[href]"):
        href = urljoin(site["url"], anchor.get("href", "").strip())
        parsed = parse_article_url(href, site)

        if not parsed:
            continue

        url, number = parsed
        item_id = make_id(site, number)

        # 同じ記事番号は1件にまとめる（スライドショーと一覧の重複など）
        if item_id in found:
            if not found[item_id]["listing_title"]:
                found[item_id]["listing_title"] = extract_listing_title(anchor)
            continue

        found[item_id] = {
            "id": item_id,
            "num": number,
            "url": url,
            "listing_title": extract_listing_title(anchor),
        }

    if not found:
        raise RuntimeError(
            "記事が0件でした。取得失敗またはHTML構造の変更の可能性があります。"
        )

    # 記事番号順（古い→新しい）に並べる。通知もこの順になる
    return sorted(found.values(), key=lambda item: item["num"])


def extract_page_title(soup: BeautifulSoup) -> str:
    candidates = []

    heading = soup.find("h1")

    if heading:
        candidates.append(heading.get_text(" ", strip=True))

    og_title = soup.find("meta", property="og:title")

    if og_title:
        candidates.append(og_title.get("content", ""))

    twitter_title = soup.find("meta", attrs={"name": "twitter:title"})

    if twitter_title:
        candidates.append(twitter_title.get("content", ""))

    title_tag = soup.find("title")

    if title_tag:
        candidates.append(title_tag.get_text(" ", strip=True))

    for candidate in candidates:
        title = valid_title(strip_title_suffix(clean_text(candidate)))

        if title:
            return title

    return ""


def _search_date(text: str) -> str:
    for pattern in DATE_PATTERNS:
        match = pattern.search(text)

        if match:
            return match.group(0)

    return ""


def extract_date(soup: BeautifulSoup) -> str:
    time_tag = soup.find("time")

    if time_tag:
        value = clean_text(
            time_tag.get("datetime") or time_tag.get_text(" ", strip=True)
        )

        if value:
            return value[:80]

    published = soup.find("meta", property="article:published_time")

    if published and published.get("content"):
        return clean_text(published["content"])[:80]

    # タイトル(h1)の直後を優先して探す（ページ全体だと別の日付を拾いやすい）
    heading = soup.find("h1")

    if heading:
        near = [
            text for text in heading.find_all_next(string=True, limit=60)
            if text.parent is None
            or text.parent.name not in ("script", "style")
        ]
        date = _search_date(clean_text(" ".join(near)))

        if date:
            return date

    return _search_date(clean_text(soup.get_text(" ", strip=True)))


def build_record(site: dict, item: dict, soup: BeautifulSoup | None) -> dict:
    title = ""
    date = ""

    if soup is not None:
        title = extract_page_title(soup)
        date = extract_date(soup)

    if not title:
        title = valid_title(item.get("listing_title", "")) or FALLBACK_TITLE

    return {
        "id": item["id"],
        "num": item["num"],
        "url": item["url"],
        "title": title,
        "date": date,
        "site": site["name"],
        "language": site["language"],
        "first_seen": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------- 状態ファイル

def site_for_url(url: str) -> tuple[dict, str, int] | None:
    for site in SITES:
        parsed = parse_article_url(url, site)

        if parsed:
            return site, parsed[0], parsed[1]

    return None


def migrate_v2(items: dict) -> dict:
    """v2（URLのSHA-256がキー）→ v3（記事番号がキー）。再通知はしない。"""
    migrated = {}

    for old in items.values():
        resolved = site_for_url(old.get("url", ""))

        if not resolved:
            print(f"WARNING: 移行できない項目をスキップ: {old.get('url')}")
            continue

        site, url, number = resolved
        item_id = make_id(site, number)

        migrated[item_id] = {
            "id": item_id,
            "num": number,
            "url": url,
            "title": strip_title_suffix(clean_text(old.get("title", ""))),
            "date": old.get("date", ""),
            "site": site["name"],
            "language": site["language"],
            "first_seen": None,
        }

    return migrated


def load_state() -> tuple[dict, bool]:
    """(items, is_first_run) を返す。"""
    if not STATE_FILE.exists():
        print("初回実行：状態ファイルがありません。")
        return {}, True

    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise RuntimeError(f"state.jsonを読み込めません: {exc}") from exc

    if isinstance(data, dict) and isinstance(data.get("items"), dict):
        if data.get("version") == STATE_VERSION:
            return data["items"], False

        if data.get("version") == 2:
            items = migrate_v2(data["items"])
            print(f"state.json を v2 から v3 に移行しました（{len(items)}件、再通知なし）。")
            return items, False

    print("未知の形式の state.json を検出。初回実行として扱います。")

    return {}, True


def save_state(items: dict) -> None:
    data = {
        "version": STATE_VERSION,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "items": items,
    }

    temp_file = STATE_FILE.with_suffix(".tmp")
    temp_file.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_file.replace(STATE_FILE)


# ---------------------------------------------------------------- Discord

def post_to_discord(site: dict, record: dict) -> None:
    if not WEBHOOK:
        raise RuntimeError("DISCORD_WEBHOOK_URLが設定されていません。")

    title = valid_title(record.get("title", "")) or FALLBACK_TITLE

    lines = [f"サイト：{record['site']}"]

    if record.get("date"):
        lines.append(f"公開日時：{record['date']}")

    lines.append(f"[公式記事を開く]({record['url']})")

    payload = {
        "username": "War Thunder News Monitor",
        "allowed_mentions": {"parse": []},
        "embeds": [{
            "title": f"{site['flag']} [新着記事] {title}"[:256],
            "url": record["url"],
            "description": "\n".join(lines)[:4000],
            "color": 0x2ECC71,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }],
    }

    # Discordのレート制限に対応
    for _ in range(4):
        response = session.post(WEBHOOK, json=payload, timeout=TIMEOUT)

        if response.status_code in (200, 204):
            return

        if response.status_code == 429:
            try:
                wait = float(response.json().get("retry_after", 2))
            except (ValueError, TypeError):
                wait = 2

            print(f"Discord rate limit: {wait}秒待機")
            time.sleep(wait + 1)
            continue

        raise RuntimeError(
            f"Discord送信失敗: HTTP {response.status_code}: {response.text[:300]}"
        )

    raise RuntimeError("Discordのレート制限を複数回受けました。")


# ---------------------------------------------------------------- メイン

def process_site(site: dict, state: dict, is_first_run: bool, totals: dict) -> None:
    print(f"\n取得開始：{site['name']}")

    listing = extract_listing(site)
    new_items = [item for item in listing if item["id"] not in state]

    print(f"記事一覧から {len(listing)} 件を検出（未登録 {len(new_items)} 件）")
    totals["known"] += len(listing) - len(new_items)

    for item in new_items:
        if is_first_run and not NOTIFY_ON_FIRST_RUN:
            # 初回は記事ページを取りに行かず、一覧の情報だけで記録する
            state[item["id"]] = build_record(site, item, None)
            totals["recorded"] += 1
            continue

        print(f"  新着記事を確認: {item['url']}")

        try:
            soup = get_page(item["url"])
        except Exception as exc:
            print(f"  WARNING: 記事ページ取得失敗（次回再試行）: {exc}", file=sys.stderr)
            totals["failed"] += 1
            continue
        finally:
            time.sleep(DELAY_SECONDS)

        record = build_record(site, item, soup)

        try:
            post_to_discord(site, record)
        except Exception as exc:
            # 失敗した記事は未通知のまま残し、次回再送する
            print(f"  通知失敗: {record['title']} : {exc}", file=sys.stderr)
            continue

        print(f"  通知成功: {record['title']}")
        state[item["id"]] = record
        save_state(state)
        totals["new"] += 1
        time.sleep(1)

    print(f"取得完了：{site['name']}")


def main() -> None:
    if not WEBHOOK:
        raise RuntimeError("DISCORD_WEBHOOK_URLが設定されていません。")

    state, is_first_run = load_state()

    totals = {"new": 0, "known": 0, "recorded": 0, "failed": 0}

    for site in SITES:
        try:
            process_site(site, state, is_first_run, totals)
        except Exception as exc:
            # 一覧の取得に失敗したサイトの状態は変更しない
            print(f"ERROR: {site['name']}: {exc}", file=sys.stderr)
            continue

        save_state(state)

    print("\n========== 実行結果 ==========")
    print(f"新着通知：{totals['new']}件")
    print(f"既知の記事：{totals['known']}件")
    print(f"記録のみ（初回）：{totals['recorded']}件")
    print(f"記事ページ取得失敗：{totals['failed']}件")
    print("==============================")
    print("監視処理終了")


if __name__ == "__main__":
    main()
