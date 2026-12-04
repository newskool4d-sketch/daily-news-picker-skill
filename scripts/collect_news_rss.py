# -*- coding: utf-8 -*-
"""Google News RSS 기반 1차 수집기 + 네이버 뉴스 API 보강 (daily-news-picker).

검증 이력: 2026-07-17 실측 (references/search-recipes.md 참조)
- Google News RSS가 기존 검색어 세트(Q1~Q5) 전체에서 작동, 기존 매체 로스터 커버 확인
- batchexecute 원문 URL 복원 107/107 성공
- 네이버 뉴스 API 인증·조회 작동 확인 — 정밀도가 낮아(형태소 분리 매칭) 주 엔진이 아닌
  100건 상한 도달·수집 실패 쿼리의 보강 엔진으로만 사용. originallink가 원문 URL이라 복원 불필요.
- 2026-12-04 실측: 1회 실행에 Google 요청 약 3,000~3,500회(후보 전체 복원)를 24병렬로 보내
  HTTP 429가 반복됐다(재실행 시 복원 0건). 요청 간격·429 대기·복원 대상 한정·매체 검색 제목 필터로 줄인다.

역할: 점검 창 내 후보 기사를 결정론적으로 수집해 JSON으로 저장한다.
선별·랭킹·요약은 기존 스킬 프롬프트(에이전트)가 수행한다.

사용:
    python collect_news_rss.py                       # 오늘 기준 창 (직전 업무일 09:00 ~ 오늘 09:00 KST)
    python collect_news_rss.py --date 2026-07-17     # 보고일 지정
    python collect_news_rss.py --start "2026-07-16 05:00" --end "2026-07-17 05:00"
    python collect_news_rss.py --out-dir <폴더>       # 기본: 현재 폴더
    python collect_news_rss.py --coverage-roster references/media-sources.md
    python collect_news_rss.py --no-resolve          # 원문 URL 복원 생략(빠른 확인용)
    python collect_news_rss.py --time-budget 480     # 480초를 넘기면 남은 요청을 생략하고 저장(러너가 지정)
    python collect_news_rss.py --self-test           # 순수 함수 자체 테스트
"""
import argparse
import http.client
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

KST = timezone(timedelta(hours=9))
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
RESOLVE_TIMEOUT_SECONDS = 8
RESOLVE_MAX_WORKERS = 6
RESOLVE_RETRY_DELAY_SECONDS = 0.5
# news.google.com 요청 제한(2026-12-04 실측 근거는 모듈 설명 참조).
GOOGLE_MIN_INTERVAL_SECONDS = 0.2      # 모든 작업자를 합쳐 초당 5회 이하
GOOGLE_RETRY_STATUSES = (429, 503)
GOOGLE_BACKOFF_SECONDS = (2, 5)        # Retry-After가 없을 때의 재시도 대기(요청당 최대 3회 시도)
GOOGLE_RETRY_AFTER_CAP_SECONDS = 30    # 이보다 긴 대기를 요구하면 이번 실행에서는 기다리지 않는다
GOOGLE_BACKOFF_BUDGET_SECONDS = 120    # 실행 전체의 429 대기 합계 상한(수집기 시간 제한 보호)
# 2026-10~11 실측(7일): 예약 실행 직후 6~8초 만에 49개 검색이 모두 getaddrinfo 실패로 끝났고 몇 분 뒤에는 정상이었다.
NETWORK_WAIT_BUDGET_SECONDS = 180      # 실행 전체에서 DNS 복구를 기다리는 합계 상한
NETWORK_RETRY_INTERVAL_SECONDS = 5
SOURCE_CHECK_WORKERS = 6
HOLIDAY_CACHE_DIR = Path.home() / ".codex" / "skills" / "daily-news-picker" / "cache"

# 검색어 세트 — references/search-recipes.md 의 Q1~Q7과 동기 유지할 것.
# 직속기관 목록 정본: references/institution-scope.md
CORE_QUERIES = [
    ("Q1", "인천교육청"),
    ("Q2", "인천교육지원청"),
    ("Q3", "인천 학생교육원"),
    ("Q4", "인천교육감"),
    ("Q5", "인천 AI융합교육원"),
    ("Q5", "인천 교육연수원"),
    ("Q5", "인천 학생교육문화회관"),
    ("Q5", "인천 평생학습관"),
    ("Q5", "인천 유아교육진흥원"),
    ("Q5", "인천 동아시아국제교육원"),
    ("Q5", "인천 난정평화교육원"),
    ("Q5", "인천 교직원수련원"),
    ("Q5", "인천 학교지원단"),
    ("Q5", "인천교육청 중앙도서관"),
    ("Q5", "인천교육청 주안도서관"),
    ("Q5", "인천교육청 부평도서관"),
    ("Q5", "인천교육청 연수도서관"),
    ("Q5", "인천교육청 계양도서관"),
    ("Q5", "인천교육청 화도진도서관"),
    ("Q5", "인천교육청 서구도서관"),
    ("Q5", "인천교육청 신트리도서관"),
]

# 2026-07-01 기준 인천광역시 2군·9구. 공식 정본:
# https://www.incheon.go.kr/IC040102
INCHEON_ADMIN_AREAS = (
    "강화군", "옹진군", "제물포구", "영종구", "미추홀구", "연수구",
    "남동구", "부평구", "계양구", "서해구", "검단구",
)

# 제목에서 인천 학교·학생 귀속을 추정할 때 쓰는 대표 생활권·동 명칭.
# 지역명 단독으로는 관련 기사로 확정하지 않고 교육 주체와 함께 있을 때만 긍정 신호로 쓴다.
INCHEON_LOCALITIES = (
    "송도", "청라", "영종", "검단", "구월", "논현", "석남", "검암",
    "가정", "주안", "부개", "계산", "운서", "신현", "가좌", "만수",
)

# 군·구 학교/학생 기사와 대표 생활권 단독 보도를 회수한다. 다중 OR 쿼리는 검색어 잘림 때문에 금지.
AREA_QUERIES = [
    ("Q6", "인천 학교"),
    ("Q6", "인천 학생"),
] + [
    ("Q6", f"{area} {subject}")
    for area in INCHEON_ADMIN_AREAS
    for subject in ("학교", "학생")
]
LOCALITY_QUERIES = [
    ("Q7", f"{area} {subject}")
    for area in ("송도", "청라")
    for subject in ("학교", "학생")
]
QUERIES = CORE_QUERIES + AREA_QUERIES + LOCALITY_QUERIES
CORE_QUERY_LABELS = {label for label, _ in CORE_QUERIES}

INCHEON_OFFICE_MARKERS = (
    "인천광역시교육청", "인천시교육청", "인천교육청", "인천교육감", "도성훈",
)
EDUCATION_SUBJECT_MARKERS = (
    "교육지원청", "교육위원회", "학교", "초등학교", "중학교", "고등학교", "특수학교",
    "유치원", "학생", "초등생", "중학생", "고등학생", "고교생", "학부모", "교사", "교원",
    "보건교사", "교육원", "평생학습관", "도서관", "학교지원단",
)
STUDENT_STORY_MARKERS = (
    "대회", "경진대회", "공모전", "수상", "우승", "입상", "대상", "표창",
    "장학금", "선행", "미담", "봉사", "기부", "구조", "발명",
)
NON_EDUCATION_BUSINESS_MARKERS = (
    "쿠팡", "물류센터", "판매자", "로켓그로스", "재고 손실", "전액 보상",
)

# 제목 분류는 수집·검토용 triage 메타데이터다. 본문 검증은 이 수집기에서 수행하지 않으므로
# 후보를 공개 다이제스트에 바로 싣지 않는다. 검증 완료 후보만 후속 단계에서 명시적으로 승격한다.
DEFAULT_PUBLICATION_ELIGIBLE = False

# 지자체가 제목의 주체인 기사는 학생·청소년 대상이라는 이유만으로 교육 기사로 확정하지 않는다.
# 제목 단계에서는 교육청·학교 연계가 함께 보이지 않으면 likely_irrelevant로 내려 본문 검증을 요구한다.
LOCAL_GOVERNMENT_LEAD_RE = re.compile(
    r"(?:^|[….!?]\s*)(?:(?:인천(?:광역)?시)|(?:인천(?:시)?\s+)?(?:"
    + "|".join(re.escape(area) for area in INCHEON_ADMIN_AREAS)
    + r"))(?:청)?\s*[,，:：·-]"
)
SCHOOL_LINK_RE = re.compile(r"[가-힣A-Za-z0-9]+(?:초|중|고)(?:교|\s|[,，·:：-]|$)")
EDUCATION_INSTITUTION_LINK_MARKERS = (
    "교육청", "교육지원청", "학교", "유치원", "교육원", "학교지원단",
)

# 배제 도메인 — 2026-07-17 실측에서 관찰된 비대상·재게재 소스
EXCLUDED_DOMAINS = {
    "korean.people.com.cn",  # 인민넷
    "www.vietnam.vn",
    "voi.id",
    "www.msn.com",
    "news.nate.com",
    "m.news.nate.com",
    "v.daum.net",
    "n.news.naver.com",
    "ppss.kr",
    "www.ppss.kr",
}

TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "ref", "source", "fbclid",
                   "wlog_tag3", "outurl", "influxdiv"}  # 뒤 3개: 네이버 유입 추적 (실측 2026-07-17)


# ---------- Google 요청 제한 ----------

class GoogleThrottle:
    """news.google.com 요청의 전역 간격과 429 대기 예산을 관리한다(스레드 안전)."""

    def __init__(self, interval, budget):
        self._lock = threading.Lock()
        self._next = 0.0
        self.interval = interval
        self.budget = budget
        self.blocked = False  # 대기 예산 소진 또는 긴 Retry-After — 남은 복원을 중단하는 신호

    def wait_turn(self):
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.interval
        if start > now:
            time.sleep(start - now)

    def backoff(self, seconds):
        """대기 예산이 남으면 모든 작업자의 다음 요청을 그만큼 미루고 True, 아니면 차단 상태로 표시하고 False.

        실제 대기는 재시도 직전의 wait_turn이 수행한다.
        """
        with self._lock:
            if self.blocked or seconds > min(self.budget, GOOGLE_RETRY_AFTER_CAP_SECONDS):
                self.blocked = True
                return False
            self.budget -= seconds
            self._next = max(self._next, time.monotonic() + seconds)
        return True


GOOGLE_THROTTLE = GoogleThrottle(GOOGLE_MIN_INTERVAL_SECONDS, GOOGLE_BACKOFF_BUDGET_SECONDS)


def retry_delay(retry_after, default):
    """Retry-After가 초 단위 숫자면 그 값(기본 대기 이상)을, 없거나 날짜 형식이면 기본 대기를 쓴다."""
    try:
        return max(float(retry_after), default)
    except (TypeError, ValueError):
        return default


class TimeBudget:
    """수집기 전체의 시간 예산. 넘기면 남은 요청을 보내지 않고 그때까지 모은 후보를 저장한다.

    러너는 제한 시간(기본 600초)을 넘긴 수집기를 강제 종료하고 결과를 모두 버린다.
    """

    def __init__(self):
        self.deadline = None  # time.monotonic() 기준. None이면 제한 없음
        self.skipped = False  # 예산 때문에 생략한 요청이 있는지

    def start(self, seconds):
        self.deadline = time.monotonic() + seconds

    def exceeded(self):
        """요청을 보내기 직전에만 호출한다(True면 그 요청을 생략한 것으로 기록)."""
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.skipped = True
            return True
        return False


TIME_BUDGET = TimeBudget()


class NetworkGate:
    """DNS 조회가 실패하면 풀릴 때까지 기다린다(실행 전체 합계 상한 안에서)."""

    def __init__(self, budget):
        self._lock = threading.Lock()
        self.budget = budget

    def wait(self, host):
        with self._lock:  # 한 작업자가 기다리는 동안 다른 작업자는 요청을 보내지 않는다
            while True:
                try:
                    socket.getaddrinfo(host, 443)
                    return True
                except OSError:
                    if self.budget <= 0 or TIME_BUDGET.exceeded():
                        return False
                    time.sleep(NETWORK_RETRY_INTERVAL_SECONDS)
                    self.budget -= NETWORK_RETRY_INTERVAL_SECONDS


NETWORK = NetworkGate(NETWORK_WAIT_BUDGET_SECONDS)


def google_urlopen(request, timeout):
    """전역 요청 간격을 지키고 429·503과 DNS 실패에는 대기 후 재시도한다(요청당 최대 3회 시도).

    429 대기 예산·DNS 대기 예산이 소진되거나 수집기 시간 예산을 넘기면 바로 실패시킨다.
    """
    for default_delay in (*GOOGLE_BACKOFF_SECONDS, None):
        # 예산을 넘긴 뒤에는 차례를 기다리지 않는다. 대기(429 포함)가 길 수 있어 기다린 뒤에도 다시 확인한다.
        if not TIME_BUDGET.exceeded():
            GOOGLE_THROTTLE.wait_turn()
        if TIME_BUDGET.exceeded():
            raise TimeoutError("수집 시간 예산 초과")
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            if error.code not in GOOGLE_RETRY_STATUSES or default_delay is None:
                raise
            if not GOOGLE_THROTTLE.backoff(retry_delay(error.headers.get("Retry-After"), default_delay)):
                raise
        except urllib.error.URLError as error:
            if not isinstance(error.reason, socket.gaierror) or default_delay is None:
                raise
            if not NETWORK.wait(urllib.parse.urlsplit(request.full_url).hostname):
                raise


# ---------- 순수 함수 ----------

def strip_html_tags(text: str) -> str:
    """네이버 API 제목의 <b> 태그·HTML 엔티티 제거."""
    import html
    return html.unescape(re.sub(r"</?b>", "", text))


def strip_source_suffix(title: str, source_name: str) -> str:
    """RSS 제목 끝의 ' - 언론사명' 꼬리를 제거한다."""
    suffix = f" - {source_name}"
    if source_name and title.endswith(suffix):
        return title[: -len(suffix)].strip()
    return title.strip()


def clean_url(url: str) -> str:
    """추적 파라미터만 제거하고 나머지는 보존한다."""
    parts = urllib.parse.urlsplit(url)
    if not parts.query:
        return url
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in TRACKING_PARAMS]
    query = urllib.parse.urlencode(kept)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def holiday_dates(records, year):
    # PowerShell ConvertTo-Json can serialize a single record as an object.
    if isinstance(records, dict):
        records = [records]
    if not isinstance(records, list) or not records:
        raise ValueError("공휴일 목록이 비어 있거나 형식이 잘못되었습니다.")
    dates = set()
    for record in records:
        value = record.get("date") if isinstance(record, dict) else None
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError("공휴일 날짜 형식이 잘못되었습니다.")
        day = datetime.strptime(value, "%Y-%m-%d").date()
        if day.year != year:
            raise ValueError("요청 연도와 공휴일 날짜가 다릅니다.")
        dates.add(day)
    return dates


def korean_public_holidays(year):
    """PowerShell 실행기와 같은 연도별 캐시, 7일 유효기간 및 장애 대체 규칙을 쓴다."""
    path = HOLIDAY_CACHE_DIR / f"holidays-kr-{year}.json"
    cached = None
    try:
        cached = holiday_dates(json.loads(path.read_text(encoding="utf-8-sig")), year)
        if time.time() - path.stat().st_mtime < 7 * 24 * 3600:
            return cached
    except (OSError, ValueError):
        pass

    try:
        with urllib.request.urlopen(
            f"https://date.nager.at/api/v3/PublicHolidays/{year}/KR", timeout=20
        ) as response:
            records = json.load(response)
        dates = holiday_dates(records, year)
    except (OSError, ValueError, http.client.HTTPException):
        if cached is not None:
            print("공휴일 API 조회 실패. 만료된 캐시로 대체합니다.", file=sys.stderr)
            return cached
        print("공휴일 API 조회 실패. 주말만 휴무로 간주합니다.", file=sys.stderr)
        return set()

    temp_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as temp:
            temp_path = Path(temp.name)
            json.dump(records, temp, ensure_ascii=False)
        temp_path.replace(path)
    except OSError:
        print("공휴일 캐시 저장 실패. 이번 조회 결과를 사용합니다.", file=sys.stderr)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink(missing_ok=True)
    return dates


def previous_business_day(report_date):
    holidays = {}
    for offset in range(1, 15):
        day = report_date - timedelta(days=offset)
        if day.weekday() < 5:
            if day.year not in holidays:
                holidays[day.year] = korean_public_holidays(day.year)
            candidate_date = day.date() if isinstance(day, datetime) else day
            if candidate_date not in holidays[day.year]:
                return day
    raise ValueError(f"직전 업무일을 계산하지 못했습니다: {report_date:%Y-%m-%d}")


def collection_window(report_date, start, end):
    if (start is None) != (end is None):
        raise ValueError("--start와 --end를 함께 지정하세요.")
    if start is not None:
        window_start = datetime.strptime(start, "%Y-%m-%d %H:%M").replace(tzinfo=KST)
        window_end = datetime.strptime(end, "%Y-%m-%d %H:%M").replace(tzinfo=KST)
        if window_start >= window_end:
            raise ValueError("--start는 --end보다 빨라야 합니다.")
        return window_start, window_end

    day = datetime.strptime(report_date, "%Y-%m-%d") if report_date else datetime.now(KST)
    cutoff = day.replace(hour=9, minute=0, second=0, microsecond=0, tzinfo=KST)
    return previous_business_day(cutoff), cutoff


def in_window(published_kst: datetime, start: datetime, end: datetime) -> bool:
    return start <= published_kst < end


def classify_title_relevance(title: str) -> dict:
    """제목만으로 관련성의 1차 힌트를 만든다.

    이 값은 본문 검증을 대체하지 않는다. 특히 정확한 인천 학교명이 지역명 없이 등장하는
    기사는 ``needs_review``로 남겨 후속 학교현황 조회와 본문 확인 기회를 보존한다.
    """
    compact = re.sub(r"\s+", " ", title).strip()
    office_hits = [marker for marker in INCHEON_OFFICE_MARKERS if marker in compact]
    location_hits = ["인천"] if "인천" in compact else []
    location_hits.extend(marker for marker in INCHEON_ADMIN_AREAS if marker in compact)
    location_hits.extend(marker for marker in INCHEON_LOCALITIES if marker in compact)
    location_hits = list(dict.fromkeys(location_hits))
    subject_hits = [marker for marker in EDUCATION_SUBJECT_MARKERS if marker in compact]
    story_hits = [marker for marker in STUDENT_STORY_MARKERS if marker in compact]
    negative_hits = [marker for marker in NON_EDUCATION_BUSINESS_MARKERS if marker in compact]
    local_government_lead = bool(LOCAL_GOVERNMENT_LEAD_RE.search(compact))
    institution_link_hits = [
        marker for marker in EDUCATION_INSTITUTION_LINK_MARKERS if marker in compact
    ]
    has_school_name_hint = bool(SCHOOL_LINK_RE.search(compact))
    local_government_without_education_link = (
        local_government_lead
        and not office_hits
        and not institution_link_hits
        and not has_school_name_hint
    )

    reasons = []
    if office_hits:
        reasons.append("incheon_education_office")
    if location_hits:
        reasons.append("incheon_location")
    if subject_hits:
        reasons.append("education_subject")
    if story_hits:
        reasons.append("student_achievement_or_good_deed")
    if local_government_lead:
        reasons.append("local_government_lead")

    if local_government_without_education_link:
        status = "likely_irrelevant"
        reasons.append("local_government_without_education_link")
    elif office_hits or (location_hits and subject_hits):
        status = "likely_relevant"
    elif not subject_hits and (location_hits or negative_hits):
        status = "likely_irrelevant"
        if location_hits:
            reasons.append("location_without_education_subject")
        if negative_hits:
            reasons.append("commercial_context_without_education_subject")
    else:
        # 학교명·학생 미담이 지역명 없이 보도되는 사례를 제목만으로 버리지 않는다.
        status = "needs_review"
        if not reasons:
            reasons.append("no_title_evidence")

    return {
        "status": status,
        "reasons": reasons,
        "location_hits": location_hits,
        "subject_hits": subject_hits,
        "story_hits": story_hits,
        "negative_hits": negative_hits,
    }


def keep_source_only_candidate(title: str, relevance: dict) -> bool:
    """매체 검색(site:)으로만 잡힌 기사는 제목에 인천 지역명이나 교육 신호가 있을 때만 후보 풀에 넣는다.

    지역명·교육 주체어·학교명 형태가 하나도 없는 제목만 뺀다. 2026-11-24~12-03 중 6일 실측:
    매체 검색 전용 후보가 하루 953~1,336건(풀의 약 70%)에서 398~619건으로 줄고, 같은 6일의
    선정 기사 중 풀에서 빠지는 기사는 0건이었다.
    """
    return (relevance["status"] == "likely_relevant" or bool(relevance["subject_hits"])
            or bool(relevance["location_hits"]) or bool(SCHOOL_LINK_RE.search(title)))


def should_resolve(article: dict) -> bool:
    """선정 가능성이 있는 후보만 원문 URL을 미리 복원한다.

    기관 검색(Q1~Q5)에 잡힌 기사, 제목 판정이 관련인 기사, 지역 검색(Q6·Q7)의 검토 필요 기사가 대상이다.
    그 밖의 후보가 선정되면 모델이 확인한 원문 URL을 승격기가 매체 도메인·제목으로 대조한다.
    """
    labels = {tag.split(":", 1)[0] for tag in article["queries"]}
    if labels & CORE_QUERY_LABELS or article["relevance_hint"] == "likely_relevant":
        return True
    return article["relevance_hint"] == "needs_review" and labels != {"SOURCE"}


def gnews_range_operator(start: datetime, end: datetime) -> str:
    """점검 창을 정밀 타격하는 after:/before: 연산자.

    실측(2026-07-17): Google News는 날짜를 미국 태평양시(PT) 기준으로 해석한다.
    when:Nd 방식은 100건 상한이 최신 기사로 채워져 과거 창 기사가 밀려나는 문제가 있어
    (백필 실측: when 방식 창 내 6건 vs 정밀 범위 31건) 창에 맞춘 날짜 범위를 쓴다.
    경계 오차(PDT/PST ±1h)는 이후 pubDate 정밀 필터가 흡수한다.
    """
    pt = timezone(timedelta(hours=-7))
    after = start.astimezone(pt).date()
    before = end.astimezone(pt).date() + timedelta(days=1)
    return f"after:{after:%Y-%m-%d} before:{before:%Y-%m-%d}"


# ---------- 네이버 뉴스 API (보강 엔진) ----------

def naver_keys():
    """환경변수 또는 사용자 레지스트리에서 네이버 키를 읽는다. 값은 절대 출력하지 않는다."""
    import os
    cid = os.environ.get("NAVER_CLIENT_ID")
    csec = os.environ.get("NAVER_CLIENT_SECRET")
    if not (cid and csec):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                if not cid:
                    cid, _ = winreg.QueryValueEx(key, "NAVER_CLIENT_ID")
                if not csec:
                    csec, _ = winreg.QueryValueEx(key, "NAVER_CLIENT_SECRET")
        except OSError:
            return None, None
    return (cid.strip() if cid else None), (csec.strip() if csec else None)


def fetch_naver(query: str, client_id: str, client_secret: str, display: int = 100, start: int = 1):
    """네이버 뉴스 검색 API. originallink가 언론사 원문 URL, pubDate는 KST(+0900)."""
    q = urllib.parse.quote(query)
    url = f"https://openapi.naver.com/v1/search/news.json?query={q}&display={display}&sort=date&start={start}"
    req = urllib.request.Request(url)
    req.add_header("X-Naver-Client-Id", client_id)
    req.add_header("X-Naver-Client-Secret", client_secret)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("items", [])


def fetch_naver_window(query: str, client_id: str, client_secret: str, window_start: datetime):
    """최신순 페이지네이션으로 창 시작 이전 기사가 나올 때까지 수집 (start 최대 1000)."""
    items = []
    start = 1
    while start <= 1000:
        page = fetch_naver(query, client_id, client_secret, display=100, start=start)
        if not page:
            break
        items.extend(page)
        try:
            oldest = parsedate_to_datetime(page[-1]["pubDate"]).astimezone(KST)
            if oldest < window_start:
                break
        except Exception:
            break
        start += 100
        time.sleep(0.2)
    return items


# ---------- 수집 ----------

def fetch_rss(query: str, when: str):
    q = urllib.parse.quote(f"{query} {when}")
    url = f"https://news.google.com/rss/search?q={q}&hl=ko&gl=KR&ceid=KR:ko"
    req = urllib.request.Request(url, headers=HEADERS)
    with google_urlopen(req, timeout=30) as resp:
        root = ET.fromstring(resp.read())
    if query.startswith("site:") and (root.tag != "rss" or root.find("channel") is None):
        raise ValueError("매체 검색 응답에서 RSS 채널을 찾지 못했습니다.")
    items = []
    for item in root.iter("item"):
        source = item.find("source")
        items.append({
            "title": item.findtext("title") or "",
            "link": item.findtext("link") or "",
            "pubdate": item.findtext("pubDate") or "",
            "source_name": source.text if source is not None else "",
            "source_url": source.get("url") if source is not None else "",
        })
    return items


def resolve_original_url(google_link: str):
    """news.google.com 리다이렉트 링크 → 언론사 원문 URL (실측 2026-07-17, 6/6 성공)."""
    m = re.search(r"/articles/([^?]+)", google_link)
    if not m:
        return None
    article_id = m.group(1)
    req = urllib.request.Request(google_link, headers=HEADERS)
    with google_urlopen(req, timeout=RESOLVE_TIMEOUT_SECONDS) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    sig = re.search(r'data-n-a-sg="([^"]+)"', body)
    ts = re.search(r'data-n-a-ts="([^"]+)"', body)
    if not (sig and ts):
        return None
    payload_inner = json.dumps([
        "garturlreq",
        [["X", "X", ["X", "X"], None, None, 1, 1, "KR:ko", None, 1, None, None, None, None, None, 0, 1],
         "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
        article_id, ts.group(1), sig.group(1),
    ])
    f_req = json.dumps([[["Fbv4je", payload_inner, None, "generic"]]])
    data = urllib.parse.urlencode({"f.req": f_req}).encode("utf-8")
    req = urllib.request.Request(
        "https://news.google.com/_/DotsSplashUi/data/batchexecute",
        data=data,
        headers={**HEADERS, "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
    )
    with google_urlopen(req, timeout=RESOLVE_TIMEOUT_SECONDS) as resp:
        text = resp.read().decode("utf-8", errors="replace")
    for line in text.splitlines():
        if '"Fbv4je"' not in line:
            continue
        try:
            outer = json.loads(line)
        except json.JSONDecodeError:
            continue
        for entry in outer:
            if isinstance(entry, list) and len(entry) > 2 and entry[0] == "wrb.fr":
                inner = json.loads(entry[2])
                found = []

                def walk(node):
                    if isinstance(node, str) and node.startswith("http") and "google.com" not in node:
                        found.append(node)
                    elif isinstance(node, list):
                        for x in node:
                            walk(x)

                walk(inner)
                if found:
                    return found[0]
    return None


def resolve_article_urls(articles, max_workers=RESOLVE_MAX_WORKERS):
    """Google News 후보의 원문 URL을 제한된 병렬 작업으로 복원한다."""
    if not articles:
        return 0

    def resolve_one(article):
        for attempt in (1, 2):
            if GOOGLE_THROTTLE.blocked or TIME_BUDGET.exceeded():
                return None  # 요청 제한이 풀리지 않거나 시간 예산을 넘기면 남은 복원 요청을 보내지 않는다
            try:
                return resolve_original_url(article["google_url"])
            except urllib.error.HTTPError:
                return None  # 429·503 재시도는 google_urlopen이 이미 수행했다
            except Exception:
                if attempt == 2:
                    return None
                time.sleep(RESOLVE_RETRY_DELAY_SECONDS)
        return None

    workers = max(1, min(max_workers, len(articles)))
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="gnews-resolve"
    ) as executor:
        futures = {executor.submit(resolve_one, article): article for article in articles}
        for completed, future in enumerate(as_completed(futures), 1):
            article = futures[future]
            try:
                url = future.result()
            except Exception:
                url = None
            if url:
                article["original_url"] = clean_url(url)
                article["url_status"] = "복원"
            if completed % 25 == 0:
                print(f"  {completed}/{len(articles)}")

    return sum(1 for article in articles if article["url_status"] == "복원")


def merge_rss_items(items, seen_ids, query_tag, window_start, window_end, domain=None):
    added = matched = unclassifiable = other_domains = title_filtered = 0
    for item in items:
        try:
            pub = parsedate_to_datetime(item["pubdate"])
            if domain and pub.tzinfo is None:
                raise ValueError("매체 검색 결과의 시간대가 없습니다.")
            pub = pub.astimezone(KST)
        except (KeyError, TypeError, ValueError, OverflowError):
            unclassifiable += 1
            continue
        if not in_window(pub, window_start, window_end):
            continue
        try:
            source_domain = urllib.parse.urlsplit(item.get("source_url") or "").hostname or ""
        except ValueError:
            source_domain = ""
        source_domain = source_domain.rstrip(".")
        if domain:
            if not source_domain:
                unclassifiable += 1
                continue
            if source_domain != domain and not source_domain.endswith("." + domain):
                other_domains += 1
                continue
        if source_domain in EXCLUDED_DOMAINS:
            continue
        link = item.get("link") or ""
        title = strip_source_suffix(item.get("title") or "", item.get("source_name") or "")
        if domain and (not link or not title):
            unclassifiable += 1
            continue
        matched += 1
        gid_match = re.search(r"/articles/([^?]+)", link)
        gid = gid_match.group(1) if gid_match else link
        if gid in seen_ids:
            if query_tag not in seen_ids[gid]["queries"]:
                seen_ids[gid]["queries"].append(query_tag)
            continue
        relevance = classify_title_relevance(title)
        if domain and not keep_source_only_candidate(title, relevance):
            title_filtered += 1  # 매체 점검 건수(matched)에는 세고 후보 풀에만 넣지 않는다
            continue
        seen_ids[gid] = {
            "title": title,
            "publisher": item.get("source_name") or "",
            "publisher_domain": source_domain,
            "google_url": link,
            "original_url": None,
            "url_status": "미복원",
            "published_at_kst": pub.strftime("%Y-%m-%d %H:%M"),
            "queries": [query_tag],
            "engine": "google-news-rss",
            "relevance_hint": relevance["status"],
            "publication_eligible": DEFAULT_PUBLICATION_ELIGIBLE,
            "relevance_reasons": relevance["reasons"],
            "location_hits": relevance["location_hits"],
            "education_subject_hits": relevance["subject_hits"],
            "student_story_hits": relevance["story_hits"],
            "negative_context_hits": relevance["negative_hits"],
        }
        added += 1
    return added, matched, unclassifiable, other_domains, title_filtered


def check_source_domains(domains, range_op, window_start, window_end, seen_ids):
    statuses, evidence = {}, {}
    with ThreadPoolExecutor(max_workers=SOURCE_CHECK_WORKERS, thread_name_prefix="gnews-site") as executor:
        jobs = {}
        for domain in domains:
            query = f"site:{domain} 인천교육청"
            jobs[domain] = (query, executor.submit(fetch_rss, query, range_op))
        # Merge in roster order even when later outlets finish sooner.
        for domain, (query, future) in jobs.items():
            entry = {
                "engine": "google-news-rss", "query": query, "range_operator": range_op,
                "fetched_count": None, "matched_count": 0, "error": None,
            }
            try:
                items = future.result()
            except Exception as error:
                entry["error"] = f"{type(error).__name__}: {error}"
            else:
                _, matched, unknown, other, filtered = merge_rss_items(
                    items, seen_ids, f"SOURCE:{query}", window_start, window_end, domain
                )
                entry.update(fetched_count=len(items), matched_count=matched,
                             unclassifiable_count=unknown, other_domain_count=other,
                             title_filtered_count=filtered)
                reasons = []
                if len(items) >= 100:
                    reasons.append("100건 상한 도달")
                if unknown:
                    reasons.append(f"시각·매체·기사 정보 확인 불가 {unknown}건")
                if other and not matched:
                    reasons.append("기간 안 타 매체 결과만 반환됨")
                entry["error"] = ", ".join(reasons) or None
            # 상한 도달만 있는 검색은 완료된 검색이다(승격기 _collector_check와 같은 기준).
            # failed로 적으면 모델이 "수집 미완료"를 써 공개가 막힌다(2026-12-04 실측).
            if entry["error"] and entry["error"] != "100건 상한 도달":
                statuses[domain] = "failed"
            else:
                statuses[domain] = "checked_found" if entry["matched_count"] else "checked_empty"
            evidence[domain] = entry
    return statuses, evidence


def collect(window_start: datetime, window_end: datetime, resolve: bool = True):
    articles, failures, _, _ = collect_with_sources(window_start, window_end, resolve, ())
    return articles, failures


def collect_with_sources(window_start, window_end, resolve, domains):
    range_op = gnews_range_operator(window_start, window_end)
    seen_ids = {}
    failures = []

    for label, query in QUERIES:
        try:
            items = fetch_rss(query, range_op)
        except Exception as e:
            failures.append({"query": query, "label": label, "error": str(e)})
            print(f"[수집 실패] {label} '{query}': {e}", file=sys.stderr)
            continue
        capped = len(items) >= 100
        kept, *_ = merge_rss_items(items, seen_ids, f"{label}:{query}", window_start, window_end)
        cap_note = " (⚠️ 100건 상한 도달 — 창 초반 기사 누락 가능)" if capped else ""
        print(f"[{label}] '{query}' → 창 내 신규 {kept}건{cap_note}")
        if capped:
            failures.append({"query": query, "label": label, "error": "100건 상한 도달"})

    checks, evidence = {}, {}
    if domains:
        checks, evidence = check_source_domains(domains, range_op, window_start, window_end, seen_ids)
    articles = list(seen_ids.values())

    if resolve:
        targets = [article for article in articles if should_resolve(article)]
        print(f"\n원문 URL 복원 중... ({len(targets)}건, 복원 생략 {len(articles) - len(targets)}건)")
        resolved = resolve_article_urls(targets)
        print(f"복원 완료: {resolved}/{len(targets)}")
        if GOOGLE_THROTTLE.blocked:
            print("[요청 제한] Google 429가 대기 후에도 이어져 남은 원문 URL 복원을 중단했습니다.", file=sys.stderr)

    # 서로 다른 Google ID라도 복원된 원문 URL이 같으면 검색 경로를 합친다.
    known_urls = {}
    distinct = []
    for article in articles:
        original = article["original_url"]
        if original and original in known_urls:
            previous_queries = known_urls[original]["queries"]
            previous_queries.extend(q for q in article["queries"] if q not in previous_queries)
            continue
        if original:
            known_urls[original] = article
        distinct.append(article)
    articles = distinct

    # 상한 도달·수집 실패 쿼리는 네이버 뉴스 API로 보강 (키 없으면 건너뜀)
    supplement_queries = [(f["label"], f["query"]) for f in failures]
    if supplement_queries:
        cid, csec = naver_keys()
        if cid and csec:
            added = 0
            for label, query in supplement_queries:
                if TIME_BUDGET.exceeded():
                    break
                query_tag = f"{label}:{query}"
                try:
                    items = fetch_naver_window(query, cid, csec, window_start)
                except Exception as e:
                    print(f"[네이버 보강 실패] {label} '{query}': {e}", file=sys.stderr)
                    continue
                for it in items:
                    try:
                        pub = parsedate_to_datetime(it["pubDate"]).astimezone(KST)
                    except Exception:
                        continue
                    if not in_window(pub, window_start, window_end):
                        continue
                    original = clean_url(it.get("originallink") or it.get("link") or "")
                    if not original:
                        continue
                    domain = urllib.parse.urlsplit(original).netloc
                    if domain in EXCLUDED_DOMAINS:
                        continue
                    if original in known_urls:
                        previous_queries = known_urls[original]["queries"]
                        if query_tag not in previous_queries:
                            previous_queries.append(query_tag)
                        continue
                    title = strip_html_tags(it.get("title", "")).strip()
                    relevance = classify_title_relevance(title)
                    article = {
                        "title": title,
                        "publisher": "",  # 네이버 API는 매체명 미제공 — 도메인으로 후속 판별
                        "publisher_domain": domain,
                        "google_url": None,
                        "original_url": original,
                        "url_status": "원문직접",
                        "published_at_kst": pub.strftime("%Y-%m-%d %H:%M"),
                        "queries": [query_tag],
                        "engine": "naver-api",
                        "relevance_hint": relevance["status"],
                        "publication_eligible": DEFAULT_PUBLICATION_ELIGIBLE,
                        "relevance_reasons": relevance["reasons"],
                        "location_hits": relevance["location_hits"],
                        "education_subject_hits": relevance["subject_hits"],
                        "student_story_hits": relevance["story_hits"],
                        "negative_context_hits": relevance["negative_hits"],
                    }
                    articles.append(article)
                    known_urls[original] = article
                    added += 1
            print(f"네이버 API 보강: 대상 쿼리 {len(supplement_queries)}개에서 신규 {added}건 추가")
        else:
            print("네이버 API 키 미설정 — 보강 생략 (환경변수 NAVER_CLIENT_ID/SECRET)")

    articles.sort(key=lambda a: a["published_at_kst"])
    return articles, failures, checks, evidence


# ---------- 자체 테스트 ----------

def self_test():
    assert strip_source_suffix("제목 A - 기호일보", "기호일보") == "제목 A"
    assert strip_source_suffix("제목 - 없는매체", "기호일보") == "제목 - 없는매체"
    assert clean_url("https://a.kr/n?idxno=1&utm_source=x&ref=y") == "https://a.kr/n?idxno=1"
    assert clean_url("https://a.kr/n/123") == "https://a.kr/n/123"
    assert clean_url("https://a.kr/n?idxno=1&wlog_tag3=naver") == "https://a.kr/n?idxno=1"
    assert strip_html_tags("<b>인천</b>교육청 &quot;발표&quot;") == '인천교육청 "발표"'
    assert classify_title_relevance("인천의 학생, 전국대회 대상")["status"] == "likely_relevant"
    assert classify_title_relevance("남동구 중학생 3명, 시민 구조")["status"] == "likely_relevant"
    assert classify_title_relevance("서해구 학교 보건교사 응급대응 교육")["status"] == "likely_relevant"
    assert classify_title_relevance("송도 고교생, 국제과학대회 우승")["status"] == "likely_relevant"
    assert classify_title_relevance("청라 학생 선행 미담")["status"] == "likely_relevant"
    assert classify_title_relevance("쿠팡, 인천 물류센터 화재 판매자 재고 전액 보상")["status"] == "likely_irrelevant"
    assert classify_title_relevance("쿠팡CFS, 화재 피해 판매자 재고 전액 보상")["status"] == "likely_irrelevant"
    assert classify_title_relevance("도성훈 인천시교육감, 신현초 임시주거시설 점검")["status"] == "likely_relevant"
    assert classify_title_relevance("전국 학생 대상 공모전 개최")["status"] == "needs_review"
    assert len(AREA_QUERIES) == 24
    assert len(LOCALITY_QUERIES) == 4
    s = datetime(2026, 7, 16, 5, 0, tzinfo=KST)
    e = datetime(2026, 7, 17, 5, 0, tzinfo=KST)
    assert in_window(datetime(2026, 7, 16, 5, 0, tzinfo=KST), s, e)
    assert not in_window(datetime(2026, 7, 17, 5, 0, tzinfo=KST), s, e)
    # 7/16 05:00 KST = 7/15 13:00 PT → after:07-15 / 7/17 05:00 KST = 7/16 13:00 PT → before:07-17
    assert gnews_range_operator(s, e) == "after:2026-07-15 before:2026-07-17"
    print("self-test OK")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", help="보고일 YYYY-MM-DD (기본: 오늘)")
    parser.add_argument("--start", help="창 시작 'YYYY-MM-DD HH:MM' KST")
    parser.add_argument("--end", help="창 종료 'YYYY-MM-DD HH:MM' KST")
    parser.add_argument("--out-dir", default=".", help="저장 폴더")
    parser.add_argument("--coverage-roster", type=Path, help="검색할 매체 목록 Markdown 파일")
    parser.add_argument("--no-resolve", action="store_true", help="원문 URL 복원 생략")
    parser.add_argument("--time-budget", type=float, help="수집 전체 시간 예산(초). 넘기면 남은 요청을 생략하고 저장")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return
    if args.time_budget:
        TIME_BUDGET.start(args.time_budget)

    try:
        window_start, window_end = collection_window(args.date, args.start, args.end)
    except ValueError as error:
        parser.error(str(error))

    print(f"점검 창: {window_start:%Y-%m-%d %H:%M} ~ {window_end:%Y-%m-%d %H:%M} KST\n")
    source_audit = {}
    if args.coverage_roster is not None:
        if __name__ == "__main__" and not __package__:
            from promote_verified_candidates import read_coverage_domains
        else:
            from scripts.promote_verified_candidates import read_coverage_domains
        try:
            domains = read_coverage_domains(args.coverage_roster)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        articles, failures, checks, evidence = collect_with_sources(
            window_start, window_end, not args.no_resolve, domains
        )
        source_audit = {"source_checks": checks, "source_check_evidence": evidence}
    else:
        articles, failures = collect(window_start, window_end, resolve=not args.no_resolve)

    # 대기 뒤 재시도가 성공하면 오류 줄이 남지 않으므로, 실행이 느려진 이유를 로그에서 알 수 있게 합계를 적는다.
    for label, used in (("HTTP 429·503 대기", GOOGLE_BACKOFF_BUDGET_SECONDS - GOOGLE_THROTTLE.budget),
                        ("DNS 복구 대기", NETWORK_WAIT_BUDGET_SECONDS - NETWORK.budget)):
        if used > 0:
            print(f"[대기] {label} 합계 {used:g}초", file=sys.stderr)
    if TIME_BUDGET.skipped:
        print(f"[시간 예산] 수집 시간 예산({args.time_budget:g}초)을 넘겨 남은 요청을 생략했습니다.", file=sys.stderr)
    # 다시 수집해도 나아질 것이 없는 풀인지. 러너는 같은 점검 창의 재실행에서 complete인 풀만 다시 쓴다.
    complete = (not GOOGLE_THROTTLE.blocked and not TIME_BUDGET.skipped
                and all(failure["error"] == "100건 상한 도달" for failure in failures)
                and "failed" not in source_audit.get("source_checks", {}).values())
    out = {
        "window_start": f"{window_start:%Y-%m-%d %H:%M}",
        "window_end": f"{window_end:%Y-%m-%d %H:%M}",
        "collected_at": f"{datetime.now(KST):%Y-%m-%d %H:%M}",
        "engine": "google-news-rss",
        "complete": complete,
        "article_count": len(articles),
        "failures": failures,
        "articles": articles,
        **source_audit,
    }
    os.makedirs(args.out_dir, exist_ok=True)
    out_path = os.path.join(args.out_dir, "collected_articles.json")
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"\n저장: {out_path} ({len(articles)}건, 수집 실패 {len(failures)}건)")


if __name__ == "__main__":
    main()
