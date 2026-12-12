"""매일 AI 뉴스 3건을 골라 data/news.json 에 저장한다.

- 출처: Google News RSS 검색 결과 (제목·언론사·링크·발행 시각만 저장, 기사 본문은 저장하지 않음)
- '새 소식 위주': 최근 48시간 안의 기사만, 그리고 어제까지 이미 보여준 기사는 제외
- 수집이 전부 실패하면 기존 news.json 을 건드리지 않고 실패로 끝낸다 (빈 화면 방지)

표준 라이브러리만 사용 (설치할 패키지 없음).
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
NEWS_PATH = ROOT / "data" / "news.json"
HISTORY_PATH = ROOT / "data" / "news_history.json"

# 검색 키워드 (여기만 고치면 됨)
KEYWORDS = ["LLM", "AI 모델 공개", "오픈소스 AI 모델", "인공지능 대학원", "AI 연구 논문"]
PICK = 3                 # 하루에 보여줄 기사 수
WINDOW_HOURS = 48        # '새 소식' 기준
FALLBACK_HOURS = 168     # 48시간 안에 3건이 안 되면 7일까지 넓힘
HISTORY_DAYS = 14        # 이미 보여준 기사를 기억하는 기간
MAX_PER_SOURCE = 2       # 한 언론사에서 최대 몇 건
USER_AGENT = "Mozilla/5.0 (compatible; ai-grad-dashboard/1.0)"


def rss_url(query: str) -> str:
    q = urllib.parse.quote(query)
    return f"https://news.google.com/rss/search?q={q}&hl=ko&gl=KR&ceid=KR:ko"


def to_web_link(link: str) -> str:
    """RSS 피드용 주소(news.google.com/rss/articles/…)는 새 탭에서 깨질 때가 있어서
    구글 뉴스 일반 웹페이지 주소(news.google.com/articles/…)로 바꿔 저장한다. (12/12 P09)"""
    return link.replace("news.google.com/rss/articles/", "news.google.com/articles/", 1)


def fetch(query: str) -> list[dict]:
    req = urllib.request.Request(rss_url(query), headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        if e.code != 429:
            raise
        time.sleep(10)  # 너무 자주 요청하면 429 → 잠깐 쉬고 한 번만 다시
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read()
    root = ET.fromstring(body)
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        pub = it.findtext("pubDate")
        src_el = it.find("source")
        source = (src_el.text or "").strip() if src_el is not None else ""
        if not title or not link or not pub:
            continue
        try:
            published = parsedate_to_datetime(pub).astimezone(KST)
        except (TypeError, ValueError):
            continue
        link = to_web_link(link)
        # Google News 제목은 "제목 - 언론사" 형태라 뒤의 언론사 이름을 떼어낸다
        if source and title.endswith(" - " + source):
            title = title[: -len(" - " + source)].strip()
        items.append({"title": title, "source": source, "url": link,
                      "published": published, "keyword": query})
    return items


def norm_key(title: str) -> str:
    """중복 판정용 키: 공백·기호를 지운 제목 앞 25글자."""
    return re.sub(r"[\W_]+", "", title.lower())[:25]


SIMILAR = 0.3  # 제목 글자쌍 겹침이 이 이상이면 같은 소식으로 봄 (12/11 실제 기사로 맞춤: 같은 소식 0.33~0.65, 다른 소식 0.00~0.12)


def bigrams(title: str) -> set[str]:
    s = re.sub(r"[\W_]+", "", title.lower())
    return {s[i:i + 2] for i in range(len(s) - 1)}


GENERIC = {"ai", "인공지능", "모델", "공개", "출시", "발표", "개발", "기술", "국내", "세계", "최초",
           "기업", "서비스", "오픈소스", "llm", "연구", "논문", "대학원", "생성형", "대학", "한국", "신규",
           "글로벌", "업계", "시장", "기반", "활용", "도입", "강화", "확대", "추진", "the", "and", "for"}


def words(title: str) -> list[str]:
    return [t for t in re.split(r"[\s\W_]+", title.lower()) if t]


def subjects(title: str) -> set[str]:
    """기사 제목의 주어 자리 이름. 한국 기사 제목은 '카카오, …' '메타, …'처럼 쉼표 앞에 회사·기관 이름이 온다."""
    return {w.lower() for w in re.findall(r"(\w+)\s*,", title)
            if len(w) >= 2 and w.lower() not in GENERIC and not w.isdigit()}


def shares_name(a: str, b: str) -> bool:
    """한쪽 제목의 주어 이름이 다른 쪽 제목에도 나오는지. '카카오'와 '카카오는'도 같게 봄."""
    for x, other in ((a, b), (b, a)):
        for s in subjects(x):
            if any(w.startswith(s) for w in words(other)):
                return True
    return False


def similar(a: str, b: str) -> bool:
    A, B = bigrams(a), bigrams(b)
    if A and B and len(A & B) / len(A | B) >= SIMILAR:
        return True
    return shares_name(a, b)


def score(item: dict, now: datetime) -> float:
    t = item["title"].lower()
    hits = sum(1 for k in KEYWORDS if k.lower() in t)
    fresh = 1.0 if now - item["published"] <= timedelta(hours=24) else 0.0
    return 2.0 * hits + fresh + 0.5 * (item["n_queries"] - 1)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def main() -> int:
    now = datetime.now(KST)
    today = now.date().isoformat()

    # 예약 실행은 하루 두 번(본 실행 + 백업) 걸려 있음. 오늘 뉴스가 이미 있으면 백업은 건너뜀
    if "--skip-if-today" in sys.argv and load_json(NEWS_PATH, {}).get("date") == today:
        print(f"오늘({today}) 뉴스가 이미 있어서 건너뜀")
        return 0

    collected: dict[str, dict] = {}
    ok_queries = 0
    for i, q in enumerate(KEYWORDS):
        if i:
            time.sleep(2)  # 키워드 사이 간격
        try:
            got = fetch(q)
            ok_queries += 1
        except Exception as e:  # 한 키워드 실패는 넘어간다
            print(f"[warn] '{q}' 수집 실패: {e}", file=sys.stderr)
            continue
        for it in got:
            k = norm_key(it["title"])
            if k in collected:
                collected[k]["n_queries"] += 1
            else:
                it["n_queries"] = 1
                collected[k] = it
    if ok_queries == 0:
        print("[error] 모든 키워드 수집 실패 — 기존 news.json 유지", file=sys.stderr)
        return 1

    history = load_json(HISTORY_PATH, {"shown": []})
    cutoff = (now.date() - timedelta(days=HISTORY_DAYS)).isoformat()
    # 오늘 이미 고른 것은 다시 고를 수 있게(같은 날 재실행 대비), 어제까지 보여준 것만 제외
    past = [dict(h, url=to_web_link(h["url"])) for h in history["shown"] if cutoff <= h["date"] < today]
    seen_keys = {h["key"] for h in past}
    seen_urls = {h["url"] for h in past}
    seen_titles = [h.get("title", "") for h in past]

    def candidates(hours: int) -> list[dict]:
        lim = now - timedelta(hours=hours)
        c = [it for k, it in collected.items()
             if it["published"] >= lim and k not in seen_keys and it["url"] not in seen_urls
             and not any(similar(it["title"], t) for t in seen_titles)]
        c.sort(key=lambda it: (score(it, now), it["published"]), reverse=True)
        return c

    def pick_from(pool: list[dict]) -> list[dict]:
        out, per_src = [], {}
        for it in pool:
            if per_src.get(it["source"], 0) >= MAX_PER_SOURCE:
                continue
            if any(similar(it["title"], o["title"]) for o in out):
                continue  # 같은 소식을 다른 언론사가 쓴 기사
            out.append(it)
            per_src[it["source"]] = per_src.get(it["source"], 0) + 1
            if len(out) == PICK:
                break
        return out

    window = WINDOW_HOURS
    picked = pick_from(candidates(WINDOW_HOURS))
    message = None
    if len(picked) < PICK:
        window = FALLBACK_HOURS
        picked = pick_from(candidates(FALLBACK_HOURS))
        message = f"최근 {WINDOW_HOURS}시간 안의 새 소식이 {PICK}건보다 적어서 {FALLBACK_HOURS // 24}일 범위에서 골랐어요."
    if not picked:
        message = "새로 보여줄 소식이 없어요."

    news = {
        "updated_at": now.isoformat(timespec="seconds"),
        "date": today,
        "keywords": KEYWORDS,
        "window_hours": window,
        "message": message,
        "items": [{"title": it["title"], "source": it["source"], "url": it["url"],
                   "published": it["published"].isoformat(timespec="minutes"),
                   "keyword": it["keyword"]} for it in picked],
    }
    NEWS_PATH.parent.mkdir(parents=True, exist_ok=True)
    NEWS_PATH.write_text(json.dumps(news, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    history["shown"] = past + [{"key": norm_key(it["title"]), "url": it["url"],
                                "title": it["title"], "date": today} for it in picked]
    HISTORY_PATH.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"수집 {len(collected)}건 / 키워드 {ok_queries}/{len(KEYWORDS)} 성공 / 선택 {len(picked)}건 (범위 {window}h)")
    for it in news["items"]:
        print(f"  - [{it['source']}] {it['title']} ({it['published']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
