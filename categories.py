"""
보유 재료 카테고리 분류.

1) 기본 사전으로 먼저 분류 (돼지고기 -> 고기, 고추장 -> 양념·소스)
2) 사전에 없으면 AI가 한 번에 모아서 분류 (보유 재료 화면을 열 때)
3) 한 번 분류되면 Ingredient.category 에 저장 -> 같은 재료로 AI를 다시 부르지 않음
4) 틀리게 분류되면 보유 재료 목록의 '수정'에서 직접 바꿀 수 있음
"""
import os
import json
import logging
from datetime import date, timedelta

from dotenv import load_dotenv
from sqlalchemy import select
from sqlalchemy.orm import Session

import models
from synonyms import canonicalize

load_dotenv()
logger = logging.getLogger(__name__)

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

# 화면에 보여줄 순서 그대로
CATEGORIES: list[str] = [
    "채소", "과일", "고기", "해산물", "계란·유제품",
    "곡물·면", "양념·소스", "가공식품", "기타",
]
DEFAULT_CATEGORY = "기타"

CATEGORY_ICONS: dict[str, str] = {
    "채소": "🥬", "과일": "🍎", "고기": "🥩", "해산물": "🐟", "계란·유제품": "🥚",
    "곡물·면": "🍚", "양념·소스": "🧂", "가공식품": "🥫", "기타": "📦",
}

# 유통기한을 직접 안 넣었을 때 쓰는 카테고리별 기본 보관 일수 (대략적인 냉장 기준)
SHELF_LIFE_DAYS: dict[str, int] = {
    "채소": 7, "과일": 7, "고기": 3, "해산물": 2, "계란·유제품": 10,
    "곡물·면": 90, "양념·소스": 180, "가공식품": 14, "기타": 7,
}
EXPIRING_SOON_DAYS = 3  # 남은 날이 이 이하면 '임박'

# 처음 실행할 때 '항상 있는 재료'로 넣어둘 기본 양념 (보유 재료 창에서 고칠 수 있음)
DEFAULT_STAPLES: list[str] = [
    "물", "소금", "설탕", "후추", "간장", "식용유", "참기름", "고춧가루", "식초", "깨",
]


def default_expiry(category: str | None, today: date | None = None) -> date:
    """카테고리 기본 보관 일수로 유통기한 계산"""
    today = today or date.today()
    return today + timedelta(days=SHELF_LIFE_DAYS.get(category or DEFAULT_CATEGORY, 7))


def days_left(expires_on: date | None, today: date | None = None) -> int | None:
    """유통기한까지 남은 날 (지났으면 음수, 기한 없으면 None)"""
    if expires_on is None:
        return None
    return (expires_on - (today or date.today())).days


def is_expiring_soon(expires_on: date | None, today: date | None = None) -> bool:
    """임박(0~3일 남음). 이미 지난 재료는 포함하지 않음."""
    left = days_left(expires_on, today)
    return left is not None and 0 <= left <= EXPIRING_SOON_DAYS


# 기본 사전. 위에서부터 차례로 확인함.
# (양념을 채소보다 먼저 봐야 '고추장'이 '고추'(채소)로 잘못 가지 않음)
_KEYWORDS: list[tuple[str, list[str]]] = [
    ("양념·소스", [
        "간장", "된장", "고추장", "쌈장", "춘장", "고춧가루", "소금", "설탕", "후추", "식초",
        "참기름", "들기름", "식용유", "올리브유", "카놀라유", "포도씨유", "기름", "맛술", "미림",
        "물엿", "올리고당", "조청", "꿀", "케첩", "케찹", "마요네즈", "머스타드", "굴소스", "액젓", "새우젓",
        "소스", "드레싱", "다시다", "치킨스톤", "참깨", "통깨", "들깨", "깨소금", "깨", "맛소금", "카레가루", "전분",
    ]),
    ("가공식품", [
        "햄", "소시지", "소세지", "스팸", "베이컨", "어묵", "오뎅", "맛살", "두부", "유부",
        "참치캔", "통조림", "만두", "김치", "단무지", "라면", "너겟", "치즈스틱", "떡볶이떡",
    ]),
    ("계란·유제품", [
        "계란", "달걀", "메추리알", "우유", "치즈", "버터", "요거트", "요구르트", "생크림", "크림",
    ]),
    ("해산물", [
        "새우", "오징어", "고등어", "연어", "참치", "조개", "바지락", "홍합", "굴", "게", "꽃게",
        "낙지", "문어", "쭈꾸미", "주꾸미", "멸치", "미역", "다시마", "김", "생선", "명태", "동태",
        "대구", "갈치", "꽁치", "삼치", "전복", "해삼", "관자", "가리비", "북어", "황태", "꼬막",
    ]),
    ("고기", [
        "고기", "돼지", "소고기", "쇠고기", "닭", "삼겹", "목살", "등심", "안심", "갈비", "차돌",
        "우삼겹", "다짐육", "닭고기", "닭가슴살", "닭다리", "닭봉", "닭날개", "닭안심", "통닭", "앞다리", "뒷다리", "사태", "양지", "오리", "항정", "가브리",
    ]),
    ("과일", [
        "사과", "배", "바나나", "딸기", "포도", "귤", "오렌지", "레몬", "라임", "키위", "수박",
        "참외", "복숭아", "망고", "블루베리", "감", "곶감", "자두", "체리", "파인애플", "아보카도",
        "메론", "멜론", "석류", "자몽",
    ]),
    ("곡물·면", [
        "쌀", "밥", "현미", "찹쌀", "흑미", "잡곡", "밀가루", "부침가루", "튀김가루", "빵가루",
        "면", "국수", "소면", "중면", "파스타", "스파게티", "우동", "당면", "칼국수", "떡",
        "빵", "식빵", "오트밀", "귀리", "보리", "시리얼", "누룽지",
    ]),
    ("채소", [
        "파", "대파", "쪽파", "실파", "양파", "마늘", "생강", "감자", "고구마", "당근", "배추",
        "양배추", "상추", "깻잎", "시금치", "무", "오이", "호박", "애호박", "가지", "고추",
        "피망", "파프리카", "브로콜리", "콩나물", "숙주", "버섯", "부추", "미나리", "토마토",
        "청경채", "셀러리", "양상추", "케일", "비트", "연근", "우엉", "도라지", "고사리", "샐러드",
        "옥수수", "콩", "아스파라거스", "쑥갓", "냉이", "달래",
    ]),
]

# 두 글자 미만 키워드('파', '무', '배' ...)는 '파스타', '단무지' 같은 이름에 잘못 걸려서
# 이름이 정확히 같을 때만 인정함
_EXACT: dict[str, str] = {}
_CONTAINS: list[tuple[str, str]] = []
for _category, _words in _KEYWORDS:
    for _w in _words:
        _EXACT.setdefault(_w, _category)
        if len(_w) >= 2:
            _CONTAINS.append((_w, _category))


def classify_by_dictionary(name: str) -> str | None:
    """사전으로 분류. 모르면 None."""
    key = "".join(name.split())
    if key in _EXACT:
        return _EXACT[key]
    for word, category in _CONTAINS:
        if word in key:
            return category
    return None


def ensure_category(db: Session, ingredient: models.Ingredient | None) -> None:
    """재료를 추가할 때 호출: 아직 분류 전이면 사전으로만 빠르게 분류 (AI는 안 씀)"""
    if ingredient is None or ingredient.category:
        return
    category = classify_by_dictionary(ingredient.name)
    if category:
        ingredient.category = category
        db.commit()


_CLASSIFY_TOOL = {
    "type": "function",
    "function": {
        "name": "classify_ingredients",
        "description": "식재료 이름 목록을 정해진 카테고리로 분류한다.",
        "parameters": {
            "type": "object",
            "properties": {
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "입력으로 받은 재료 이름 그대로"},
                            "category": {"type": "string", "enum": CATEGORIES},
                        },
                        "required": ["name", "category"],
                    },
                }
            },
            "required": ["results"],
        },
    },
}


def _classify_with_ai(names: list[str]) -> dict[str, str]:
    """여러 재료를 AI 한 번 호출로 분류. 실패하면 빈 dict."""
    if not OPENAI_API_KEY or not names:
        return {}
    try:
        from openai import OpenAI

        client = OpenAI(api_key=OPENAI_API_KEY)
        response = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "너는 냉장고 재료 정리 도우미다. 각 재료를 다음 중 하나로 분류해서 "
                        f"classify_ingredients 함수로 답하라: {', '.join(CATEGORIES)}.\n"
                        "- 장, 기름, 가루 양념, 소스류는 양념·소스\n"
                        "- 햄, 두부, 어묵, 김치처럼 가공된 것은 가공식품\n"
                        "- 애매하면 기타"
                    ),
                },
                {"role": "user", "content": "\n".join(names)},
            ],
            tools=[_CLASSIFY_TOOL],
            tool_choice={"type": "function", "function": {"name": "classify_ingredients"}},
        )
        args = json.loads(response.choices[0].message.tool_calls[0].function.arguments)
        result = {}
        for row in args.get("results", []):
            name, category = row.get("name"), row.get("category")
            if name in names and category in CATEGORIES:  # 지어낸 이름/분류는 버림
                result[name] = category
        return result
    except Exception as e:
        logger.error(f"재료 카테고리 AI 분류 실패: {e}")
        return {}


def fill_missing_categories(db: Session, ingredients: list[models.Ingredient]) -> None:
    """
    보유 재료 화면을 열 때 호출: 분류 안 된 재료를 사전 -> AI(한 번에 모아서) 순으로 채움.
    AI도 실패하거나 키가 없으면 '기타'로 저장 (매번 다시 부르지 않도록).
    """
    missing = {i.id: i for i in ingredients if i is not None and not i.category}
    if not missing:
        return

    need_ai = []
    for ingredient in missing.values():
        category = classify_by_dictionary(ingredient.name)
        if category:
            ingredient.category = category
        else:
            need_ai.append(ingredient)

    if need_ai:
        ai_result = _classify_with_ai([i.name for i in need_ai])
        for ingredient in need_ai:
            ingredient.category = ai_result.get(ingredient.name, DEFAULT_CATEGORY)

    db.commit()


def seed_default_staples(db: Session, user_id: int | None = None) -> None:
    """
    기본 양념을 '항상 있는 재료'로 등록.
    - user_id를 주면: 그 사용자의 '항상 있는 재료'로 (회원가입할 때)
    - 안 주면: 예전 방식(재료 자체에 표시). 서버를 처음 켤 때 한 번만 호출됨
    """
    have: set[int] = set()
    if user_id is not None:
        have = {
            iid for (iid,) in db.execute(
                select(models.UserStaple.ingredient_id).where(models.UserStaple.user_id == user_id)
            ).all()
        }
    for raw in DEFAULT_STAPLES:
        name = canonicalize(raw)
        ingredient = db.execute(
            select(models.Ingredient).where(models.Ingredient.name == name)
        ).scalar_one_or_none()
        if ingredient is None:
            # 여기선 AI 이름 통일을 거치지 않고 바로 만듦 (서버 시작이 느려지지 않게)
            ingredient = models.Ingredient(name=name, category=classify_by_dictionary(name))
            db.add(ingredient)
            db.flush()  # ingredient.id 확보
        if user_id is None:
            ingredient.is_staple = True
        elif ingredient.id not in have:
            db.add(models.UserStaple(user_id=user_id, ingredient_id=ingredient.id))
            have.add(ingredient.id)
    db.commit()


def group_pantry_items(pantry_items, include_empty: bool = False, today: date | None = None) -> list[dict]:
    """
    보유 재료를 카테고리별로 묶음. CATEGORIES 순서대로.
    include_empty=True 면 재료가 없는 카테고리도 빈 목록으로 포함.
    각 카테고리 안에서는 유통기한이 빠른 순(기한 없는 건 맨 뒤).
    반환: [{"name": "채소", "icon": "🥬", "pantry": [...], "soon_count": 2}, ...]
    (Jinja에서 dict.items와 이름이 겹치지 않게 키를 pantry로 씀)
    """
    today = today or date.today()
    groups: dict[str, list] = {c: [] for c in CATEGORIES}
    for item in pantry_items:
        category = item.ingredient.category if item.ingredient else None
        groups.get(category or DEFAULT_CATEGORY, groups[DEFAULT_CATEGORY]).append(item)

    def sort_key(item):
        return (item.expires_on is None, item.expires_on or date.max, item.ingredient.name)

    result = []
    for c in CATEGORIES:
        if not groups[c] and not include_empty:
            continue
        result.append(
            {
                "name": c,
                "icon": CATEGORY_ICONS[c],
                "pantry": sorted(groups[c], key=sort_key),
                # 임박했거나 이미 지난 재료 수 (카테고리 칸에 경고 표시용)
                "soon_count": sum(
                    1 for i in groups[c]
                    if (left := days_left(i.expires_on, today)) is not None and left <= EXPIRING_SOON_DAYS
                ),
            }
        )
    return result
