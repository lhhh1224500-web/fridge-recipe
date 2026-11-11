"""
DB에 없는 레시피를 외부에서 찾아서 '등록용 데이터(payload)'로 만들어 주는 도우미.
찾는 순서: 식품안전나라(식약처) -> TheMealDB -> 웹 검색(OpenAI)
실제 DB 저장은 routers/recipes.py 에서 함.

어디서 찾든 '이름이 정확히 같은 요리'만 가져옴.
(김치찌개를 찾는데 완자김치찌개를 가져오지 않게)

재료 정리 / 조리법 다듬기 / 번역 / 영양 추정은 적재 스크립트(scripts/load_*.py)의 함수를 그대로 재사용함.
"""
import os
import re
import json
import logging
import html
from urllib.parse import quote, urlparse

import requests

from scripts import load_food_safety_korea as mfds
from scripts import load_themealdb as mealdb

logger = logging.getLogger(__name__)

SEARCH_TIMEOUT = 15  # 외부 API 한 번 기다리는 최대 시간(초)
PAGE_CHECK_TIMEOUT = 8  # 출처 페이지를 열어서 확인할 때 기다리는 시간(초)
MAX_CITED_LINKS = 3     # '참고한 글'(AI가 답에 직접 인용한 글) 최대 개수
MAX_SEEN_LINKS = 2      # '함께 본 글'(검색하면서 본 글) 최대 개수
MAX_PAGE_CHECKS = 8     # 출처 후보를 최대 몇 개까지 열어 볼지

# 웹 검색에 쓰는 모델: .env 의 OPENAI_SEARCH_MODEL -> 없으면 OPENAI_MODEL(채팅과 같은 모델) -> 없으면 gpt-4.1-mini
# (gpt-4o-mini는 검색을 건너뛰고 '못 찾았다'고 답하는 경우가 많음)
WEB_SEARCH_MODEL = os.getenv("OPENAI_SEARCH_MODEL") or os.getenv("OPENAI_MODEL") or "gpt-4.1-mini"
if WEB_SEARCH_MODEL == "gpt-4o-mini":
    WEB_SEARCH_MODEL = "gpt-4.1-mini"

# TheMealDB 나라 -> 우리 요리 분류
_AREA_TO_CUISINE = {**mealdb.AREA_TO_CUISINE, "Korean": "한식", "French": "양식", "American": "양식"}


# ---------------------------------------------------------------------------
# "부대찌개 레시피에 대해 알려줘" -> "부대찌개"
# ---------------------------------------------------------------------------
_QUERY_NOISE = [
    r"레시피",
    r"만드는\s*(법|방법)",
    r"하는\s*법",
    r"(요리|조리)\s*법",
    r"에\s*(대해서|대해|대한)",
    r"(좀\s*)?(알려|가르쳐|찾아|보여)\s*(줘요|주세요|줄래|줘|봐)",
    r"어떻게\s*(만들어요|만들어|만드나요|만들지|해요|해)",
    r"궁금해요|궁금해|뭐야|있어\?",
    r"(은|는)?\s*(없나요|없나|없어요|없어|있나요|있나|있어요)",
    r"(^|\s)(그냥|기본|일반|보통|평범한)(?=\s|$)",  # "그냥 기본 김치찌개" -> "김치찌개"
]


def clean_dish_query(text: str) -> str:
    """검색 문장에서 요리 이름만 남김. 남는 게 없으면 원래 글자를 그대로 돌려줌."""
    q = text or ""
    # "완자 김치찌개 말고 기본 김치찌개" -> '말고' 뒤쪽이 진짜 찾는 요리
    q = re.split(r"\s(?:말고|빼고|아니고)\s", q)[-1]
    for pattern in _QUERY_NOISE:
        q = re.sub(pattern, " ", q)
    q = re.sub(r"[?!.~,]", " ", q)
    q = " ".join(q.split())
    q = re.sub(r"\s*좀$", "", q)
    if len(q) > 2:
        q = re.sub(r"(을|를|은|는)$", "", q)  # "부대찌개를" -> "부대찌개"
    return q.strip() or (text or "").strip()


def _normalize(name: str) -> str:
    """비교용: 띄어쓰기/기호를 없애고 소문자로 ("Kimchi-Jjigae" == "kimchi jjigae")"""
    return re.sub(r"[\W_]+", "", (name or "").lower())


def same_dish(a: str, b: str) -> bool:
    """이름이 같은 요리인지 (띄어쓰기/기호 무시). '김치찌개' vs '완자김치찌개' -> False"""
    return bool(_normalize(a)) and _normalize(a) == _normalize(b)


def name_similarity(a: str, b: str) -> float:
    """
    두 요리 이름이 얼마나 비슷한지 0~1 (띄어쓰기/기호 무시)
    '에어프라이 에그롤' vs '에어프라이어 에그롤' -> 0.94 (오타 수준)
    '김치찌개' vs '된장찌개' -> 0.5 (다른 요리)
    """
    from difflib import SequenceMatcher
    return SequenceMatcher(None, _normalize(a), _normalize(b)).ratio()


def _get_json(url: str, params: dict | None = None) -> dict:
    """외부 API GET (테스트에서 이 함수만 바꿔 끼우면 됨)"""
    res = requests.get(url, params=params, timeout=SEARCH_TIMEOUT)
    res.raise_for_status()
    return res.json()


# ---------------------------------------------------------------------------
# 1) 식품안전나라(식약처)
# ---------------------------------------------------------------------------
def _mfds_payload(row: dict) -> dict:
    """식약처 레시피 1건 -> 등록용 데이터 (적재 스크립트와 같은 방식)"""
    name = row.get("RCP_NM")
    ingredients = mfds.parse_ingredients_with_ai(row.get("RCP_PARTS_DTLS", ""))
    steps = mfds.rewrite_steps_for_beginners(name, mfds.extract_steps(row))
    return {
        "name": name,
        "cuisine": "한식",
        "instructions": mfds.extract_instructions_fallback(steps),
        "steps": steps,
        "image_url": row.get("ATT_FILE_NO_MAIN") or None,
        "source": "식품안전나라(식약처)",
        "servings": 1,  # 식약처는 1인분 기준
        "ingredients": [
            {"name": i.get("name"), "amount": i.get("amount"), "unit": i.get("unit") or None}
            for i in ingredients
            if i.get("name")
        ],
        "calories": mfds.to_float(row.get("INFO_ENG")),
        "carbs_g": mfds.to_float(row.get("INFO_CAR")),
        "protein_g": mfds.to_float(row.get("INFO_PRO")),
        "fat_g": mfds.to_float(row.get("INFO_FAT")),
        "sodium_mg": mfds.to_float(row.get("INFO_NA")),
        "nutrition_estimated": False,
    }


def _already_saved(image_url, is_saved) -> dict | None:
    """
    원본 레시피가 이미 DB에 있으면(사진 주소가 같으면) 번역/정리를 하지 않고 바로 알려줌.
    TheMealDB, 식약처는 원본 레시피마다 사진 주소가 하나씩 정해져 있어서 '같은 원본'인지 알 수 있음.
    """
    if image_url and is_saved and is_saved(image_url):
        return {"already_saved": True, "image_url": image_url}
    return None


def find_from_mfds(dish: str, is_saved=None, avoid=None) -> dict | None:
    """
    식약처에서 요리 이름으로 검색. 찾으면 등록용 데이터, 없으면 None.
    is_saved(사진주소) -> True 면 이미 저장된 원본이라 {"already_saved": True, ...}만 돌려줌.
    avoid: 웹 검색에서만 씀 (식약처는 같은 이름의 레시피가 하나라서 is_saved로 충분)
    """
    if not mfds.FOODSAFETYKOREA_API_KEY:
        logger.info("FOODSAFETYKOREA_API_KEY 없음 - 식약처 검색 건너뜀")
        return None

    url = (
        f"{mfds.MFDS_BASE}/{mfds.FOODSAFETYKOREA_API_KEY}"
        f"/COOKRCP01/json/1/20/RCP_NM={quote(dish)}"
    )
    data = _get_json(url)
    rows = data.get("COOKRCP01", {}).get("row", []) or []

    # 이름이 정확히 같은 것만 (김치찌개를 찾는데 완자김치찌개를 가져오지 않게)
    rows = [r for r in rows if same_dish(r.get("RCP_NM"), dish)]
    if not rows:
        return None
    return _already_saved(rows[0].get("ATT_FILE_NO_MAIN"), is_saved) or _mfds_payload(rows[0])


# ---------------------------------------------------------------------------
# 2) TheMealDB (영어 사이트라 요리 이름을 영어로 바꿔서 검색)
# ---------------------------------------------------------------------------
def _to_english_dish_name(dish: str) -> str | None:
    """'부대찌개' -> 'Budae Jjigae'. 이미 영어면 그대로, AI를 못 쓰면 None."""
    if dish.isascii():
        return dish
    if not mealdb.OPENAI_API_KEY:
        return None

    from openai import OpenAI

    client = OpenAI(api_key=mealdb.OPENAI_API_KEY)
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {
                "role": "system",
                "content": (
                    "요리 이름을 영어 레시피 사이트(TheMealDB)에서 검색할 때 쓰는 영어 이름으로 바꿔라. "
                    "한식은 흔히 쓰는 로마자 표기로 써라 (예: 김치찌개 -> Kimchi Jjigae, 비빔밥 -> Bibimbap). "
                    '반드시 {"name": "영어 이름"} 형태의 JSON만 응답하라.'
                ),
            },
            {"role": "user", "content": dish},
        ],
        response_format={"type": "json_object"},
    )
    name = (json.loads(response.choices[0].message.content).get("name") or "").strip()
    return name or None


def find_from_mealdb(dish: str, is_saved=None, avoid=None) -> dict | None:
    """
    TheMealDB에서 요리 이름으로 검색. 찾으면 한국어로 바꾼 등록용 데이터, 없으면 None.
    is_saved(사진주소) -> True 면 이미 저장된 원본이라 {"already_saved": True, ...}만 돌려줌.
    (번역할 때마다 이름이 '에그롤', '춘권'처럼 달라져서 이름만으로는 중복을 못 막음)
    avoid: 웹 검색에서만 씀
    """
    english = _to_english_dish_name(dish)
    if not english:
        logger.info("영어 이름으로 못 바꿔서 TheMealDB 검색 건너뜀")
        return None

    data = _get_json(f"{mealdb.THEMEALDB_BASE}/search.php", params={"s": english})
    # 이름이 정확히 같은 요리만
    meals = [m for m in (data.get("meals") or []) if same_dish(m.get("strMeal"), english)]
    if not meals:
        return None
    meal = meals[0]
    saved = _already_saved(meal.get("strMealThumb"), is_saved)
    if saved:
        return saved  # 번역/조리법 정리/영양 추정을 하지 않아서 시간과 비용도 아낌

    # 이름 + 재료 + 단위를 한 번에 번역
    raw = mealdb.extract_ingredients_raw(meal)
    to_translate = list(dict.fromkeys(
        [meal.get("strMeal")] + [i["name"] for i in raw] + [i["unit"] for i in raw if i["unit"]]
    ))
    tr = mealdb.translate_ingredients_to_korean(to_translate)

    # 사용자가 쓴 한국어 이름을 그대로 써서 다음 검색에 바로 걸리게 함
    name = dish if not dish.isascii() else tr.get(meal.get("strMeal"), meal.get("strMeal"))

    ingredients = [
        {
            "name": tr.get(i["name"], i["name"]),
            "amount": i["amount"],
            "unit": tr.get(i["unit"], i["unit"]) if i["unit"] else None,
        }
        for i in raw
    ]
    steps = mealdb.generate_beginner_steps(name, meal.get("strInstructions") or "")

    payload = {
        "name": name,
        "cuisine": _AREA_TO_CUISINE.get(meal.get("strArea"), meal.get("strArea") or None),
        "instructions": "\n".join(f"{s['step_number']}. {s['text']}" for s in steps),
        "steps": steps,
        "image_url": meal.get("strMealThumb"),
        "source": "TheMealDB",
        "ingredients": ingredients,
    }
    payload.update(mealdb.estimate_nutrition(name, ingredients))  # 인분 + 영양 추정
    return payload


# ---------------------------------------------------------------------------
# 3) 웹 검색 (OpenAI가 인터넷에서 찾아 읽고 정리)
#    - 글과 사진을 그대로 저장하지 않고, AI가 자기 말로 다시 쓴 조리법 + 관련 글 링크만 저장
#    - 링크는 AI가 직접 적은 주소를 믿지 않음 (지어낸 주소일 수 있어서)
#      -> 실제 검색 도구가 돌려준 주소만 후보로 쓰고, 페이지를 직접 열어 제목에 요리 이름이 있는지 확인
# ---------------------------------------------------------------------------
# 1단계: 웹 검색 + 글로 정리 (규칙은 instructions에, 검색할 말은 input에 짧게)
#   -> input에 긴 지시문을 넣으면 AI가 그 지시문 전체를 검색어로 써 버려서 엉뚱한 결과가 나옴
#   -> 글로 답하게 해야 참고한 페이지에 인용 링크(url_citation)가 붙음
_WEB_INSTRUCTIONS = """너는 레시피 조사 도우미다. 웹 검색으로 사용자가 말한 요리의 레시피를 찾아서 한국어로 정리하라.

규칙:
- 검색 결과에는 보통 여러 사람의 레시피가 나온다. 그 요리를 가장 흔하고 일반적인 방식으로 만드는 레시피를 골라 정리하라.
  여러 글을 참고해서 일반적인 방식으로 정리해도 된다.
- 이름에 다른 주재료가 붙은 변형 요리(예: 김치찌개를 찾을 때 완자김치찌개, 참치김치찌개)를 기준으로 삼지는 마라.
- 레시피 전문 사이트(만개의레시피, 우리의식탁 등)나 믿을 만한 글을 참고하고, 참고한 글은 인용으로 달아라.
- 원문 문장을 그대로 옮기지 말고, 요리 초보도 따라 할 수 있게 너의 말로 다시 써라.
- 재료와 분량은 참고한 레시피의 실제 내용을 따르고, 조리 단계에 나오는 재료는 하나도 빠짐없이 재료에 넣어라.

아래 형식으로 써라.
한줄 소개: (이 레시피만의 특징을 20자 안팎으로. 예: 목살과 멸치육수로 깊은 맛)
요리 종류: (한식/중식/일식/양식/기타)
인분: (숫자)
조리 시간: (분)
재료: (이름 분량단위를 쉼표로 이어서)
조리 순서:
(한 줄에 한 단계, 한두 문장으로 짧게)

실제로 없는 요리이거나 '찌개', '반찬'처럼 너무 넓은 말이면 '찾을 수 없음'이라고만 써라."""

# 2단계: 1단계 글 -> JSON (검색 없이 형식만 바꿈)
_TO_JSON_PROMPT = """아래는 '{dish}' 레시피를 정리한 글이다. 이 글의 내용만 가지고 JSON으로 바꿔라.
글에 없는 내용은 지어내지 마라. 출처 표시, 링크, 괄호 속 사이트 이름은 빼라.
단계 앞에 번호(1. 2.)는 붙이지 마라.

형식:
{{"found": true, "summary": "한줄 소개 그대로", "cuisine": "한식/중식/일식/양식/기타 중 하나", "servings": 숫자 또는 null,
 "cook_time_minutes": 숫자 또는 null, "ingredients_text": "이름 분량단위를 쉼표로 이어서",
 "steps": ["단계1", "단계2", ...]}}
글이 '찾을 수 없음'이거나 레시피가 아니면 {{"found": false}} 만 써라."""


def _avoid_note(avoid: dict | None) -> str:
    """
    '다른 레시피'를 찾을 때 지시문에 덧붙일 말.
    avoid = {"ingredients": [["돼지고기", "김치", ...], ...], "urls": ["https://...", ...]}
    """
    if not avoid:
        return ""
    lines = [
        "",
        "[중요] 이 요리의 레시피가 이미 저장돼 있다. 사용자는 그것과 다른 레시피를 원한다.",
        "- 아래 저장된 레시피와 주재료나 조리 방식(육수, 볶는 순서, 양념 등)이 눈에 띄게 다른 레시피를 골라라.",
        "- 그래도 요리 이름은 같은 요리여야 한다 (다른 요리로 바꾸지 마라).",
    ]
    for i, names in enumerate(avoid.get("ingredients") or [], start=1):
        lines.append(f"- 저장된 레시피 {i}의 재료: {', '.join(names)}")
    urls = avoid.get("urls") or []
    if urls:
        lines.append("- 이미 참고한 글이라 쓰지 말 것: " + ", ".join(urls))
    return "\n".join(lines)


def _ask_web(dish: str, avoid: dict | None = None):
    """
    OpenAI 웹 검색 호출 -> 응답 그대로 (테스트에서 이 함수만 바꿔 끼우면 됨)
    avoid가 있으면 '이미 저장된 레시피와 다른 레시피'를 찾게 지시함
    """
    from openai import OpenAI, BadRequestError

    client = OpenAI(api_key=mealdb.OPENAI_API_KEY, timeout=180)
    if not hasattr(client, "responses"):
        raise RuntimeError("openai 패키지가 오래돼서 웹 검색을 못 써요. 터미널에서 pip install -U openai 를 실행해 주세요.")

    # (도구 이름, 검색한 페이지 목록도 같이 받을지) - 패키지/모델에 따라 지원 범위가 달라서 차례로 시도
    attempts = [("web_search", True), ("web_search", False), ("web_search_preview", False)]
    error = None
    for tool, with_sources in attempts:
        options = {"include": ["web_search_call.action.sources"]} if with_sources else {}
        try:
            return client.responses.create(
                model=WEB_SEARCH_MODEL,
                tools=[{"type": tool}],
                tool_choice="required",  # 검색을 건너뛰지 말고 꼭 하게
                instructions=_WEB_INSTRUCTIONS + _avoid_note(avoid),
                input=f"{dish} 레시피",  # 검색어로 쓰일 짧은 말
                **options,
            )
        except BadRequestError as e:
            error = e
    raise error


def _web_text_to_json(dish: str, text: str) -> dict:
    """1단계 글을 JSON으로 바꿈 (테스트에서 이 함수만 바꿔 끼우면 됨)"""
    if not text.strip():
        return {}
    from openai import OpenAI

    client = OpenAI(api_key=mealdb.OPENAI_API_KEY)
    response = client.chat.completions.create(
        model="gpt-4o-mini",  # 형식만 바꾸는 단순한 일이라 작은 모델로 충분
        messages=[
            {"role": "system", "content": _TO_JSON_PROMPT.format(dish=dish)},
            {"role": "user", "content": text},
        ],
        response_format={"type": "json_object"},
    )
    return _parse_json(response.choices[0].message.content)


def _clean_url(url: str) -> str:
    return re.sub(r"[?&]utm_source=openai$", "", url or "")


def _searched_urls(response) -> list[tuple[str, str, bool]]:
    """
    실제 웹 검색 도구가 돌려준 주소들 [(주소, 검색 결과 제목, AI가 답에 인용했는지)]
    - 답에 달린 인용 링크(url_citation) -> 인용함 (참고한 글)
    - 검색 도구가 본 페이지 목록(web_search_call.action.sources) -> 인용 안 함 (함께 본 글)
    인용한 글이 앞에 옴.
    """
    cited, seen = [], []
    for item in getattr(response, "output", None) or []:
        for content in getattr(item, "content", None) or []:
            for ann in getattr(content, "annotations", None) or []:
                if getattr(ann, "type", "") == "url_citation" and getattr(ann, "url", None):
                    cited.append((_clean_url(ann.url), getattr(ann, "title", "") or ""))
        action = getattr(item, "action", None)
        for src in getattr(action, "sources", None) or []:
            if getattr(src, "url", None):
                seen.append((_clean_url(src.url), ""))

    # 같은 주소가 여러 번 나오면 하나로 (제목이 있는 쪽을 남기고, 한 번이라도 인용됐으면 인용으로)
    merged: dict[str, list] = {}
    for url, title, is_cited in [(u, t, True) for u, t in cited] + [(u, t, False) for u, t in seen]:
        if not _web_url(url):
            continue
        if url in merged:
            merged[url][0] = merged[url][0] or title
            merged[url][1] = merged[url][1] or is_cited
        else:
            merged[url] = [title, is_cited]
    return [(url, title, is_cited) for url, (title, is_cited) in merged.items()]


_TITLE_PATTERNS = [
    r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)',
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title',
    r"<title[^>]*>(.*?)</title>",
]


def _page_title(url: str) -> str | None:
    """페이지를 직접 열어서 제목을 읽음. 못 열면 None. (테스트에서 이 함수만 바꿔 끼우면 됨)"""
    try:
        res = requests.get(url, timeout=PAGE_CHECK_TIMEOUT, headers={"User-Agent": "Mozilla/5.0"})
        res.raise_for_status()
    except requests.RequestException:
        return None
    if not res.encoding or res.encoding.lower() == "iso-8859-1":
        res.encoding = res.apparent_encoding  # 한글 페이지가 깨지지 않게
    page = res.text[:200_000]
    for pattern in _TITLE_PATTERNS:
        match = re.search(pattern, page, re.S | re.I)
        if match:
            return " ".join(html.unescape(match.group(1)).split())
    return None


def verified_source_links(dish: str, candidates: list[tuple[str, str, bool]], skip_urls=None) -> list[dict]:
    """
    후보 주소를 직접 열어 보고, 제목에 요리 이름이 들어 있는 페이지만 남김.
    (AI가 김치찌개 출처로 부추전 페이지를 주는 일을 막음)
    반환: [{"url": ..., "title": ..., "cited": True/False}]
      - cited True  = 참고한 글 (AI가 답에 직접 인용, 최대 MAX_CITED_LINKS개)
      - cited False = 함께 본 글 (검색하면서 본 글, 최대 MAX_SEEN_LINKS개)
    """
    skip = set(skip_urls or [])  # '다른 레시피'를 찾을 때: 기존 레시피가 이미 참고한 글은 빼기
    candidates = [c for c in candidates if c[0] not in skip]
    links = []
    limits = {True: MAX_CITED_LINKS, False: MAX_SEEN_LINKS}
    counts = {True: 0, False: 0}
    checked = 0
    for url, search_title, is_cited in candidates:
        if counts[is_cited] >= limits[is_cited]:
            continue  # 이 종류는 이미 다 채움
        if checked >= MAX_PAGE_CHECKS:
            break
        checked += 1
        title = _page_title(url) or search_title  # 페이지를 못 열면 검색 결과 제목으로 판단
        if title and _normalize(dish) in _normalize(title):
            links.append({"url": url[:500], "title": title[:120], "cited": is_cited})
            counts[is_cited] += 1
    return links


def _parse_json(text: str) -> dict:
    """답 글자에서 JSON 부분만 꺼냄 (앞뒤에 말이 붙어 있어도)"""
    match = re.search(r"\{.*\}", text or "", re.S)
    if not match:
        return {}
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _web_url(url) -> str | None:
    """http/https 주소만 인정"""
    if isinstance(url, str) and urlparse(url).scheme in ("http", "https"):
        return url[:500]
    return None


def _to_int(value) -> int | None:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def find_from_web(dish: str, is_saved=None, avoid=None) -> dict | None:
    """
    인터넷에서 요리 이름으로 레시피를 찾음. 찾으면 등록용 데이터, 없으면 None.
    (AI가 여러 글을 참고해 새로 정리한 것이라 '같은 원본' 개념이 없음 -> is_saved는 쓰지 않음)
    avoid: '다른 레시피'를 찾을 때 이미 저장된 레시피의 재료/참고 글 -> 그것과 다른 레시피를 찾게 함
    """
    if not mealdb.OPENAI_API_KEY:
        logger.info("OPENAI_API_KEY 없음 - 웹 검색 건너뜀")
        return None

    response = _ask_web(dish, avoid)                # 1단계: 검색해서 글로 정리
    text = getattr(response, "output_text", "") or ""
    data = _web_text_to_json(dish, text)            # 2단계: 글 -> JSON
    # "1. 돼지고기를 썬다" -> "돼지고기를 썬다" (화면이 번호를 따로 붙이므로)
    steps_text = [re.sub(r"^\s*\d+\s*[.)]\s*", "", str(t)).strip() for t in (data.get("steps") or [])]
    steps_text = [t for t in steps_text if t]
    if not data.get("found") or not data.get("ingredients_text") or not steps_text:
        # 왜 못 가져왔는지 터미널에 남김 (AI 답 앞부분)
        logger.warning(f"웹 검색으로 '{dish}' 레시피를 못 가져옴. AI 답: {text[:300]!r}")
        return None

    ingredients = mfds.parse_ingredients_with_ai(str(data["ingredients_text"]))
    ingredients = [
        {"name": i.get("name"), "amount": i.get("amount"), "unit": i.get("unit") or None}
        for i in ingredients
        if i.get("name")
    ]
    if not ingredients:
        return None

    steps = [{"step_number": n, "text": t, "image_url": None} for n, t in enumerate(steps_text, start=1)]

    candidates = _searched_urls(response)
    links = verified_source_links(dish, candidates, skip_urls=(avoid or {}).get("urls"))
    logger.info(f"웹 검색 '{dish}': 출처 후보 {len(candidates)}개 중 {len(links)}개 확인됨")

    payload = {
        "name": dish,  # 사용자가 찾은 이름 그대로 -> 다음엔 DB에서 바로 찾음
        "summary": (str(data.get("summary") or "").strip()[:200]) or None,
        "cuisine": data.get("cuisine") or None,
        "instructions": "\n".join(f"{s['step_number']}. {s['text']}" for s in steps),
        "steps": steps,
        "cook_time_minutes": _to_int(data.get("cook_time_minutes")),
        "servings": _to_int(data.get("servings")),
        "source": "웹 검색",
        "source_url": links[0]["url"] if links else None,
        "source_links": links,  # 확인된 글 (참고한 글 + 함께 본 글, 없으면 빈 목록 -> 링크 없이 표시)
        "ingredients": ingredients,
    }
    # 1인분 영양 추정 (인분은 웹 레시피에 적힌 값을 그대로 씀, 없으면 AI가 추정)
    payload.update(mealdb.estimate_nutrition(dish, ingredients, servings=payload["servings"]))
    return payload


# 찾는 순서 (앞에서 찾으면 뒤는 안 봄)
SOURCES = [
    ("식품안전나라", find_from_mfds),
    ("TheMealDB", find_from_mealdb),
    ("웹 검색", find_from_web),
]


def missing_keys_note() -> str:
    """키가 없어서 못 찾아본 곳이 있으면 안내 문구"""
    notes = []
    if not mfds.FOODSAFETYKOREA_API_KEY:
        notes.append("식품안전나라 키(FOODSAFETYKOREA_API_KEY)가 없어 식약처는 찾지 못했어요.")
    if not mealdb.OPENAI_API_KEY:
        notes.append("OpenAI 키가 없어 TheMealDB와 웹 검색은 찾지 못했어요.")
    return " ".join(notes)