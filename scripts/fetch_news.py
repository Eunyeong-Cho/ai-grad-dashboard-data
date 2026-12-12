"""매일 AI 뉴스 3건을 골라 data/news.json 에 저장한다.

- 출처: AI·IT 언론사가 공식으로 제공하는 RSS. 기사 원문 주소가 그대로 들어 있다.
  (12/12 P09) 처음엔 Google News RSS를 썼는데, 링크가 구글 중간 페이지를 거쳐서
  환경에 따라 새 탭에서 원문이 열리지 않을 수 있어 언론사 RSS로 바꿨다.
- 제목·언론사·원문 링크·발행 시각만 저장한다 (기사 본문은 저장하지 않음)
- '새 소식 위주': 최근 48시간 안의 기사만, 어제까지 보여준 기사와 같은 소식은 제외
- 수집이 전부 실패하면 기존 news.json 을 건드리지 않고 실패로 끝낸다 (빈 화면 방지)

표준 라이브러리만 사용 (설치할 패키지 없음).
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
NEWS_PATH = ROOT / "data" / "news.json"
HISTORY_PATH = ROOT / "data" / "news_history.json"

# 언론사 공식 RSS (12/12 서버에서 열리는 것 확인)
FEEDS = [
    ("AI타임스", "https://www.aitimes.com/rss/allArticle.xml"),
    ("인공지능신문", "https://www.aitimes.kr/rss/allArticle.xml"),
    ("블로터", "https://www.bloter.net/rss/allArticle.xml"),
    ("전자신문", "https://rss.etnews.com/Section901.xml"),
    ("전자신문", "https://rss.etnews.com/Section902.xml"),
    ("연합뉴스", "https://www.yna.co.kr/rss/industry.xml"),
    ("한국경제", "https://www.hankyung.com/feed/it"),
]
# 제목에 이 중 하나는 있어야 AI 기사로 봄
AI_TERMS = ["ai", "인공지능", "llm", "언어모델", "생성형", "gpt", "딥러닝", "머신러닝"]
# 점수 키워드와 가중치 (연구·모델 소식 우선)
KEYWORDS = {"LLM": 3, "언어모델": 3, "대학원": 3, "논문": 2, "오픈소스": 2, "멀티모달": 2,
            "모델": 1, "연구": 1, "공개": 1, "출시": 1, "추론": 1, "에이전트": 1}
PICK = 3                 # 하루에 보여줄 기사 수
WINDOW_HOURS = 48        # '새 소식' 기준
FALLBACK_HOURS = 168     # 48시간 안에 3건이 안 되면 7일까지 넓힘
HISTORY_DAYS = 14        # 이미 보여준 기사를 기억하는 기간
MAX_PER_SOURCE = 2       # 한 언론사에서 최대 몇 건
USER_AGENT = "Mozilla/5.0 (compatible; ai-grad-dashboard/1.0)"


def has_term(title: str, term: str) -> bool:
    t = title.lower()
    if re.fullmatch(r"[a-z]+", term.lower()):
        # 영어 단어는 앞뒤가 영문자가 아닐 때만 (예: 'KAIST' 안의 'ai'는 제외)
        return re.search(rf"(?<![a-z]){re.escape(term.lower())}(?![a-z])", t) is not None
    return term.lower() in t


def to_web_link(link: str) -> str:
    """예전 기록(Google News RSS 주소)을 같은 형식으로 맞추기 위한 변환."""
    return link.replace("news.google.com/rss/articles/", "news.google.com/articles/", 1)


def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        return parsedate_to_datetime(s).astimezone(KST)   # 예: Sat, 12 Dec 2026 19:25:14 +0900
    except (TypeError, ValueError):
        pass
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)  # 예: 2026-12-12 20:18:32
    except ValueError:
        return None


def http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        if e.code != 429:
            raise
        time.sleep(10)  # 너무 자주 요청하면 429 → 잠깐 쉬고 한 번만 다시
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.read()


def fetch(source: str, url: str) -> list[dict]:
    root = ET.fromstring(http_get(url))
    items = []
    for it in root.iter("item"):
        title = re.sub(r"\s+", " ", (it.findtext("title") or "")).strip()
        link = (it.findtext("link") or "").strip()
        published = parse_date(it.findtext("pubDate"))
        if not title or not link.startswith("http") or published is None:
            continue
        if not any(has_term(title, t) for t in AI_TERMS):
            continue
        matched = [k for k in KEYWORDS if has_term(title, k)]
        keyword = max(matched, key=lambda k: KEYWORDS[k]) if matched else "AI"
        items.append({"title": title, "source": source, "url": link,
                      "published": published, "keyword": keyword,
                      "kw_score": sum(KEYWORDS[k] for k in matched)})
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
    fresh = 1.0 if now - item["published"] <= timedelta(hours=24) else 0.0
    return item["kw_score"] + fresh + 0.5 * (item["n_sources"] - 1)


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
    ok_feeds = 0
    for i, (source, url) in enumerate(FEEDS):
        if i:
            time.sleep(1)  # 피드 사이 간격
        try:
            got = fetch(source, url)
            ok_feeds += 1
        except Exception as e:  # 한 피드 실패는 넘어간다
            print(f"[warn] {source} 수집 실패: {e}", file=sys.stderr)
            continue
        for it in got:
            k = norm_key(it["title"])
            if k in collected:
                collected[k]["n_sources"] += 1
            else:
                it["n_sources"] = 1
                collected[k] = it
    if ok_feeds == 0:
        print("[error] 모든 피드 수집 실패 — 기존 news.json 유지", file=sys.stderr)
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
             if lim <= it["published"] <= now + timedelta(hours=1)
             and k not in seen_keys and it["url"] not in seen_urls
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
        "keywords": list(KEYWORDS),
        "sources": sorted({s for s, _ in FEEDS}),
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

    print(f"AI 기사 {len(collected)}건 / 피드 {ok_feeds}/{len(FEEDS)} 성공 / 선택 {len(picked)}건 (범위 {window}h)")
    for it in news["items"]:
        print(f"  - [{it['source']}] {it['title']} ({it['published']}) {it['url']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
