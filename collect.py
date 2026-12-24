#!/usr/bin/env python3
"""dev-news-bot: 개발 소식 수집기.

sources.yaml 의 소스에서 글(제목·링크·날짜·태그)을 수집하고,
keywords.yaml 로 분류한 뒤, seen.json 으로 중복을 거르고,
news/YYYY/MM/YYYY-MM-DD.md 에 저장한다.

    python collect.py            # 수집 + 저장 (./news, ./seen.json)
    python collect.py --dry-run  # 저장하지 않고 결과만 출력
    python collect.py --news-dir DIR --seen FILE --added-file FILE   # GitHub Actions 에서 사용
"""
from __future__ import annotations

import argparse
import html
import io
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml

ROOT = Path(__file__).resolve().parent
SOURCES_FILE = ROOT / "sources.yaml"
KEYWORDS_FILE = ROOT / "keywords.yaml"
SEEN_FILE = ROOT / "seen.json"
NEWS_DIR = ROOT / "news"
KST = ZoneInfo("Asia/Seoul")
SEEN_RETENTION_DAYS = 30

ETC = "etc"  # 키워드 불일치 + keep_unmatched 소스용 카테고리
SECTIONS: list[tuple[str, str]] = [  # md 에 나오는 순서
    ("frontend", "🎨 프론트엔드"),
    ("backend", "🛠 백엔드"),
    ("ai", "🤖 AI"),
    (ETC, "📌 기타 (기업 기술 블로그)"),
]


# ---------------------------------------------------------------------------
# 데이터 모델
# ---------------------------------------------------------------------------
@dataclass
class Item:
    source: str
    title: str
    url: str
    published: datetime | None = None  # 없으면 수집일로 표시
    tags: list[str] = field(default_factory=list)
    author: str = ""
    score: int | None = None  # HN points, DEV.to reactions
    norm_url: str = ""
    category: str = ""

    def date_label(self, today: datetime) -> str:
        if self.published is None:
            return f"{today.astimezone(KST):%Y-%m-%d} (수집일)"
        return f"{self.published.astimezone(KST):%Y-%m-%d}"


class SourceError(Exception):
    """소스 하나를 수집하다 실패했을 때."""


# ---------------------------------------------------------------------------
# 유틸
# ---------------------------------------------------------------------------
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def clean_title(raw: str | None) -> str:
    """제목의 HTML 엔티티/태그/공백을 정리한다."""
    if not raw:
        return ""
    text = html.unescape(_TAG_RE.sub(" ", html.unescape(raw)))
    return _WS_RE.sub(" ", text).strip()


def struct_to_dt(t: time.struct_time | None) -> datetime | None:
    """feedparser 의 *_parsed (UTC struct_time) → aware datetime."""
    if not t:
        return None
    try:
        return datetime(*t[:6], tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def request_timeout(settings: dict) -> tuple[float, float]:
    """(접속, 읽기) 타임아웃.

    접속 타임아웃은 IP 하나당 적용된다. tech.kakao.com 처럼 IP 가 여럿인 호스트가
    응답하지 않으면 IP 수만큼 곱해지므로, 읽기 타임아웃과 따로 짧게 잡는다.
    """
    return float(settings["connect_timeout"]), float(settings["timeout"])


def make_session(settings: dict) -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = settings["user_agent"]
    return s


def http_get(
    session: requests.Session, url: str, timeout: float | tuple[float, float], retries: int = 1, **kwargs
) -> requests.Response:
    """GET + 상태 코드 검사. 429/5xx 는 retries 만큼 잠깐 기다렸다 재시도."""
    for attempt in range(retries + 1):
        try:
            resp = session.get(url, timeout=timeout, **kwargs)
        except requests.RequestException as e:
            if attempt < retries:
                time.sleep(2)
                continue
            raise SourceError(f"HTTP 요청 실패: {e}") from e
        if resp.status_code == 429 or resp.status_code >= 500:
            if attempt < retries:
                wait = resp.headers.get("Retry-After", "")
                time.sleep(min(int(wait), 30) if wait.isdigit() else 3)
                continue
        try:
            resp.raise_for_status()
        except requests.HTTPError as e:
            raise SourceError(f"HTTP {resp.status_code}: {url}") from e
        return resp
    raise SourceError(f"HTTP 요청 실패: {url}")  # pragma: no cover


_TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "igshid", "yclid",
    "mc_cid", "mc_eid", "_hsenc", "_hsmi", "ref_src", "spm",
}


def normalize_url(url: str) -> str:
    """중복 판정용 URL 정규화.

    - 스킴·호스트 소문자
    - utm_* 등 추적용 쿼리 제거 (나머지 쿼리는 정렬해서 유지: HN item?id= 등)
    - fragment 제거, 경로 끝 슬래시 제거
    """
    url = url.strip()
    try:
        p = urlparse(url)
    except ValueError:
        return url
    if not p.scheme or not p.netloc:
        return url
    query = [
        (k, v)
        for k, v in parse_qsl(p.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    path = p.path.rstrip("/")
    return urlunparse((p.scheme.lower(), p.netloc.lower(), path, p.params, urlencode(sorted(query)), ""))


def velog_author(url: str) -> str:
    """https://velog.io/@username/slug → username"""
    for part in urlparse(url).path.split("/"):
        if part.startswith("@"):
            return part[1:]
    return ""


# ---------------------------------------------------------------------------
# 키워드
# ---------------------------------------------------------------------------
_ASCII_KW = re.compile(r"[a-z0-9.+#\- ]+")


def compile_keyword(kw: str) -> str:
    """영문 키워드는 단어 경계로, 한글 키워드는 부분 문자열로 매칭하는 패턴."""
    kw = kw.strip().lower()
    if _ASCII_KW.fullmatch(kw):
        return r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])"
    return re.escape(kw)


class Classifier:
    """keywords.yaml 기반 키워드 분류기."""

    def __init__(self, cfg: dict):
        categories = cfg.get("categories") or {}
        self.priority: list[str] = cfg.get("priority") or list(categories)
        self.keywords: dict[str, list[str]] = {
            c: [str(k) for k in (categories.get(c) or []) if str(k).strip()] for c in self.priority
        }
        self._rx: dict[str, re.Pattern] = {
            c: re.compile("|".join(compile_keyword(k) for k in kws), re.I)
            for c, kws in self.keywords.items()
            if kws
        }

    def classify(self, item: Item) -> str | None:
        """제목 + 태그만 보고 판정. 일치 없으면 None."""
        text = " ".join([item.title, *item.tags])
        for cat in self.priority:
            rx = self._rx.get(cat)
            if rx and rx.search(text):
                return cat
        return None

    def search_terms(self) -> list[str]:
        """HN 검색용: 영문 키워드만, 중복 제거, 순서 유지."""
        seen, out = set(), []
        for kws in self.keywords.values():
            for k in kws:
                k = k.strip().lower()
                if _ASCII_KW.fullmatch(k) and k not in seen:
                    seen.add(k)
                    out.append(k)
        return out


# ---------------------------------------------------------------------------
# 소스별 수집기
# ---------------------------------------------------------------------------
Fetcher = Callable[[dict, dict, requests.Session, Classifier], list[Item]]


def fetch_rss(src: dict, settings: dict, session: requests.Session, clf: Classifier) -> list[Item]:
    resp = http_get(session, src["url"], request_timeout(settings), retries=int(src.get("retries", 1)))
    feed = feedparser.parse(
        io.BytesIO(resp.content),
        response_headers={
            "content-type": resp.headers.get("Content-Type", ""),
            "content-location": src["url"],
        },
    )
    if not feed.entries:
        reason = feed.get("bozo_exception") or "entry 없음"
        raise SourceError(f"피드 파싱 실패: {reason}")

    items: list[Item] = []
    for e in feed.entries:
        try:
            title = clean_title(e.get("title"))
            link = (e.get("link") or "").strip()
            if not title or not link:
                continue
            published = struct_to_dt(e.get("published_parsed") or e.get("updated_parsed"))
            tags = [t.get("term", "") for t in (e.get("tags") or []) if t.get("term")]
            author = e.get("author") or (velog_author(link) if "velog.io" in link else "")
            items.append(Item(src["name"], title, link, published, tags, author))
        except Exception as ex:  # 한 글의 파싱 문제로 소스 전체를 버리지 않는다
            print(f"  [{src['name']}] 항목 건너뜀: {ex}", file=sys.stderr)

    if not items:
        raise SourceError("entry 는 있으나 제목/링크를 읽을 수 없음 (피드 형식 변경 가능성)")
    return items


def fetch_hn_algolia(src: dict, settings: dict, session: requests.Session, clf: Classifier) -> list[Item]:
    since = int(time.time()) - int(src.get("within_hours", 48)) * 3600
    min_points = int(src.get("min_points", 100))
    terms = src.get("keywords") or clf.search_terms()
    by_id: dict[str, Item] = {}
    errors = []
    for kw in terms:
        params = {
            "query": kw,
            "tags": "story",
            "numericFilters": f"points>={min_points},created_at_i>{since}",
            "hitsPerPage": src.get("hits_per_keyword", 20),
        }
        try:
            data = http_get(session, src["url"], request_timeout(settings), params=params).json()
        except (SourceError, ValueError) as e:
            errors.append(f"{kw}: {e}")
            continue
        for h in data.get("hits", []):
            oid = str(h.get("objectID") or "")
            if not oid or oid in by_id or not h.get("title"):
                continue
            created = h.get("created_at_i")
            by_id[oid] = Item(
                source=src["name"],
                title=clean_title(h["title"]),
                url=h.get("url") or f"https://news.ycombinator.com/item?id={oid}",
                published=datetime.fromtimestamp(created, tz=timezone.utc) if created else parse_iso(h.get("created_at")),
                author=h.get("author") or "",
                score=h.get("points"),
            )
    if errors and len(errors) == len(terms):
        raise SourceError("모든 키워드 검색 실패: " + "; ".join(errors[:3]))
    for e in errors:
        print(f"  [{src['name']}] 키워드 검색 실패 {e}", file=sys.stderr)
    return sorted(by_id.values(), key=lambda it: it.score or 0, reverse=True)


def fetch_devto(src: dict, settings: dict, session: requests.Session, clf: Classifier) -> list[Item]:
    min_reactions = int(src.get("min_reactions", 0))
    delay = float(src.get("request_delay", 1.0))
    tags = src.get("tags", [])
    by_id: dict[int, Item] = {}
    errors = []
    for i, tag in enumerate(tags):
        if i:
            time.sleep(delay)
        params = {"tag": tag, "top": src.get("top_days", 1), "per_page": src.get("per_page", 30)}
        try:
            data = http_get(session, src["url"], request_timeout(settings), retries=2, params=params).json()
        except (SourceError, ValueError) as e:
            errors.append(f"{tag}: {e}")
            continue
        if not isinstance(data, list):
            errors.append(f"{tag}: 예상치 못한 응답 형식")
            continue
        for a in data:
            aid = a.get("id")
            reactions = a.get("public_reactions_count") or 0
            if aid is None or aid in by_id or reactions < min_reactions:
                continue
            tag_list = a.get("tag_list") or []
            if isinstance(tag_list, str):
                tag_list = [t.strip() for t in tag_list.split(",") if t.strip()]
            by_id[aid] = Item(
                source=src["name"],
                title=clean_title(a.get("title")),
                url=a.get("url") or "",
                published=parse_iso(a.get("published_at")),
                tags=tag_list,
                author=(a.get("user") or {}).get("username", ""),
                score=reactions,
            )
    if errors and len(errors) == len(tags):
        raise SourceError("모든 태그 요청 실패: " + "; ".join(errors[:3]))
    for e in errors:
        print(f"  [{src['name']}] 태그 요청 실패 {e}", file=sys.stderr)
    items = [it for it in by_id.values() if it.title and it.url]
    return sorted(items, key=lambda it: it.score or 0, reverse=True)


_VELOG_TRENDING_QUERY = """
query Trending($input: TrendingPostsInput!) {
  trendingPosts(input: $input) { title url_slug released_at likes tags user { username } }
}
"""


def fetch_velog_graphql(src: dict, settings: dict, session: requests.Session, clf: Classifier) -> list[Item]:
    """velog 트렌딩 글 (GraphQL). 최신 글 RSS 보다 스팸이 적다. 트렌딩 순서를 유지한다."""
    payload = {
        "query": _VELOG_TRENDING_QUERY,
        "variables": {
            "input": {"limit": int(src.get("limit", 20)), "offset": 0, "timeframe": src.get("timeframe", "day")}
        },
    }
    try:
        resp = session.post(src["url"], json=payload, timeout=request_timeout(settings))
    except requests.RequestException as e:
        raise SourceError(f"HTTP 요청 실패: {e}") from e
    if resp.status_code != 200:
        raise SourceError(f"HTTP {resp.status_code}: {src['url']}")
    try:
        data = resp.json()
    except ValueError as e:
        raise SourceError("JSON 이 아닌 응답") from e
    if data.get("errors"):
        raise SourceError(f"GraphQL 오류: {data['errors'][0].get('message', data['errors'])}")
    posts = ((data.get("data") or {}).get("trendingPosts")) or []
    if not posts:
        raise SourceError("trendingPosts 가 비어 있음 (API 변경 가능성)")

    items: list[Item] = []
    for p in posts:
        username = (p.get("user") or {}).get("username") or ""
        slug = p.get("url_slug") or ""
        title = clean_title(p.get("title"))
        if not (username and slug and title):
            continue
        items.append(Item(
            source=src["name"],
            title=title,
            url=f"https://velog.io/@{username}/{quote(slug, safe='')}",
            published=parse_iso(p.get("released_at")),
            tags=[t for t in (p.get("tags") or []) if t],
            author=username,
            score=p.get("likes"),
        ))
    return items


FETCHERS: dict[str, Fetcher] = {
    "rss": fetch_rss,
    "hn_algolia": fetch_hn_algolia,
    "devto": fetch_devto,
    "velog_graphql": fetch_velog_graphql,
}


# ---------------------------------------------------------------------------
# 수집 실행
# ---------------------------------------------------------------------------
def load_yaml(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_config() -> tuple[dict, Classifier]:
    cfg = load_yaml(SOURCES_FILE)
    settings = {
        "user_agent": "dev-news-bot/1.0",
        "timeout": 20,
        "connect_timeout": 6,
        "default_max_items": 10,
        "max_age_days": 7,
    }
    settings.update(cfg.get("settings") or {})
    cfg["settings"] = settings
    cfg.setdefault("sources", [])
    return cfg, Classifier(load_yaml(KEYWORDS_FILE))


def filter_items(
    items: list[Item],
    src: dict,
    settings: dict,
    clf: Classifier,
    is_new: Callable[[Item], bool],
) -> list[Item]:
    """기간 → 키워드(분류) → 작성자당 개수 → max_items → 중복 순으로 거른다.

    - 키워드 필터는 max_items 보다 먼저: 제외될 글이 상위 N개 자리를 차지하지 않게.
    - 중복(seen) 필터는 max_items 다음: "지금 피드의 상위 N개 중 새 글"만 남긴다.
      반대로 하면 이미 본 글을 건너뛰고 그다음 N개를 가져오게 되어, 날짜 없는
      요즘IT 처럼 피드에 남아 있는 과거 글이 실행마다 조금씩 새어 나온다.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=int(settings["max_age_days"]))
    top: list[Item] = []
    author_counts: dict[str, int] = {}
    per_author = int(src.get("per_author") or 0)
    max_items = int(src.get("max_items", settings["default_max_items"]))

    for it in items:
        if len(top) >= max_items:
            break
        if it.published is not None and it.published < cutoff:
            continue
        cat = clf.classify(it)
        if cat is None:
            if not src.get("keep_unmatched"):
                continue
            cat = ETC
        it.category = cat
        it.norm_url = normalize_url(it.url)
        if per_author:
            key = it.author or it.norm_url
            if author_counts.get(key, 0) >= per_author:
                continue
            author_counts[key] = author_counts.get(key, 0) + 1
        top.append(it)

    return [it for it in top if is_new(it)]


def collect_all(cfg: dict, clf: Classifier, seen: "SeenStore") -> tuple[dict[str, list[Item]], list[str]]:
    """모든 소스를 수집한다. (소스명 → 새 글 목록, 실패한 소스명 목록)

    seen.json 에 있는 URL과, 이번 실행에서 앞선 소스가 이미 가져간 URL은 건너뛴다.
    """
    settings = cfg["settings"]
    session = make_session(settings)
    taken: set[str] = set()  # 이번 실행에서 채택된 정규화 URL (소스 간 중복 제거)
    results: dict[str, list[Item]] = {}
    failures: list[str] = []

    def is_new(it: Item) -> bool:
        return it.norm_url not in taken and it.norm_url not in seen

    for src in cfg["sources"]:
        name = src.get("name", "?")
        started = time.monotonic()
        try:
            fetcher = FETCHERS.get(src.get("type", ""))
            if fetcher is None:
                raise SourceError(f"알 수 없는 type: {src.get('type')}")
            raw = fetcher(src, settings, session, clf)
            items = filter_items(raw, src, settings, clf, is_new)
            taken.update(it.norm_url for it in items)
            results[name] = items
            elapsed = time.monotonic() - started
            print(f"  {name}: 원본 {len(raw)}건 → 새 글 {len(items)}건 ({elapsed:.1f}s)", file=sys.stderr)
        except Exception as e:  # 한 소스가 실패해도 나머지는 계속
            print(f"[실패] {name}: {e} ({time.monotonic() - started:.1f}s)", file=sys.stderr)
            failures.append(name)
    return results, failures


# ---------------------------------------------------------------------------
# 중복 기록 (seen.json)
# ---------------------------------------------------------------------------
class SeenStore:
    """{정규화된 URL: 처음 본 날짜(YYYY-MM-DD, KST)}"""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, str] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8") or "{}")
                if isinstance(loaded, dict):
                    self.data = {str(k): str(v) for k, v in loaded.items()}
            except json.JSONDecodeError as e:
                # 깨진 파일 때문에 봇이 멈추지 않도록: 경고만 하고 빈 상태로 시작
                print(f"[경고] seen.json 파싱 실패, 빈 상태로 시작: {e}", file=sys.stderr)
        self._original = dict(self.data)

    def __contains__(self, url: str) -> bool:
        return url in self.data

    def add(self, url: str, day: date) -> None:
        self.data.setdefault(url, day.isoformat())

    def prune(self, today: date, days: int = SEEN_RETENTION_DAYS) -> int:
        cutoff = (today - timedelta(days=days)).isoformat()
        old = [u for u, d in self.data.items() if d < cutoff]
        for u in old:
            del self.data[u]
        return len(old)

    def save(self) -> bool:
        """바뀐 내용이 있을 때만 저장. 저장했으면 True."""
        if self.data == self._original and self.path.exists():
            return False
        text = json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        self.path.write_text(text, encoding="utf-8")
        self._original = dict(self.data)
        return True


# ---------------------------------------------------------------------------
# md 저장
# ---------------------------------------------------------------------------
@dataclass
class Row:
    line: str  # 표의 한 줄 그대로
    url: str
    day: str  # YYYY-MM-DD (정렬용)


_ROW_URL_RE = re.compile(r"\]\((\S+?)\)\s*\|")
_ROW_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[^|]*\|\s*$")
_FOOTER_PREFIX = "수집 시각:"
_TABLE_HEAD = "| 제목 | 출처 | 날짜 |\n|---|---|---|"


def md_escape_title(title: str) -> str:
    title = title.replace("\\", "\\\\").replace("|", "\\|")
    return title.replace("[", "\\[").replace("]", "\\]")


def md_escape_url(url: str) -> str:
    # 링크 문법이 깨지지 않도록 공백·괄호·파이프만 인코딩
    return quote(url, safe=":/?#[]@!$&'*+,;=%~-._")


def make_row(it: Item, now: datetime) -> Row:
    label = it.date_label(now)
    line = f"| [{md_escape_title(it.title)}]({md_escape_url(it.norm_url)}) | {it.source} | {label} |"
    return Row(line, normalize_url(it.norm_url), label[:10])


def parse_md(text: str) -> tuple[dict[str, list[Row]], list[str]]:
    """기존 md → (카테고리별 행 목록, 푸터 줄 목록)."""
    heading_to_cat = {title: cat for cat, title in SECTIONS}
    rows: dict[str, list[Row]] = {cat: [] for cat, _ in SECTIONS}
    footers: list[str] = []
    current: str | None = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("## "):
            current = heading_to_cat.get(s[3:].strip())
        elif s.startswith(_FOOTER_PREFIX):
            footers.append(s)
        elif current and s.startswith("| [") and s.endswith("|"):
            m_url, m_date = _ROW_URL_RE.search(s), _ROW_DATE_RE.search(s)
            rows[current].append(Row(s, normalize_url(m_url.group(1)) if m_url else s, m_date.group(1) if m_date else ""))
    return rows, footers


def render_md(day: date, rows: dict[str, list[Row]], footers: list[str]) -> str:
    out = [f"# {day.isoformat()} 개발 소식", ""]
    for cat, title in SECTIONS:
        if not rows.get(cat):
            continue  # 글이 없는 섹션은 생략
        out += [f"## {title}", _TABLE_HEAD, *(r.line for r in rows[cat]), ""]
    out.append("---")
    for i, f in enumerate(footers):
        if i:
            out.append("")  # 실행마다 한 문단
        out.append(f)
    return "\n".join(out) + "\n"


def render_added(added_rows: dict[str, list[Row]]) -> str:
    """이번 실행에서 추가된 행만 섹션별 표로 (PR 코멘트용)."""
    out = []
    for cat, title in SECTIONS:
        if added_rows.get(cat):
            out += [f"### {title}", _TABLE_HEAD, *(r.line for r in added_rows[cat]), ""]
    return "\n".join(out)


def write_news(
    items: list[Item], now: datetime, ok: int, total: int, failures: list[str], news_dir: Path = NEWS_DIR
) -> tuple[Path, dict[str, list[Row]]]:
    """오늘(KST) md 에 새 글을 추가한다. (파일 경로, 카테고리별로 실제 추가된 행)"""
    day = now.date()
    path = news_dir / f"{day:%Y}" / f"{day:%m}" / f"{day.isoformat()}.md"
    rows, footers = parse_md(path.read_text(encoding="utf-8")) if path.exists() else ({c: [] for c, _ in SECTIONS}, [])
    existing_urls = {r.url for rs in rows.values() for r in rs}

    # 새 글: 카테고리별로 최신순 정렬 (날짜 없는 글은 수집 시각 기준)
    new_by_cat: dict[str, list[Item]] = {cat: [] for cat, _ in SECTIONS}
    for it in items:
        new_by_cat.setdefault(it.category, []).append(it)
    added_rows: dict[str, list[Row]] = {}
    for cat, new_items in new_by_cat.items():
        new_items.sort(key=lambda it: it.published or now, reverse=True)
        new_rows = []
        for it in new_items:
            row = make_row(it, now)
            if row.url in existing_urls:  # seen.json 이 초기화된 경우 등 대비
                continue
            existing_urls.add(row.url)
            new_rows.append(row)
        if new_rows:
            added_rows[cat] = sorted(new_rows, key=lambda r: r.day, reverse=True)
        # 새 행을 앞에 두고 날짜로 안정 정렬 → 같은 날짜면 새 글이 위
        rows[cat] = sorted(new_rows + rows.get(cat, []), key=lambda r: r.day, reverse=True)

    if not added_rows:
        return path, {}

    footer = f"{_FOOTER_PREFIX} {now:%H:%M} KST · 소스 {total}개 중 {ok}개 성공"
    if failures:
        footer += " · 수집 실패: " + ", ".join(failures)
    footers.append(footer)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_md(day, rows, footers), encoding="utf-8")
    return path, added_rows


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="dev-news-bot collector")
    parser.add_argument("-v", "--verbose", action="store_true", help="새 글 목록까지 출력")
    parser.add_argument("--dry-run", action="store_true", help="md·seen.json 을 쓰지 않고 결과만 출력")
    parser.add_argument("--news-dir", type=Path, default=NEWS_DIR, help="md 를 저장할 news 디렉터리 (기본: ./news)")
    parser.add_argument("--seen", type=Path, default=SEEN_FILE, help="seen.json 경로 (기본: ./seen.json)")
    parser.add_argument("--added-file", type=Path, help="이번 실행에서 추가된 글 목록(md)을 저장할 경로 (PR 코멘트용)")
    args = parser.parse_args(argv)

    cfg, clf = load_config()
    now = datetime.now(KST)
    seen = SeenStore(args.seen)
    pruned = seen.prune(now.date())
    results, failures = collect_all(cfg, clf, seen)
    new_items = [it for name in results for it in results[name]]

    total = len(cfg["sources"])
    ok = total - len(failures)
    print(f"\n{'소스':<14}{'새 글':>6}")
    print("-" * 22)
    for src in cfg["sources"]:
        name = src["name"]
        count = "실패" if name in failures else str(len(results.get(name, [])))
        print(f"{name:<14}{count:>6}")
        if args.verbose:
            for it in results.get(name, []):
                print(f"    {it.date_label(now):<18} [{it.category:<8}] {it.title[:60]}")
    print("-" * 22)
    print(f"소스 {total}개 중 {ok}개 성공, 새 글 {len(new_items)}건")

    if args.dry_run:
        print("(dry-run: 파일을 쓰지 않음)")
        return 0

    added = 0
    if new_items:
        path, added_rows = write_news(new_items, now, ok, total, failures, args.news_dir)
        added = sum(len(rs) for rs in added_rows.values())
        if added:
            print(f"저장: {path} (+{added}건)")
            if args.added_file:
                args.added_file.write_text(render_added(added_rows), encoding="utf-8")
        for it in new_items:
            seen.add(it.norm_url, now.date())
    else:
        print("새 글이 없어 md 를 만들거나 수정하지 않음")

    if seen.save():
        print(f"seen.json 갱신 ({len(seen.data)}건, 30일 지난 항목 {pruned}건 정리)")

    # GitHub Actions: 다음 단계(PR 생성/코멘트)에서 쓸 값
    gh_output = os.environ.get("GITHUB_OUTPUT")
    if gh_output:
        with open(gh_output, "a", encoding="utf-8") as f:
            f.write(f"added={added}\n")
            f.write(f"run_time={now:%H:%M}\n")
            f.write(f"sources_ok={ok}/{total}\n")
            f.write(f"failures={', '.join(failures)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
