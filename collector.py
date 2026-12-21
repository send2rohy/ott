import csv
import html
import io
import http.client
import time
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor, as_completed


# ============================================================
# 설정
# ============================================================

NETFLIX_TSV_URL = (
    "https://www.netflix.com/tudum/top10/data/all-weeks-countries.tsv"
)

NETFLIX_KR_MOVIE_URL = (
    "https://www.netflix.com/tudum/top10/south-korea"
)

NETFLIX_KR_TV_URL = (
    "https://www.netflix.com/tudum/top10/south-korea/tv"
)

DISNEY_URL = "https://www.disneyplus.com/ko-kr"

COUPANG_URL = "https://www.coupangplay.com/catalog"

COUNTRY_CODE = "KR"

KEEP_DAYS = 30

RANKING_FILE = "ranking.json"
HISTORY_FILE = "history.json"
TMDB_DETAIL_FILE = "tmdb.json"
TMDB_SEARCH_CACHE_FILE = "tmdb_cache.json"

TMDB_SEARCH_CACHE_DAYS = 30
TMDB_DETAIL_CACHE_DAYS = 7

TMDB_API_KEY = os.environ.get("TMDB_API_KEY")

TMDB_LANGUAGE = "ko-KR"
TMDB_REGION = "KR"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0 Safari/537.36"
)

REQUEST_TIMEOUT = 20

# Disney 상세페이지 동시 요청
DISNEY_DETAIL_WORKERS = 10

# TMDB 검색 동시 요청
TMDB_SEARCH_WORKERS = 6

# Disney 후보
#
# 예전에는 60개로 캡을 걸어서, 앞부분에 영화/TV가 아닌 항목이
# 많이 섞여 있으면 10+10을 못 채우고 후보가 끊기는 문제가 있었다.
# 실제 페이지에서 찾은 entity 링크는 최대한 다 가져와서
# 10+10이 채워질 때까지 계속 시도한다.
DISNEY_CANDIDATE_LIMIT = 300

# Coupang 후보
#
# 동일한 이유로 한도를 크게 늘린다.
COUPANG_CANDIDATE_LIMIT = 300


# ============================================================
# 전역 캐시
# ============================================================

TMDB_CACHE = {
    "search": {},
    "translation": {},
}


# ============================================================
# 공통
# ============================================================

def now_utc():
    return datetime.now(timezone.utc)


def iso_now():
    return now_utc().isoformat()


def parse_iso(value):
    if not value:
        return None

    try:
        return datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )
    except Exception:
        return None


def is_cache_fresh(value, days):
    dt = parse_iso(value)

    if not dt:
        return False

    return (
        now_utc() - dt
        < timedelta(days=days)
    )


def load_json(filename, default):
    if not os.path.exists(filename):
        return default

    try:
        with open(
            filename,
            "r",
            encoding="utf-8",
        ) as f:
            return json.load(f)

    except Exception as e:
        print(
            f"[WARN] {filename} 읽기 실패: {e}"
        )

        return default


def save_json(filename, data):
    tmp = filename + ".tmp"

    try:
        with open(
            tmp,
            "w",
            encoding="utf-8",
        ) as f:

            json.dump(
                data,
                f,
                ensure_ascii=False,
                indent=2,
            )

        os.replace(
            tmp,
            filename,
        )

    except Exception as e:
        print(
            f"[WARN] {filename} 저장 실패: {e}"
        )


def clean_title(value):
    if not value:
        return ""

    value = html.unescape(
        str(value)
    )

    value = re.sub(
        r"[\u200b-\u200d\ufeff]",
        "",
        value,
    )

    value = re.sub(
        r"\s+",
        " ",
        value,
    )

    return value.strip(
        " \t\r\n|•·"
    )


def normalize_title(value):
    if not value:
        return ""

    value = clean_title(value).lower()

    return re.sub(
        r"[^0-9a-z가-힣]+",
        "",
        value,
    )


def normalize_compare(value):
    if not value:
        return ""

    value = clean_title(value).lower()

    value = re.sub(
        r"[^0-9a-z가-힣]+",
        " ",
        value,
    )

    value = re.sub(
        r"\s+",
        " ",
        value,
    )

    return value.strip()


def has_korean(value):
    if not value:
        return False

    return bool(
        re.search(
            r"[가-힣]",
            str(value),
        )
    )


def parse_rank(value):
    """
    Netflix TSV 순위 처리.

    실제 Netflix TSV에서는 weekly_rank가 사용될 수 있으므로
    rank / weekly_rank / rank_number를 모두 지원한다.
    """

    if value is None:
        return 999

    text = clean_title(value)

    if not text:
        return 999

    match = re.search(
        r"\d+",
        text,
    )

    if not match:
        return 999

    try:
        return int(
            match.group(0)
        )
    except Exception:
        return 999


# ============================================================
# HTTP
# ============================================================

def fetch_text(url, timeout=REQUEST_TIMEOUT):
    # Retry incomplete HTTP transfers; never parse a truncated TSV or API JSON.
    attempts = 3 if 'netflix.com/tudum/top10' in url else 1
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers={
            'User-Agent': USER_AGENT,
            'Accept-Language': 'ko-KR,ko;q=0.9,en;q=0.8',
            'Accept-Encoding': 'identity',
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return response.read().decode(response.headers.get_content_charset() or 'utf-8', errors='replace')
        except (http.client.IncompleteRead, TimeoutError, urllib.error.URLError):
            if attempt + 1 == attempts:
                raise
            time.sleep(attempt + 1)


def fetch_json(
    url,
    timeout=REQUEST_TIMEOUT,
):
    text = fetch_text(
        url,
        timeout,
    )

    return json.loads(text)


# ============================================================
# TMDB 캐시
# ============================================================

def load_tmdb_cache():
    global TMDB_CACHE

    data = load_json(
        TMDB_SEARCH_CACHE_FILE,
        {},
    )

    if not isinstance(
        data,
        dict,
    ):
        TMDB_CACHE = {
            "search": {},
            "translation": {},
        }

        return

    search = data.get(
        "search",
        {},
    )

    translation = data.get(
        "translation",
        {},
    )

    if not isinstance(
        search,
        dict,
    ):
        search = {}

    if not isinstance(
        translation,
        dict,
    ):
        translation = {}

    TMDB_CACHE = {
        "search": search,
        "translation": translation,
    }

    print(
        "[TMDB CACHE] "
        f"검색 {len(search)}개 / "
        f"번역 {len(translation)}개"
    )


def save_tmdb_cache():
    save_json(
        TMDB_SEARCH_CACHE_FILE,
        TMDB_CACHE,
    )


def cleanup_tmdb_cache():

    search = TMDB_CACHE.get(
        "search",
        {},
    )

    remove = []

    for key, value in search.items():

        if not isinstance(
            value,
            dict,
        ):
            remove.append(key)
            continue

        if not is_cache_fresh(
            value.get("cached_at"),
            TMDB_SEARCH_CACHE_DAYS,
        ):
            remove.append(key)

    for key in remove:
        search.pop(
            key,
            None,
        )

    translation = TMDB_CACHE.get(
        "translation",
        {},
    )

    remove = []

    for key, value in translation.items():

        if not isinstance(
            value,
            dict,
        ):
            remove.append(key)
            continue

        if not is_cache_fresh(
            value.get("cached_at"),
            TMDB_SEARCH_CACHE_DAYS,
        ):
            remove.append(key)

    for key in remove:
        translation.pop(
            key,
            None,
        )


# ============================================================
# TMDB API
# ============================================================

def tmdb_request(
    path,
    params=None,
):
    if not TMDB_API_KEY:
        return None

    params = dict(
        params or {}
    )

    params["api_key"] = TMDB_API_KEY

    url = (
        "https://api.themoviedb.org/3"
        + path
        + "?"
        + urllib.parse.urlencode(params)
    )

    try:

        return fetch_json(
            url
        )

    except Exception as e:

        print(
            f"[TMDB ERROR] "
            f"{path}: {e}"
        )

        return None


# ============================================================
# TMDB 제목 비교
# ============================================================

def tmdb_match_score(
    original_title,
    result,
):

    if not result:
        return 0

    original = normalize_compare(
        original_title
    )

    if not original:
        return 0

    candidates = []

    for key in (
        "title",
        "name",
        "original_title",
        "original_name",
    ):

        value = result.get(key)

        if value:
            candidates.append(
                normalize_compare(
                    value
                )
            )

    candidates = [
        x for x in candidates
        if x
    ]

    if not candidates:
        return 0

    best = 0

    for candidate in candidates:

        if candidate == original:

            best = max(
                best,
                100,
            )

            continue

        original_compact = (
            original.replace(
                " ",
                "",
            )
        )

        candidate_compact = (
            candidate.replace(
                " ",
                "",
            )
        )

        if (
            original_compact
            == candidate_compact
        ):

            best = max(
                best,
                98,
            )

            continue

        if (
            original_compact
            in candidate_compact
            or candidate_compact
            in original_compact
        ):

            best = max(
                best,
                88,
            )

            continue

        a = set(
            original.split()
        )

        b = set(
            candidate.split()
        )

        if a and b:

            overlap = len(
                a & b
            )

            total = max(
                len(a),
                len(b),
            )

            if total:

                score = int(
                    75
                    * overlap
                    / total
                )

                best = max(
                    best,
                    score,
                )

    popularity = result.get(
        "popularity",
        0,
    )

    try:
        popularity = float(
            popularity
        )
    except Exception:
        popularity = 0

    best += min(
        int(
            popularity / 200
        ),
        5,
    )

    return min(
        best,
        100,
    )


# ============================================================
# TMDB 검색
# ============================================================

def tmdb_search(
    endpoint,
    original_title,
    allowed_media_types=None,
):

    title = clean_title(
        original_title
    )

    if not title:
        return None

    normalized = normalize_compare(
        title
    )

    cache_key = (
        f"{endpoint}|"
        f"{normalized}|"
        f"{TMDB_LANGUAGE}|"
        f"{TMDB_REGION}"
    )

    cache = TMDB_CACHE.setdefault(
        "search",
        {},
    )

    cached = cache.get(
        cache_key
    )

    if isinstance(
        cached,
        dict,
    ):

        if is_cache_fresh(
            cached.get(
                "cached_at"
            ),
            TMDB_SEARCH_CACHE_DAYS,
        ):

            return cached.get(
                "result"
            )

    data = tmdb_request(
        endpoint,
        {
            "query": title,
            "language":
                TMDB_LANGUAGE,
            "region":
                TMDB_REGION,
            "include_adult":
                "false",
            "page": 1,
        },
    )

    best = None
    best_score = 0

    if data:

        results = data.get(
            "results",
            [],
        )

        # ------------------------------------------------
        # 중요:
        # /search/movie, /search/tv 응답에는 "media_type"
        # 필드가 아예 없다 (이건 /search/multi에만 있음).
        # 그래서 여기서 media_type으로 필터링하면
        # 넷플릭스처럼 media_type을 지정해서 호출하는
        # 모든 검색 결과가 통째로 걸러져 사라진다.
        #
        # /search/movie, /search/tv는 애초에 해당 타입만
        # 돌려주므로 별도 필터가 필요 없다.
        # ------------------------------------------------

        if (
            endpoint == "/search/multi"
            and allowed_media_types
        ):

            results = [
                x
                for x in results
                if x.get(
                    "media_type"
                )
                in allowed_media_types
            ]

        scored = []

        for result in results[:20]:

            if endpoint == "/search/multi":

                media_type = result.get(
                    "media_type"
                )

                if media_type not in (
                    "movie",
                    "tv",
                ):
                    continue

            score = tmdb_match_score(
                title,
                result,
            )

            scored.append(
                (
                    score,
                    result,
                )
            )

        scored.sort(
            key=lambda x: x[0],
            reverse=True,
        )

        if scored:

            best_score, best = (
                scored[0]
            )

    if best_score < 60:
        best = None

    cache[cache_key] = {
        "cached_at": iso_now(),
        "result": best,
        "score": best_score,
    }

    return best


def tmdb_find_match(
    original_title,
    media_type=None,
):

    if media_type == "movie":

        return tmdb_search(
            "/search/movie",
            original_title,
            {"movie"},
        )

    if media_type == "tv":

        return tmdb_search(
            "/search/tv",
            original_title,
            {"tv"},
        )

    return tmdb_search(
        "/search/multi",
        original_title,
        {"movie", "tv"},
    )


# ============================================================
# TMDB 번역
# ============================================================

def tmdb_translation_title(
    media_type,
    tmdb_id,
    fallback_title,
):

    if not media_type or not tmdb_id:
        return fallback_title

    cache_key = (
        f"{media_type}:{tmdb_id}"
    )

    cache = TMDB_CACHE.setdefault(
        "translation",
        {},
    )

    cached = cache.get(
        cache_key
    )

    if isinstance(
        cached,
        dict,
    ):

        if is_cache_fresh(
            cached.get(
                "cached_at"
            ),
            TMDB_SEARCH_CACHE_DAYS,
        ):

            return (
                cached.get(
                    "title"
                )
                or fallback_title
            )

    data = tmdb_request(
        f"/{media_type}/{tmdb_id}/translations"
    )

    title = fallback_title

    if data:

        translations = data.get(
            "translations",
            [],
        )

        korean = []

        for item in translations:

            if (
                item.get(
                    "iso_639_1"
                )
                != "ko"
            ):
                continue

            translated = (
                item.get(
                    "data",
                    {},
                ).get("title")
                or item.get(
                    "data",
                    {},
                ).get("name")
            )

            if translated:

                if (
                    item.get(
                        "iso_3166_1"
                    )
                    == "KR"
                ):

                    korean.insert(
                        0,
                        translated,
                    )

                else:

                    korean.append(
                        translated
                    )

        if korean:

            title = clean_title(
                korean[0]
            )

    cache[cache_key] = {
        "cached_at": iso_now(),
        "title": title,
    }

    return title


# ============================================================
# TMDB resolve
# ============================================================

def tmdb_resolve(
    original_title,
    media_type=None,
):

    original_title = clean_title(
        original_title
    )

    if not original_title:
        return None

    result = tmdb_find_match(
        original_title,
        media_type,
    )

    if not result:
        return None

    resolved_type = (
        media_type
        or result.get(
            "media_type"
        )
    )

    if resolved_type not in (
        "movie",
        "tv",
    ):
        return None

    tmdb_id = result.get(
        "id"
    )

    if not tmdb_id:
        return None

    if resolved_type == "movie":

        tmdb_title = (
            result.get(
                "title"
            )
        )

        tmdb_original_title = (
            result.get(
                "original_title"
            )
        )

        localized_title = (
            tmdb_title
            or tmdb_original_title
            or original_title
        )

    else:

        tmdb_title = (
            result.get(
                "name"
            )
        )

        tmdb_original_title = (
            result.get(
                "original_name"
            )
        )

        localized_title = (
            tmdb_title
            or tmdb_original_title
            or original_title
        )

    localized_title = clean_title(
        localized_title
    )

    if not has_korean(
        localized_title
    ):

        translated = (
            tmdb_translation_title(
                resolved_type,
                tmdb_id,
                localized_title,
            )
        )

        if translated:
            localized_title = (
                translated
            )

    return {
        "title":
            localized_title,

        "tmdb_id":
            tmdb_id,

        "media_type":
            resolved_type,

        "tmdb_title":
            tmdb_title,

        "tmdb_original_title":
            tmdb_original_title,
    }


# ============================================================
# Netflix
# ============================================================

class NetflixLinkParser(
    HTMLParser
):

    def __init__(self):

        super().__init__()

        self.current_href = None
        self.current_text = []
        self.items = []

    def handle_starttag(
        self,
        tag,
        attrs,
    ):

        if tag.lower() != "a":
            return

        attrs = dict(attrs)

        href = attrs.get(
            "href"
        )

        if (
            href
            and "/title/" in href
        ):

            self.current_href = href
            self.current_text = []

    def handle_data(
        self,
        data,
    ):

        if self.current_href:

            self.current_text.append(
                data
            )

    def handle_endtag(
        self,
        tag,
    ):

        if tag.lower() != "a":
            return

        if self.current_href:

            title = clean_title(
                "".join(
                    self.current_text
                )
            )

            if title:

                self.items.append(
                    (
                        self.current_href,
                        title,
                    )
                )

        self.current_href = None
        self.current_text = []


def get_netflix_korean_titles():

    result = {}

    for url in (
        NETFLIX_KR_MOVIE_URL,
        NETFLIX_KR_TV_URL,
    ):

        try:

            text = fetch_text(
                url
            )

        except Exception as e:

            print(
                "[Netflix KR] "
                f"페이지 실패: {e}"
            )

            continue

        parser = NetflixLinkParser()

        try:
            parser.feed(text)
        except Exception:
            continue

        for href, title in parser.items:

            if not has_korean(
                title
            ):
                continue

            key = normalize_compare(
                title
            )

            if key:
                result[key] = title

    return result


def netflix_fix_korean_title(
    title,
    korean_titles,
):

    if has_korean(title):
        return title

    key = normalize_compare(
        title
    )

    if key in korean_titles:
        return korean_titles[key]

    return title


def get_netflix_tsv():

    print(
        "[Netflix] 데이터 수집 중..."
    )

    korean_titles = (
        get_netflix_korean_titles()
    )

    try:

        text = fetch_text(
            NETFLIX_TSV_URL
        )

    except Exception as e:

        print(
            "[Netflix] TSV 실패:",
            e,
        )

        return []

    reader = csv.DictReader(
        io.StringIO(text),
        delimiter="\t",
    )

    rows = []

    for row in reader:

        country = (
            row.get(
                "country_name"
            )
            or row.get(
                "country"
            )
            or ""
        )

        if country.upper() not in (
            "SOUTH KOREA",
            "KOREA",
            "REPUBLIC OF KOREA",
        ):
            continue

        rows.append(row)

    if not rows:
        return []

    weeks = []

    for row in rows:

        week = (
            row.get("week")
            or row.get("week_date")
            or ""
        )

        if week:
            weeks.append(week)

    if not weeks:
        return []

    latest_week = max(
        weeks
    )

    latest = [
        row
        for row in rows
        if (
            row.get("week")
            or row.get("week_date")
            or ""
        ) == latest_week
    ]

    movies = []
    tv = []

    for row in latest:

        category = (
            row.get("category")
            or row.get("type")
            or ""
        ).lower()

        title = clean_title(
            row.get(
                "show_title"
            )
            or row.get(
                "title"
            )
            or row.get(
                "name"
            )
            or ""
        )

        if not title:
            continue

        # ----------------------------------------------------
        # 중요:
        # Netflix TSV는 weekly_rank를 사용하는 경우가 있다.
        # 기존 코드에서는 이 값을 읽지 않아 999가 발생했다.
        # ----------------------------------------------------

        rank = parse_rank(
            row.get("weekly_rank")
            or row.get("rank")
            or row.get("rank_number")
        )

        title = netflix_fix_korean_title(
            title,
            korean_titles,
        )

        item = {
            "rank": rank,
            "title": title,
            "original_title": title,
            "season_title":
                row.get(
                    "season_title"
                )
                or "",
            "platform": "Netflix",
            "week": latest_week,
        }

        if (
            category in (
                "film",
                "movie",
                "movies",
            )
            or "film" in category
            or "movie" in category
        ):

            movies.append(item)

        elif (
            category in (
                "tv",
                "series",
                "show",
            )
            or "tv" in category
            or "series" in category
        ):

            tv.append(item)

    movies.sort(
        key=lambda x: x["rank"]
    )

    tv.sort(
        key=lambda x: x["rank"]
    )

    movies = movies[:10]
    tv = tv[:10]

    result = []

    # --------------------------------------------------------
    # 영화
    # --------------------------------------------------------

    for item in movies:

        item["media_type"] = "movie"

        resolved = tmdb_resolve(
            item["original_title"],
            "movie",
        )

        if resolved:

            item.update(
                {
                    "title":
                        resolved["title"],

                    "tmdb_id":
                        resolved["tmdb_id"],

                    "media_type":
                        resolved["media_type"],

                    "tmdb_title":
                        resolved["tmdb_title"],

                    "tmdb_original_title":
                        resolved[
                            "tmdb_original_title"
                        ],
                }
            )

        else:

            item.update(
                {
                    "tmdb_id": None,
                    "tmdb_title": None,
                    "tmdb_original_title":
                        None,
                }
            )

        result.append(item)

    # --------------------------------------------------------
    # TV
    # --------------------------------------------------------

    for item in tv:

        item["media_type"] = "tv"

        resolved = tmdb_resolve(
            item["original_title"],
            "tv",
        )

        if resolved:

            item.update(
                {
                    "title":
                        resolved["title"],

                    "tmdb_id":
                        resolved["tmdb_id"],

                    "media_type":
                        resolved["media_type"],

                    "tmdb_title":
                        resolved["tmdb_title"],

                    "tmdb_original_title":
                        resolved[
                            "tmdb_original_title"
                        ],
                }
            )

        else:

            item.update(
                {
                    "tmdb_id": None,
                    "tmdb_title": None,
                    "tmdb_original_title":
                        None,
                }
            )

        result.append(item)

    print(
        f"[Netflix] 영화 "
        f"{len(movies)}개 / "
        f"TV {len(tv)}개 / "
        f"합계 {len(result)}개"
    )

    return result


# ============================================================
# Disney+
# ============================================================

class DisneyEntityParser(
    HTMLParser
):

    def __init__(self):

        super().__init__()

        self.items = []
        self.seen = set()

    def handle_starttag(
        self,
        tag,
        attrs,
    ):

        if tag.lower() != "a":
            return

        attrs = dict(attrs)

        href = attrs.get(
            "href"
        )

        if not href:
            return

        if (
            "/browse/entity-"
            not in href
        ):
            return

        href = html.unescape(
            href
        )

        if href in self.seen:
            return

        self.seen.add(
            href
        )

        self.items.append(
            href
        )


class DisneyDetailParser(
    HTMLParser
):

    def __init__(self):

        super().__init__()

        self.h1 = []
        self.meta_title = []
        self.meta_og = []
        self.meta_twitter = []

        self.in_h1 = False

    def handle_starttag(
        self,
        tag,
        attrs,
    ):

        attrs = dict(attrs)

        if tag.lower() == "h1":

            self.in_h1 = True

            return

        if tag.lower() != "meta":
            return

        name = (
            attrs.get(
                "name"
            )
            or ""
        ).lower()

        prop = (
            attrs.get(
                "property"
            )
            or ""
        ).lower()

        content = (
            attrs.get(
                "content"
            )
            or ""
        )

        if not content:
            return

        if prop == "og:title":

            self.meta_og.append(
                content
            )

        elif prop == "twitter:title":

            self.meta_twitter.append(
                content
            )

        elif name == "title":

            self.meta_title.append(
                content
            )

    def handle_data(
        self,
        data,
    ):

        if self.in_h1:

            self.h1.append(
                data
            )

    def handle_endtag(
        self,
        tag,
    ):

        if tag.lower() == "h1":

            self.in_h1 = False


def disney_is_metadata(
    title
):

    title = clean_title(
        title
    )

    if not title:
        return True

    bad = {
        "오스트레일리아",
        "대한민국",
        "미국",
        "한국",
        "일본",
        "영국",
        "프랑스",
        "독일",
        "캐나다",
        "호주",
        "new",
        "신규",
        "더보기",
        "검색",
        "로그인",
        "회원가입",
        "disney+",
        "disney plus",
    }

    if title.lower() in bad:
        return True

    if re.fullmatch(
        r"\d{1,2}",
        title,
    ):
        return True

    if re.fullmatch(
        r"new",
        title,
        re.I,
    ):
        return True

    return False


def disney_is_bad_title(
    title
):

    title = clean_title(
        title
    )

    if not title:
        return True

    if disney_is_metadata(
        title
    ):
        return True

    return False


def choose_disney_title(
    candidates
):

    for title in candidates:

        title = clean_title(
            title
        )

        if disney_is_bad_title(
            title
        ):
            continue

        title = re.sub(
            r"\s+(NEW|New)$",
            "",
            title,
            flags=re.I,
        )

        title = clean_title(
            title
        )

        if not disney_is_bad_title(
            title
        ):

            return title

    return ""


def get_disney_detail_title(
    href
):

    try:

        text = fetch_text(
            href
        )

    except Exception:

        return ""

    parser = DisneyDetailParser()

    try:
        parser.feed(text)
    except Exception:
        return ""

    candidates = []

    if parser.h1:

        candidates.append(
            "".join(
                parser.h1
            )
        )

    candidates.extend(
        parser.meta_og
    )

    candidates.extend(
        parser.meta_twitter
    )

    candidates.extend(
        parser.meta_title
    )

    match = re.search(
        r"<title[^>]*>(.*?)</title>",
        text,
        flags=re.I | re.S,
    )

    if match:

        candidates.append(
            html.unescape(
                re.sub(
                    r"<[^>]+>",
                    "",
                    match.group(1),
                )
            )
        )

    return choose_disney_title(
        candidates
    )


def get_disney_detail_safe(
    href
):

    title = get_disney_detail_title(
        href
    )

    return (
        href,
        title,
    )


# ============================================================
# Disney+ 보충 (TMDB Discover)
#
# 디즈니+ 홈페이지에서 정적으로 얻을 수 있는 항목은
# "오늘 한국의 TOP 10" 10개(영화/시리즈 혼합)가 사실상 전부다.
# 그 아래 캐러셀들은 <a href="entity-..."> 링크 없이
# JS로만 렌더링되기 때문에 후보 URL 자체가 늘어나지 않는다.
#
# 그래서 entity 링크만으로 영화 10 + TV 10을 못 채우면,
# TMDB Discover API(with_watch_providers=디즈니+, watch_region=KR)로
# 부족한 만큼 인기순으로 채운다.
#
# 주의: 이 보충분은 "오늘의 실시간 랭킹"이 아니라
# "TMDB 기준 한국 디즈니+ 인기작" 목록이다.
# ============================================================

DISNEY_TMDB_PROVIDER_ID = 337


def disney_discover_fill(
    media_type,
    exclude_ids,
    needed,
):

    if needed <= 0:
        return []

    endpoint = (
        "/discover/movie"
        if media_type == "movie"
        else "/discover/tv"
    )

    result = []

    for page in range(1, 4):

        data = tmdb_request(
            endpoint,
            {
                "language":
                    TMDB_LANGUAGE,

                "watch_region":
                    TMDB_REGION,

                "with_watch_providers":
                    DISNEY_TMDB_PROVIDER_ID,

                "sort_by":
                    "popularity.desc",

                "page": page,
            },
        )

        if not data:
            break

        page_results = data.get(
            "results",
            [],
        )

        if not page_results:
            break

        for entry in page_results:

            tmdb_id = entry.get(
                "id"
            )

            if (
                not tmdb_id
                or tmdb_id in exclude_ids
            ):
                continue

            if media_type == "movie":

                title = (
                    entry.get("title")
                    or entry.get(
                        "original_title"
                    )
                    or ""
                )

            else:

                title = (
                    entry.get("name")
                    or entry.get(
                        "original_name"
                    )
                    or ""
                )

            title = clean_title(
                title
            )

            if not title:
                continue

            if not has_korean(
                title
            ):

                translated = (
                    tmdb_translation_title(
                        media_type,
                        tmdb_id,
                        title,
                    )
                )

                if translated:
                    title = translated

            exclude_ids.add(
                tmdb_id
            )

            result.append(
                {
                    "rank": 0,

                    "title": title,

                    "original_title":
                        title,

                    "season_title":
                        "",

                    "platform":
                        "Disney+",

                    "category":
                        media_type,

                    "media_type":
                        media_type,

                    "tmdb_id":
                        tmdb_id,

                    "tmdb_title":
                        entry.get("title")
                        or entry.get("name"),

                    "tmdb_original_title":
                        entry.get(
                            "original_title"
                        )
                        or entry.get(
                            "original_name"
                        ),

                    "source":
                        "tmdb_popular",
                }
            )

            if (
                len(result)
                >= needed
            ):
                return result

        if len(page_results) < 20:
            break

    return result


def get_disney():

    print(
        "[Disney+] 데이터 수집 중..."
    )

    try:

        text = fetch_text(
            DISNEY_URL
        )

    except Exception as e:

        print(
            "[Disney+] 페이지 실패:",
            e,
        )

        return []

    parser = DisneyEntityParser()

    try:
        parser.feed(text)
    except Exception:
        return []

    # --------------------------------------------------------
    # 중요:
    # 기존 코드는 여기서 result가 10개가 되면 종료했다.
    #
    # 그러면 영화 5개 + TV 5개가 먼저 잡혔을 때
    # 전체 수집이 끝나버린다.
    #
    # 이제는 60개까지 후보를 확보한다.
    # --------------------------------------------------------

    candidate_urls = []

    for href in parser.items:

        full_url = urllib.parse.urljoin(
            DISNEY_URL,
            href,
        )

        if full_url in candidate_urls:
            continue

        candidate_urls.append(
            full_url
        )

        if (
            len(candidate_urls)
            >= DISNEY_CANDIDATE_LIMIT
        ):
            break

    print(
        f"[Disney+] 후보 URL "
        f"{len(candidate_urls)}개"
    )

    # --------------------------------------------------------
    # Disney 상세페이지 병렬 수집
    # --------------------------------------------------------

    detail_results = []

    with ThreadPoolExecutor(
        max_workers=DISNEY_DETAIL_WORKERS
    ) as executor:

        futures = [
            executor.submit(
                get_disney_detail_safe,
                href,
            )
            for href in candidate_urls
        ]

        for future in as_completed(
            futures
        ):

            try:

                href, title = (
                    future.result()
                )

                if title:

                    detail_results.append(
                        (
                            href,
                            title,
                        )
                    )

            except Exception:
                continue

    # --------------------------------------------------------
    # URL 순서를 유지한다.
    # --------------------------------------------------------

    title_map = {}

    for href, title in detail_results:

        if href not in title_map:

            title_map[href] = title

    candidates = []
    seen = set()

    for href in candidate_urls:

        title = title_map.get(
            href,
            "",
        )

        title = clean_title(
            title
        )

        if disney_is_bad_title(
            title
        ):
            continue

        key = normalize_compare(
            title
        )

        if not key or key in seen:
            continue

        seen.add(key)

        candidates.append(
            title
        )

    print(
        f"[Disney+] 제목 후보 "
        f"{len(candidates)}개"
    )

    # --------------------------------------------------------
    # TMDB 분류
    #
    # 영화 10개 / TV 10개를 각각 채운다.
    # --------------------------------------------------------

    movies = []
    tv = []

    # 같은 TMDB 작품 중복 방지
    seen_tmdb = set()

    # --------------------------------------------------------
    # TMDB 검색
    #
    # 무작정 60개를 전부 검색하지 않고
    # 영화 10 + TV 10이 채워지면 종료한다.
    # --------------------------------------------------------

    for title in candidates:

        if (
            len(movies) >= 10
            and len(tv) >= 10
        ):
            break

        resolved = tmdb_resolve(
            title,
            None,
        )

        if not resolved:
            continue

        media_type = resolved.get(
            "media_type"
        )

        tmdb_id = resolved.get(
            "tmdb_id"
        )

        if media_type not in (
            "movie",
            "tv",
        ):
            continue

        unique_key = (
            f"{media_type}:"
            f"{tmdb_id}"
        )

        if unique_key in seen_tmdb:
            continue

        seen_tmdb.add(
            unique_key
        )

        item = {
            "rank": 0,

            "title":
                resolved.get(
                    "title"
                )
                or title,

            "original_title":
                title,

            "season_title":
                "",

            "platform":
                "Disney+",

            "category":
                media_type,

            "media_type":
                media_type,

            "tmdb_id":
                tmdb_id,

            "tmdb_title":
                resolved.get(
                    "tmdb_title"
                ),

            "tmdb_original_title":
                resolved.get(
                    "tmdb_original_title"
                ),

            "source":
                "top10",
        }

        if media_type == "movie":

            if len(movies) < 10:

                movies.append(
                    item
                )

        elif media_type == "tv":

            if len(tv) < 10:

                tv.append(
                    item
                )

    # --------------------------------------------------------
    # 부족분 보충 (TMDB Discover)
    #
    # "오늘 한국의 TOP 10" 페이지에 실린 entity 링크는
    # 영화/시리즈를 합쳐서 10개뿐이라, 이것만으로는
    # 영화 10 + TV 10을 채울 수 없는 경우가 대부분이다.
    # 부족한 만큼 TMDB 인기순으로 채운다.
    # --------------------------------------------------------

    if len(movies) < 10 or len(tv) < 10:

        print(
            "[Disney+] Top10 후보만으로 "
            "10+10을 못 채워 TMDB 인기작으로 보충..."
        )

        existing_ids = {
            item.get("tmdb_id")
            for item in movies + tv
            if item.get("tmdb_id")
        }

        if len(movies) < 10:

            movies.extend(
                disney_discover_fill(
                    "movie",
                    existing_ids,
                    10 - len(movies),
                )
            )

        if len(tv) < 10:

            tv.extend(
                disney_discover_fill(
                    "tv",
                    existing_ids,
                    10 - len(tv),
                )
            )

    # --------------------------------------------------------
    # 순위 부여
    # --------------------------------------------------------

    for index, item in enumerate(
        movies,
        start=1,
    ):

        item["rank"] = index

    for index, item in enumerate(
        tv,
        start=1,
    ):

        item["rank"] = index

    result = (
        movies
        + tv
    )

    print(
        f"[Disney+] 영화 "
        f"{len(movies)}개 / "
        f"TV {len(tv)}개 / "
        f"합계 {len(result)}개"
    )

    return result


# ============================================================
# Coupang Play
# ============================================================

COUPANG_BAD_TITLES = {
    "쿠팡플레이",
    "coupang play",
    "로그인",
    "회원가입",
    "검색",
    "더보기",
    "무료체험",
    "무료 체험",
    "모바일히어로",
    "오토플레이",
    "메인예고",
    "예고편",
    "티저",
    "하이라이트",
    "클립",
    "비하인드",
    "인터뷰",
}


def coupang_is_bad_title(
    title
):

    title = clean_title(
        title
    )

    if not title:
        return True

    if title.lower() in {
        x.lower()
        for x in COUPANG_BAD_TITLES
    }:
        return True

    patterns = [
        r"^메인\s*예고",
        r"^예고편",
        r"^티저",
        r"^하이라이트",
        r"^오토\s*플레이",
        r"^모바일\s*히어로",
        r"^로그인",
        r"^회원가입",
        r"^무료\s*체험",
        r"^더보기",
    ]

    for pattern in patterns:

        if re.search(
            pattern,
            title,
            re.I,
        ):
            return True

    return len(title) < 2


def extract_coupang_json_titles(
    text
):

    patterns = [
        r'"title"\s*:\s*"([^"]+)"',
        r'"name"\s*:\s*"([^"]+)"',
        r'"contentTitle"\s*:\s*"([^"]+)"',
        r'"displayName"\s*:\s*"([^"]+)"',
    ]

    result = []
    seen = set()

    for pattern in patterns:

        for match in re.finditer(
            pattern,
            text,
            flags=re.I,
        ):

            title = clean_title(
                match.group(1)
            )

            if coupang_is_bad_title(
                title
            ):
                continue

            key = normalize_compare(
                title
            )

            if not key or key in seen:
                continue

            seen.add(key)

            result.append(
                title
            )

            if (
                len(result)
                >= COUPANG_CANDIDATE_LIMIT
            ):
                return result

    return result


def get_coupang():

    print(
        "[Coupang Play] 데이터 수집 중..."
    )

    try:

        text = fetch_text(
            COUPANG_URL
        )

    except Exception as e:

        print(
            "[Coupang Play] 실패:",
            e,
        )

        return []

    titles = extract_coupang_titles(
        text
    )

    print(
        f"[Coupang Play] 후보 "
        f"{len(titles)}개"
    )

    movies = []
    tv = []

    seen_tmdb = set()

    # --------------------------------------------------------
    # 영화/TV를 분리해서 각각 10개를 확보한다.
    # --------------------------------------------------------

    for title in titles:

        if (
            len(movies) >= 10
            and len(tv) >= 10
        ):
            break

        resolved = tmdb_resolve(
            title,
            None,
        )

        if not resolved:
            continue

        media_type = resolved.get(
            "media_type"
        )

        tmdb_id = resolved.get(
            "tmdb_id"
        )

        if media_type not in (
            "movie",
            "tv",
        ):
            continue

        unique_key = (
            f"{media_type}:"
            f"{tmdb_id}"
        )

        if unique_key in seen_tmdb:
            continue

        seen_tmdb.add(
            unique_key
        )

        item = {
            "rank": 0,

            "title":
                resolved.get(
                    "title"
                )
                or title,

            "original_title":
                title,

            "season_title":
                "",

            "platform":
                "Coupang Play",

            "category":
                media_type,

            "media_type":
                media_type,

            "tmdb_id":
                tmdb_id,

            "tmdb_title":
                resolved.get(
                    "tmdb_title"
                ),

            "tmdb_original_title":
                resolved.get(
                    "tmdb_original_title"
                ),
        }

        if media_type == "movie":

            if len(movies) < 10:

                movies.append(
                    item
                )

        elif media_type == "tv":

            if len(tv) < 10:

                tv.append(
                    item
                )

    for index, item in enumerate(
        movies,
        start=1,
    ):

        item["rank"] = index

    for index, item in enumerate(
        tv,
        start=1,
    ):

        item["rank"] = index

    result = (
        movies
        + tv
    )

    print(
        f"[Coupang Play] 영화 "
        f"{len(movies)}개 / "
        f"TV {len(tv)}개 / "
        f"합계 {len(result)}개"
    )

    return result


# ============================================================
# TMDB 상세정보
# ============================================================

def load_tmdb_details():

    data = load_json(
        TMDB_DETAIL_FILE,
        {},
    )

    return (
        data
        if isinstance(data, dict)
        else {}
    )


def save_tmdb_details(
    data
):

    save_json(
        TMDB_DETAIL_FILE,
        data,
    )


def tmdb_get_detail(
    media_type,
    tmdb_id,
):

    if not media_type or not tmdb_id:
        return None

    data = tmdb_request(
        f"/{media_type}/{tmdb_id}",
        {
            "language":
                TMDB_LANGUAGE,

            "append_to_response":
                "credits,videos",
        },
    )

    if not data:
        return None

    if media_type == "movie":

        title = (
            data.get("title")
            or data.get(
                "original_title"
            )
        )

        original_title = (
            data.get(
                "original_title"
            )
        )

        release_date = (
            data.get(
                "release_date"
            )
        )

    else:

        title = (
            data.get("name")
            or data.get(
                "original_name"
            )
        )

        original_title = (
            data.get(
                "original_name"
            )
        )

        release_date = (
            data.get(
                "first_air_date"
            )
        )

    genres = []

    for genre in data.get(
        "genres",
        [],
    ):

        name = genre.get(
            "name"
        )

        if name:
            genres.append(
                name
            )

    runtime = data.get(
        "runtime"
    )

    if not runtime:

        runtimes = data.get(
            "episode_run_time",
            [],
        )

        if runtimes:
            runtime = runtimes[0]

    directors = []

    credits = data.get(
        "credits",
        {},
    )

    for crew in credits.get(
        "crew",
        [],
    ):

        if crew.get(
            "job"
        ) == "Director":

            name = crew.get(
                "name"
            )

            if name:
                directors.append(
                    name
                )

    cast = []

    for person in credits.get(
        "cast",
        [],
    )[:10]:

        name = person.get(
            "name"
        )

        if name:
            cast.append(
                name
            )

    trailer_key = ""

    videos = data.get(
        "videos",
        {},
    )

    for video in videos.get(
        "results",
        [],
    ):

        if (
            video.get("site")
            == "YouTube"
            and video.get("type")
            in (
                "Trailer",
                "Teaser",
            )
        ):

            trailer_key = (
                video.get("key")
                or ""
            )

            if (
                video.get("type")
                == "Trailer"
            ):
                break

    return {
        "id":
            data.get("id"),

        "media_type":
            media_type,

        "title":
            title,

        "original_title":
            original_title,

        "poster_path":
            data.get(
                "poster_path"
            ),

        "backdrop_path":
            data.get(
                "backdrop_path"
            ),

        "vote_average":
            data.get(
                "vote_average"
            ),

        "vote_count":
            data.get(
                "vote_count"
            ),

        "release_date":
            release_date,

        "genres":
            genres,

        "runtime":
            runtime,

        "overview":
            data.get(
                "overview"
            ),

        "director":
            directors,

        "cast":
            cast,

        "trailer_key":
            trailer_key,

        "homepage":
            data.get(
                "homepage"
            ),
    }


def detail_needs_refresh(
    item,
    old_item,
):
    """
    캐시된 TMDB 상세정보를 그대로 쓸지, 다시 요청할지 결정한다.

    다음 중 하나라도 해당하면 캐시가 '신선'해도 다시 요청한다:
    - 캐시 자체가 없거나 만료된 경우
    - trailer_key(예고편)를 아직 못 찾은 경우
    - 넷플릭스 항목인데 title이 아직 한글이 아닌 경우
      (다음 실행에서 한글 매칭이 성공할 수 있으므로 계속 재시도)

    그 외에는 불필요한 TMDB 요청을 줄이기 위해 캐시를 그대로 쓴다.
    """

    if not isinstance(
        old_item,
        dict,
    ):
        return True

    if not is_cache_fresh(
        old_item.get(
            "cached_at"
        ),
        TMDB_DETAIL_CACHE_DAYS,
    ):
        return True

    if not old_item.get(
        "trailer_key"
    ):
        return True

    if (
        item.get("platform")
        == "Netflix"
        and not has_korean(
            item.get("title")
        )
    ):
        return True

    return False


def update_tmdb_details(
    items
):

    old = load_tmdb_details()

    result = dict(old)

    # --------------------------------------------------------
    # 같은 작품은 한 번만 상세정보 요청
    # --------------------------------------------------------

    targets = {}

    for item in items:

        media_type = item.get(
            "media_type"
        )

        tmdb_id = item.get(
            "tmdb_id"
        )

        if not media_type or not tmdb_id:
            continue

        key = (
            f"{media_type}:"
            f"{tmdb_id}"
        )

        if key not in targets:

            targets[key] = (
                media_type,
                tmdb_id,
                item,
            )

    for key, (
        media_type,
        tmdb_id,
        item,
    ) in targets.items():

        old_item = result.get(
            key
        )

        if not detail_needs_refresh(
            item,
            old_item,
        ):

            if item.get("title"):

                old_item["title"] = (
                    item["title"]
                )

            result[key] = old_item

            continue

        detail = tmdb_get_detail(
            media_type,
            tmdb_id,
        )

        if detail:

            detail["cached_at"] = (
                iso_now()
            )

            if item.get("title"):

                detail["title"] = (
                    item["title"]
                )

            result[key] = detail

        elif isinstance(
            old_item,
            dict,
        ):

            result[key] = old_item

    save_tmdb_details(
        result
    )

    return result


# ============================================================
# 랭킹 비교
# ============================================================

def same_content(
    a,
    b,
):
    # A Netflix series can occupy multiple ranks with different seasons.
    if a.get('platform') == b.get('platform') == 'Netflix' and a.get('media_type') == b.get('media_type') == 'tv':
        if normalize_compare(a.get('original_title')) == normalize_compare(b.get('original_title')):
            return True
        if a.get('season_title') or b.get('season_title'):
            return False


    if (
        a.get("platform")
        and b.get("platform")
        and a.get("platform")
        != b.get("platform")
    ):
        return False

    if (
        a.get("media_type")
        and b.get("media_type")
        and a.get("media_type")
        != b.get("media_type")
    ):
        return False

    a_id = a.get(
        "tmdb_id"
    )

    b_id = b.get(
        "tmdb_id"
    )

    if (
        a_id
        and b_id
        and str(a_id)
        == str(b_id)
    ):
        return True

    for key in (
        "original_title",
        "tmdb_original_title",
        "title",
        "tmdb_title",
    ):

        av = normalize_compare(
            a.get(key)
        )

        bv = normalize_compare(
            b.get(key)
        )

        if av and bv and av == bv:
            return True

    return False


def find_previous_rank(
    item,
    previous_items,
):

    for previous in previous_items:

        if same_content(
            item,
            previous,
        ):

            return previous.get(
                "rank"
            )

    return None


def calculate_changes(
    current,
    previous,
):

    for item in current:

        old_rank = (
            find_previous_rank(
                item,
                previous,
            )
        )

        item["previous_rank"] = (
            old_rank
        )

        if old_rank is None:

            item["change"] = "NEW"

        else:

            current_rank = item.get(
                "rank"
            )

            if current_rank is None:

                item["change"] = 0

            else:

                item["change"] = (
                    old_rank
                    - current_rank
                )


# ============================================================
# 날짜 / history
# ============================================================

def korea_now():

    return datetime.now(
        timezone(
            timedelta(hours=9)
        )
    )


def today_string():

    return korea_now().strftime(
        "%Y-%m-%d"
    )


def cleanup_history(
    history
):

    cutoff = (
        korea_now()
        - timedelta(
            days=KEEP_DAYS
        )
    )

    result = []

    for entry in history:

        date_value = entry.get(
            "date"
        )

        if not date_value:
            continue

        try:

            dt = datetime.strptime(
                date_value,
                "%Y-%m-%d",
            ).replace(
                tzinfo=timezone(
                    timedelta(hours=9)
                )
            )

        except Exception:
            continue

        if dt >= cutoff:

            result.append(
                entry
            )

    return result


# ============================================================
# 출력
# ============================================================

def print_platform(
    items,
    platform,
):

    platform_items = [
        x
        for x in items
        if x.get("platform")
        == platform
    ]

    print()

    print(
        f"========== {platform} =========="
    )

    movies = [
        x
        for x in platform_items
        if x.get("media_type")
        == "movie"
    ]

    tv = [
        x
        for x in platform_items
        if x.get("media_type")
        == "tv"
    ]

    print(
        f"[영화] {len(movies)}개"
    )

    for item in movies:

        print(
            f"{item.get('rank', ''):>2} | "
            f"{item.get('title', '')} | "
            f"{item.get('change', '')}"
        )

    print(
        f"[TV] {len(tv)}개"
    )

    for item in tv:

        print(
            f"{item.get('rank', ''):>2} | "
            f"{item.get('title', '')} | "
            f"{item.get('change', '')}"
        )


# ============================================================
# MAIN
# ============================================================

# Public HTML tables and catalog cards (December 2026 layout).
class NetflixTableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cell = False
        self.capture = None
        self.rank = ''
        self.title = ''
        self.rows = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'td' and a.get('data-uia') == 'top10-table-row-title':
            self.cell = True
            self.rank = self.title = ''
        elif self.cell and tag == 'span' and 'rank' in a.get('class', '').split():
            self.capture = 'rank'
        elif self.cell and tag == 'button':
            self.capture = 'title'

    def handle_data(self, data):
        if self.capture == 'rank':
            self.rank += data
        elif self.capture == 'title':
            self.title += data

    def handle_endtag(self, tag):
        if tag in ('span', 'button'):
            self.capture = None
        if tag == 'td' and self.cell:
            title = clean_title(self.title)
            rank = parse_rank(self.rank)
            if title and 1 <= rank <= 10:
                self.rows.append((rank, title))
            self.cell = False


def netflix_public_table(url, media_type):
    try:
        markup = fetch_text(url)
    except http.client.IncompleteRead as exc:
        # HTML only: usable if all ten explicit rank cells were received.
        markup = exc.partial.decode('utf-8', errors='replace')
    except Exception as exc:
        print('[Netflix table] failed:', type(exc).__name__)
        return []
    parser = NetflixTableParser()
    parser.feed(markup)
    by_rank = dict(parser.rows)
    if set(by_rank) != set(range(1, 11)):
        return []
    result = []
    for rank, title in sorted(by_rank.items()):
        base_title, season = title, ''
        if media_type == 'tv':
            match = re.search(r':\s*((?:Season|Part|Limited Series)\b.*|Season\d+.*)$', title, re.I)
            if match:
                base_title = title[:match.start()].strip()
                season = match.group(1).strip()
        item = {'rank': rank, 'title': base_title, 'original_title': title,
                'season_title': season, 'platform': 'Netflix', 'media_type': media_type,
                'category': media_type, 'source': 'netflix_top10'}
        resolved = tmdb_resolve(base_title, media_type)
        # Only attach metadata when the source title matches an actual TMDB title.
        # Do not turn a fuzzy match into a different displayed work.
        if resolved and normalize_title(base_title) in {
            normalize_title(resolved.get('tmdb_title')),
            normalize_title(resolved.get('tmdb_original_title')),
            normalize_title(resolved.get('title')),
        }:
            item.update(resolved)
        result.append(item)
    return result


def get_netflix():
    print('[Netflix] official Korea TOP10 tables')
    movies = netflix_public_table(NETFLIX_KR_MOVIE_URL, 'movie')
    tv = netflix_public_table(NETFLIX_KR_TV_URL, 'tv')
    if len(movies) != 10 or len(tv) != 10:
        backup = get_netflix_tsv()
        if len(movies) != 10:
            movies = [x for x in backup if x.get('media_type') == 'movie']
        if len(tv) != 10:
            tv = [x for x in backup if x.get('media_type') == 'tv']
    print(f'[Netflix] movies={len(movies)}, tv={len(tv)}')
    return movies + tv


class CoupangCatalogParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.top = False
        self.capture = False
        self.name = ''
        self.top_titles = []
        self.other_titles = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'a' and '/content/' in a.get('href', ''):
            self.active = True
            self.top = 'OpenTop20Carousel' in a.get('class', '')
            self.name = a.get('title', '')
        elif self.active and tag == 'span' and 'accessibleTitle' in a.get('class', ''):
            self.capture = True
            self.name = ''
        elif self.active and tag == 'img' and not self.name:
            self.name = a.get('alt', '')

    def handle_data(self, data):
        if self.capture:
            self.name += data

    def handle_endtag(self, tag):
        if tag == 'span':
            self.capture = False
        if tag == 'a' and self.active:
            title = clean_title(self.name)
            if not coupang_is_bad_title(title):
                (self.top_titles if self.top else self.other_titles).append(title)
            self.active = self.capture = False


def extract_coupang_titles(text):
    parser = CoupangCatalogParser()
    parser.feed(text)
    # Prefer the public weekly TOP20 carousel, then catalog order.
    candidates = parser.top_titles + parser.other_titles
    if not candidates:
        candidates = extract_coupang_json_titles(text)
    result = []
    seen = set()
    for title in candidates:
        key = normalize_compare(title)
        if key and key not in seen:
            seen.add(key)
            result.append(title)
    return result[:COUPANG_CANDIDATE_LIMIT]


def main():

    print("=" * 60)

    print(
        "OTT RANKING COLLECTOR"
    )

    print("=" * 60)

    if not TMDB_API_KEY:

        print(
            "[ERROR] "
            "TMDB_API_KEY가 설정되어 있지 않습니다."
        )

        sys.exit(1)

    # --------------------------------------------------------
    # 캐시
    # --------------------------------------------------------

    load_tmdb_cache()

    cleanup_tmdb_cache()

    # --------------------------------------------------------
    # Netflix
    # --------------------------------------------------------

    netflix = get_netflix()

    # --------------------------------------------------------
    # Disney+
    # --------------------------------------------------------

    disney = get_disney()

    # --------------------------------------------------------
    # Coupang Play
    # --------------------------------------------------------

    coupang = get_coupang()

    # --------------------------------------------------------
    # 전체 데이터
    # --------------------------------------------------------

    current = (
        netflix
        + disney
        + coupang
    )

    # --------------------------------------------------------
    # TMDB 상세정보
    # --------------------------------------------------------

    print()

    print(
        "[TMDB] 상세정보 업데이트..."
    )

    tmdb_details = (
        update_tmdb_details(
            current
        )
    )

    # --------------------------------------------------------
    # 이전 ranking
    # --------------------------------------------------------

    old_ranking = load_json(
        RANKING_FILE,
        {},
    )

    if isinstance(
        old_ranking,
        dict,
    ):

        previous_items = (
            old_ranking.get(
                "items",
                [],
            )
        )

    elif isinstance(
        old_ranking,
        list,
    ):

        previous_items = old_ranking

    else:

        previous_items = []

    if not isinstance(
        previous_items,
        list,
    ):
        previous_items = []

    # --------------------------------------------------------
    # 변경 순위 계산
    # --------------------------------------------------------

    calculate_changes(
        current,
        previous_items,
    )

    # Keep each category's last known list only when its new collection is empty.
    # Explicit visible date on retained items prevents claiming they are current.
    previous_date = old_ranking.get('date', '') if isinstance(old_ranking, dict) else ''
    for item in current:
        item['collected_date'] = today_string()
    for platform in ('Netflix', 'Disney+', 'Coupang Play'):
        for media_type in ('movie', 'tv'):
            if any(x.get('platform') == platform and x.get('media_type') == media_type for x in current):
                continue
            for previous in previous_items:
                if previous.get('platform') != platform or previous.get('media_type') != media_type:
                    continue
                item = dict(previous)
                date = item.get('collected_date') or previous_date
                if not date:
                    continue
                title = item.get('fresh_title') or item.get('title', '')
                item.update({'title': f'{title} (이전 자료 {date})', 'fresh_title': title,
                             'collected_date': date, 'stale': True, 'change': 0})
                current.append(item)

    # --------------------------------------------------------
    # 플랫폼별 정렬
    # --------------------------------------------------------

    platform_order = [
        "Netflix",
        "Disney+",
        "Coupang Play",
    ]

    final_items = []

    for platform in platform_order:

        platform_items = [
            x
            for x in current
            if x.get("platform")
            == platform
        ]

        movies = sorted(
            [
                x
                for x in platform_items
                if x.get("media_type")
                == "movie"
            ],
            key=lambda x: x.get(
                "rank",
                999,
            ),
        )

        tv = sorted(
            [
                x
                for x in platform_items
                if x.get("media_type")
                == "tv"
            ],
            key=lambda x: x.get(
                "rank",
                999,
            ),
        )

        final_items.extend(
            movies[:10]
        )

        final_items.extend(
            tv[:10]
        )

    # --------------------------------------------------------
    # ranking.json
    # --------------------------------------------------------

    ranking_data = {
        "date":
            today_string(),

        "items":
            final_items,
    }

    save_json(
        RANKING_FILE,
        ranking_data,
    )

    # --------------------------------------------------------
    # history
    # --------------------------------------------------------

    history = load_json(
        HISTORY_FILE,
        [],
    )

    if not isinstance(
        history,
        list,
    ):
        history = []

    history = cleanup_history(
        history
    )

    history.append(
        ranking_data
    )

    save_json(
        HISTORY_FILE,
        history,
    )

    # --------------------------------------------------------
    # TMDB cache 저장
    # --------------------------------------------------------

    save_tmdb_cache()

    # --------------------------------------------------------
    # 콘솔 출력
    # --------------------------------------------------------

    print()

    print(
        "============================================================"
    )

    print(
        "최종 결과"
    )

    print(
        "============================================================"
    )

    print_platform(
        final_items,
        "Netflix",
    )

    print_platform(
        final_items,
        "Disney+",
    )

    print_platform(
        final_items,
        "Coupang Play",
    )

    # --------------------------------------------------------
    # 개수 확인
    # --------------------------------------------------------

    print()

    for platform in platform_order:

        platform_items = [
            x
            for x in final_items
            if x.get("platform")
            == platform
        ]

        movie_count = len(
            [
                x
                for x in platform_items
                if x.get("media_type")
                == "movie"
            ]
        )

        tv_count = len(
            [
                x
                for x in platform_items
                if x.get("media_type")
                == "tv"
            ]
        )

        print(
            f"[{platform}] "
            f"영화 {movie_count}개 / "
            f"TV {tv_count}개 / "
            f"합계 {movie_count + tv_count}개"
        )

    print()

    print(
        f"[전체] {len(final_items)}개"
    )

    print()

    print(
        "[완료] ranking.json 저장"
    )

    print(
        "[완료] tmdb.json 저장"
    )

    print(
        "[완료] history.json 저장"
    )


if __name__ == "__main__":
    main()
