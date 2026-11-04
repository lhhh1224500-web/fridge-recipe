import os
import re
import json
import time
import requests
from dotenv import load_dotenv

load_dotenv()

API_BASE = "http://localhost:8000"
THEMEALDB_BASE = "https://www.themealdb.com/api/json/v1/1"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

AREA_TO_CUISINE = {
    "Chinese": "중식",
    "Japanese": "일식",
    "Italian": "양식",
}

MAX_PER_AREA = 8
MAX_RETRIES = 5
RETRY_WAIT_SECONDS = 5
REQUEST_TIMEOUT = 30
# 레시피 등록은 서버가 처음 보는 재료마다 AI로 이름을 확인해서 오래 걸릴 수 있음
REGISTER_TIMEOUT = 180

GENERATE_STEPS_TOOL = {
    "type": "function",
    "function": {
        "name": "write_steps",
        "description": "영어 조리법을 한국어로 번역하면서 요리 초보자도 쉽게 따라할 수 있도록 세분화된 단계로 작성한다.",
        "parameters": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "step_number": {"type": "integer"},
                            "text": {
                                "type": "string",
                                "description": "한 번에 한 가지 동작만 담은 친절하고 구체적인 한국어 설명",
                            },
                        },
                        "required": ["step_number", "text"],
                    },
                }
            },
            "required": ["steps"],
        },
    },
}

# 영양 추정: AI에게 '재료별' 값만 묻고, 더하기/나누기는 코드가 함
# (AI에게 1인분 값을 한 번에 물으면 냄비 전체 칼로리를 1인분으로 답하는 등 계산이 자주 틀림)
_NUTRIENT_PROPS = {
    "calories": {"type": "number", "description": "열량(kcal)"},
    "carbs_g": {"type": "number", "description": "탄수화물(g)"},
    "protein_g": {"type": "number", "description": "단백질(g)"},
    "fat_g": {"type": "number", "description": "지방(g)"},
    "sodium_mg": {"type": "number", "description": "나트륨(mg)"},
}
NUTRIENT_KEYS = list(_NUTRIENT_PROPS)

ESTIMATE_NUTRITION_TOOL = {
    "type": "function",
    "function": {
        "name": "estimate_nutrition",
        "description": "레시피 재료마다, 레시피에 적힌 분량 전체의 영양 성분을 추정한다.",
        "parameters": {
            "type": "object",
            "properties": {
                "servings": {"type": "integer", "description": "이 재료 목록 전체로 만들어지는 양이 몇 인분인지 (1 이상 정수)"},
                "items": {
                    "type": "array",
                    "description": "재료마다 하나씩. 값은 레시피에 적힌 분량 전체 기준 (1인분으로 나누지 말 것)",
                    "items": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}, **_NUTRIENT_PROPS},
                        "required": ["name", *NUTRIENT_KEYS],
                    },
                },
            },
            "required": ["servings", "items"],
        },
    },
}


def already_registered(name: str) -> bool:
    """같은 이름의 레시피가 이미 서버에 있는지 (다시 돌려도 중복으로 쌓이지 않게)"""
    try:
        res = requests.get(f"{API_BASE}/recipes/search", params={"q": name}, timeout=REQUEST_TIMEOUT)
        res.raise_for_status()
        return any(r.get("name") == name for r in res.json())
    except requests.exceptions.RequestException:
        return False  # 확인이 안 되면 일단 등록 시도


def fetch_meal_ids_by_area(area: str) -> list[str]:
    """특정 국가(area)의 레시피 id 목록만 먼저 가져옴 (재료 정보는 없음)"""
    for attempt in range(MAX_RETRIES):
        try:
            res = requests.get(
                f"{THEMEALDB_BASE}/filter.php", params={"a": area}, timeout=REQUEST_TIMEOUT
            )
            res.raise_for_status()
            meals = res.json().get("meals") or []
            return [m["idMeal"] for m in meals[:MAX_PER_AREA]]
        except requests.exceptions.RequestException as e:
            print(f"  ⚠️ 요청 실패 ({attempt + 1}/{MAX_RETRIES}): {e}")
            time.sleep(RETRY_WAIT_SECONDS)
    print(f"  ❌ {area} 목록을 가져오지 못했습니다. 건너뜁니다.")
    return []


def fetch_meal_detail(meal_id: str) -> dict:
    """레시피 id로 상세 정보(재료 포함) 조회"""
    for attempt in range(MAX_RETRIES):
        try:
            res = requests.get(
                f"{THEMEALDB_BASE}/lookup.php", params={"i": meal_id}, timeout=REQUEST_TIMEOUT
            )
            res.raise_for_status()
            meals = res.json().get("meals") or []
            return meals[0] if meals else {}
        except requests.exceptions.RequestException as e:
            print(f"  ⚠️ 요청 실패 ({attempt + 1}/{MAX_RETRIES}): {e}")
            time.sleep(RETRY_WAIT_SECONDS)
    print(f"  ❌ meal id {meal_id} 상세 정보를 가져오지 못했습니다. 건너뜁니다.")
    return {}


def parse_measure(measure: str):
    """
    "1 cup", "1/3 cup", "1 1/2 tbsp", "200g" 을 (amount, unit)으로 분리.
    amount는 소수점 1자리로 반올림.
    """
    if not measure or not measure.strip():
        return None, None
    measure = measure.strip()
    match = re.match(r"^(\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)\s*(.*)$", measure)
    if not match:
        return None, measure
    amount_str, rest = match.group(1), match.group(2).strip()
    try:
        if " " in amount_str:
            whole, frac = amount_str.split()
            n, d = frac.split("/")
            amount = float(whole) + float(n) / float(d)
        elif "/" in amount_str:
            n, d = amount_str.split("/")
            amount = float(n) / float(d)
        else:
            amount = float(amount_str)
    except (ValueError, ZeroDivisionError):
        return None, measure
    return round(amount, 1), rest or None


def extract_ingredients_raw(meal: dict) -> list[dict]:
    """strIngredient1~20, strMeasure1~20 필드에서 원본(영문) 재료 목록 추출"""
    ingredients = []
    for i in range(1, 21):
        name = meal.get(f"strIngredient{i}")
        measure = meal.get(f"strMeasure{i}")
        if name and name.strip():
            amount, unit = parse_measure(measure)
            ingredients.append({"name": name.strip(), "amount": amount, "unit": unit})
    return ingredients


def translate_ingredients_to_korean(names: list[str]) -> dict:
    """영문 이름 목록(레시피 이름 + 재료 이름 + 단위)을 한 번에 한글로 번역."""
    if not OPENAI_API_KEY:
        print("  (OPENAI_API_KEY 없음 - 영어 이름 그대로 등록됩니다)")
        return {name: name for name in names}

    from openai import OpenAI

    client = OpenAI(api_key=OPENAI_API_KEY)
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {
                "role": "system",
                "content": (
                    "다음은 요리 이름, 식재료 이름, 계량 단위가 섞인 영어 목록이다. "
                    "한국에서 실제로 쓰는 자연스러운 한글로 번역하라.\n"
                    "- 요리 이름은 음식 이름답게 번역하라 (예: Lasagne -> 라자냐)\n"
                    "- 재료 이름은 재료답게 번역하라 (예: Chicken -> 닭고기)\n"
                    "- 계량 단위는 한국 레시피에서 쓰는 짧은 단위로 번역하라 "
                    "(예: tablespoons -> 큰술, teaspoons -> 작은술, cup -> 컵, "
                    "cloves -> 쪽, bunch -> 단, slices -> 장, to taste -> 약간, "
                    "pinch -> 한 꼬집)\n"
                    "- 애매하거나 뜻이 불분명한 항목은 최대한 자연스럽게 의역하라.\n"
                    '반드시 {"영문이름": "한글이름"} 형태의 JSON 객체만 응답하라. '
                    "다른 설명은 붙이지 마라."
                ),
            },
            {"role": "user", "content": json.dumps(names, ensure_ascii=False)},
        ],
        response_format={"type": "json_object"},
    )
    return json.loads(response.choices[0].message.content)


def generate_beginner_steps(dish_name: str, raw_instructions: str) -> list[dict]:
    """
    영어 조리법 원문을 한국어로 번역하면서, 동시에 요리 초보자가 보기 쉽게
    여러 단계로 세분화해서 새로 작성. 이 경로로 만든 단계는 사진이 없으므로
    image_url은 항상 None. OPENAI_API_KEY가 없으면 원문 문단을 그대로 1단계로 반환.
    """
    if not raw_instructions or not raw_instructions.strip():
        return []

    if not OPENAI_API_KEY:
        return [{"step_number": 1, "text": raw_instructions.strip(), "image_url": None}]

    from openai import OpenAI

    client = OpenAI(api_key=OPENAI_API_KEY)
    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {
                    "role": "system",
                    "content": (
                        f"다음은 '{dish_name}' 레시피의 영어 조리법 원문이다. "
                        "이것을 한국어로 번역하면서, 요리를 처음 해보는 초보자도 바로 따라할 수 있도록 "
                        "여러 단계로 세분화해서 write_steps 함수를 호출하라. "
                        "한 단계에는 한 가지 동작만 담고, 불 세기나 시간, 색깔 변화 같은 "
                        "구체적인 기준을 덧붙여라. 전문 용어는 풀어서 설명하라. "
                        "단계 번호는 1부터 순서대로 매겨라."
                    ),
                },
                {"role": "user", "content": raw_instructions},
            ],
            tools=[GENERATE_STEPS_TOOL],
            tool_choice={"type": "function", "function": {"name": "write_steps"}},
        )
        tool_call = response.choices[0].message.tool_calls[0]
        arguments = json.loads(tool_call.function.arguments)
        steps = arguments.get("steps", [])
        return [
            {
                "step_number": s.get("step_number", i + 1),
                "text": s.get("text", ""),
                "image_url": None,
            }
            for i, s in enumerate(steps)
            if s.get("text")
        ]
    except Exception as e:
        print(f"  ⚠️ 단계 생성 실패, 원문 사용: {e}")
        return [{"step_number": 1, "text": raw_instructions.strip(), "image_url": None}]


def estimate_nutrition(dish_name: str, ingredients: list[dict], servings: int | None = None) -> dict:
    """
    인분/영양 정보가 없는 레시피(TheMealDB, 웹 검색)의 1인분 영양 성분을 AI로 추정.
    1) AI가 재료마다 '적힌 분량 전체'의 영양 성분을 추정 (예: 돼지고기 200g -> 약 460kcal)
    2) 코드가 전부 더해서 인분 수로 나눔 -> 1인분 값
    - servings: 레시피의 원래 인분을 알면 넘겨줌. 모르면 AI가 재료 양을 보고 추정.
    반환: {"servings", "calories", ..., "nutrition_estimated": True}
    실패하거나 API 키가 없으면 빈 dict를 반환 (인분/영양 정보 없이 등록됨).
    """
    if not OPENAI_API_KEY or not ingredients:
        return {}

    from openai import OpenAI

    client = OpenAI(api_key=OPENAI_API_KEY)
    lines = "\n".join(
        f"- {i['name']} {_format_amount(i.get('amount'))}{i.get('unit') or ''}".rstrip() for i in ingredients
    )
    servings_note = f"이 레시피는 {servings}인분이다." if servings else "몇 인분인지는 재료 양을 보고 추정하라."
    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "요리 재료 목록을 보고 estimate_nutrition 함수로 답하라.\n"
                        "- items: 재료마다 '레시피에 적힌 분량 전체'의 영양 성분. 1인분으로 나누지 마라. "
                        "(예: 돼지고기 앞다리살 200g -> 약 460kcal, 신김치 300g -> 약 60kcal)\n"
                        "- 분량이 없거나 '약간'이면 한 번 요리에 흔히 쓰는 양으로 보고 추정하라. 물은 0이다.\n"
                        "- 식품 영양성분 데이터베이스의 일반적인 값을 기준으로 하라.\n"
                        f"- servings: {servings_note}"
                    ),
                },
                {"role": "user", "content": f"요리: {dish_name}\n재료:\n{lines}"},
            ],
            tools=[ESTIMATE_NUTRITION_TOOL],
            tool_choice={"type": "function", "function": {"name": "estimate_nutrition"}},
        )
        args = json.loads(response.choices[0].message.tool_calls[0].function.arguments)
    except Exception as e:
        print(f"  ⚠️ 영양 추정 실패: {e}")
        return {}

    # 인분: 이미 알면 그대로, 모르면 AI 추정값 (1~20 정수만 인정)
    if not servings:
        try:
            servings = int(round(float(args.get("servings"))))
        except (TypeError, ValueError):
            servings = None
    if not servings or not 1 <= servings <= 20:
        print(f"  ⚠️ 영양 추정 실패: 인분을 알 수 없음 ({dish_name})")
        return {}

    # 재료별 값을 더해서 인분 수로 나눔
    totals = {key: 0.0 for key in NUTRIENT_KEYS}
    for item in args.get("items") or []:
        for key in NUTRIENT_KEYS:
            try:
                totals[key] += max(0.0, float(item.get(key) or 0))
            except (TypeError, ValueError):
                pass
    if totals["calories"] <= 0:
        print(f"  ⚠️ 영양 추정 실패: 값이 비어 있음 ({dish_name})")
        return {}

    per_serving = {key: round(value / servings, 1) for key, value in totals.items()}
    return {"servings": servings, **per_serving, "nutrition_estimated": True}


def _format_amount(amount) -> str:
    """200.0 -> "200", 0.5 -> "0.5", None -> "" """
    if amount is None:
        return ""
    try:
        return f"{float(amount):g}"
    except (TypeError, ValueError):
        return str(amount)


def register_recipe(meal: dict, cuisine: str, translation_map: dict):
    """우리 서버의 POST /recipes 를 호출해서 레시피 등록 (번역 + 단계별 조리법 + 영양 추정)"""
    original_name = meal.get("strMeal")
    translated_name = translation_map.get(original_name, original_name)

    # 이미 등록된 레시피는 건너뜀 (AI 호출 전에 확인해서 비용도 아낌)
    if already_registered(translated_name):
        print(f"  ⏭️ 이미 있음: {translated_name}")
        return

    raw_ingredients = extract_ingredients_raw(meal)
    ingredients = [
        {
            "name": translation_map.get(item["name"], item["name"]),
            "amount": item["amount"],
            "unit": translation_map.get(item["unit"], item["unit"]) if item["unit"] else None,
        }
        for item in raw_ingredients
    ]

    steps = generate_beginner_steps(translated_name, meal.get("strInstructions") or "")
    instructions_fallback = "\n".join(f"{s['step_number']}. {s['text']}" for s in steps)

    payload = {
        "name": translated_name,
        "cuisine": cuisine,
        "instructions": instructions_fallback,
        "steps": steps,
        "image_url": meal.get("strMealThumb"),
        "source": "TheMealDB",
        "ingredients": ingredients,
    }

    # AI 추정 영양 정보 합치기 (실패하면 아무것도 추가되지 않음)
    payload.update(estimate_nutrition(translated_name, ingredients))

    try:
        res = requests.post(f"{API_BASE}/recipes", json=payload, timeout=REGISTER_TIMEOUT)
    except requests.exceptions.RequestException as e:
        # 시간 초과여도 서버는 등록을 끝냈을 수 있음 -> 다시 실행하면 '이미 있음'으로 건너뜀
        print(f"  ⚠️ 등록 요청 실패: {payload['name']} - {e}")
        return

    if res.status_code == 200:
        print(
            f"  ✅ 등록됨: {payload['name']} (단계 {len(steps)}개, {payload.get('servings')}인분, "
            f"열량 {payload.get('calories')}, 원래 이름: {original_name})"
        )
    else:
        print(f"  ⚠️ 실패: {payload['name']} - {res.status_code} {res.text[:200]}")


def main():
    all_meals = []  # [(meal_dict, cuisine), ...]

    for area, cuisine in AREA_TO_CUISINE.items():
        print(f"\n[{cuisine} / {area}] 레시피 목록 가져오는 중...")
        meal_ids = fetch_meal_ids_by_area(area)
        print(f"  {len(meal_ids)}개 발견")
        for meal_id in meal_ids:
            meal = fetch_meal_detail(meal_id)
            if meal:
                all_meals.append((meal, cuisine))
            time.sleep(0.5)

    # 레시피 이름 + 모든 재료 이름 + 모든 단위를 한 번에 모아서, 번역 API 호출을 1번으로 줄임
    all_names_to_translate = []
    for meal, _ in all_meals:
        all_names_to_translate.append(meal.get("strMeal"))
        for item in extract_ingredients_raw(meal):
            all_names_to_translate.append(item["name"])
            if item["unit"]:
                all_names_to_translate.append(item["unit"])
    unique_names = list(dict.fromkeys(all_names_to_translate))

    print(f"\n이름/재료/단위 {len(unique_names)}개 한글로 번역 중...")
    translation_map = translate_ingredients_to_korean(unique_names)

    print("\n레시피 등록 중... (조리법 단계 나누기 + 영양 추정 때문에 레시피당 시간이 조금 걸려요)")
    for meal, cuisine in all_meals:
        try:
            register_recipe(meal, cuisine, translation_map)
        except Exception as e:
            # 레시피 하나가 실패해도 나머지는 계속 등록
            print(f"  ⚠️ 건너뜀: {meal.get('strMeal')} - {e}")

    print(f"\n완료! 총 {len(all_meals)}개 레시피 등록 시도했습니다. /recipes-page 에서 검색해보세요.")
    print("중간에 실패한 레시피가 있으면 이 스크립트를 다시 실행하세요. 이미 등록된 건 건너뛰어요.")


if __name__ == "__main__":
    main()