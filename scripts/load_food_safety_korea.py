import os
import json
import time
import requests
from dotenv import load_dotenv

load_dotenv()

API_BASE = "http://localhost:8000"
FOODSAFETYKOREA_API_KEY = os.getenv("FOODSAFETYKOREA_API_KEY")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

MFDS_BASE = "http://openapi.foodsafetykorea.go.kr/api"
START_IDX = 1
END_IDX = 30
REQUEST_TIMEOUT = 30
# 레시피 등록은 서버가 처음 보는 재료마다 AI로 이름을 확인해서 오래 걸릴 수 있음
REGISTER_TIMEOUT = 180
MAX_RETRIES = 5
RETRY_WAIT_SECONDS = 5

PARSE_INGREDIENTS_TOOL = {
    "type": "function",
    "function": {
        "name": "parse_ingredients",
        "description": "한국어 재료 설명 문자열을 재료별 이름/분량/단위로 구조화한다.",
        "parameters": {
            "type": "object",
            "properties": {
                "ingredients": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "수식어를 뺀 순수 재료 이름 (예: 대파)"},
                            "amount": {"type": "number", "description": "숫자 분량. 모르면 null."},
                            "unit": {"type": "string", "description": "단위 (g, 개, 큰술 등). 모르면 빈 문자열."},
                        },
                        "required": ["name"],
                    },
                }
            },
            "required": ["ingredients"],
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


def to_float(value):
    """식약처 영양 필드는 문자열이거나 빈 값일 수 있어서 안전하게 숫자로 변환."""
    try:
        return float(value) if value not in (None, "") else None
    except (ValueError, TypeError):
        return None


def fetch_recipes(start: int, end: int) -> list[dict]:
    """COOKRCP01 API에서 레시피 원본 목록을 가져옴"""
    if not FOODSAFETYKOREA_API_KEY:
        return []

    url = f"{MFDS_BASE}/{FOODSAFETYKOREA_API_KEY}/COOKRCP01/json/{start}/{end}"
    for attempt in range(MAX_RETRIES):
        try:
            res = requests.get(url, timeout=REQUEST_TIMEOUT)
            res.raise_for_status()
            data = res.json()
            result = data.get("COOKRCP01", {}).get("RESULT", {})
            if result.get("CODE") and result.get("CODE") != "INFO-000":
                print(f"  ⚠️ API 응답 이상: {result.get('CODE')} - {result.get('MSG')}")
                return []
            return data.get("COOKRCP01", {}).get("row", [])
        except requests.exceptions.RequestException as e:
            print(f"  ⚠️ 요청 실패 ({attempt + 1}/{MAX_RETRIES}): {e}")
            time.sleep(RETRY_WAIT_SECONDS)
    return []


def parse_ingredients_with_ai(raw_text: str) -> list[dict]:
    """재료 문자열 전체를 OpenAI function calling으로 구조화된 재료 목록으로 변환."""
    if not raw_text or not raw_text.strip():
        return []

    if not OPENAI_API_KEY:
        return [{"name": raw_text.strip(), "amount": None, "unit": None}]

    from openai import OpenAI

    client = OpenAI(api_key=OPENAI_API_KEY)
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {
                "role": "system",
                "content": (
                    "다음은 한국 레시피의 재료 설명 문자열이다. 쉼표로 구분된 각 재료를 "
                    "이름/분량(숫자)/단위로 분리해서 parse_ingredients 함수를 호출하라. "
                    "괄호 안 보조 표기(예: '3/4모')는 무시하고 괄호 앞의 숫자+단위를 우선 사용하라. "
                    "분량을 알 수 없으면 amount는 null로 둬라."
                ),
            },
            {"role": "user", "content": raw_text},
        ],
        tools=[PARSE_INGREDIENTS_TOOL],
        tool_choice={"type": "function", "function": {"name": "parse_ingredients"}},
    )
    tool_call = response.choices[0].message.tool_calls[0]
    arguments = json.loads(tool_call.function.arguments)
    return arguments.get("ingredients", [])


def extract_steps(row: dict) -> list[dict]:
    """
    MANUAL01~20(조리 순서 텍스트) + MANUAL_IMG01~20(그 단계의 사진)을
    번호별로 짝지어서 [{"step_number":1,"text":"...","image_url":"..."}] 형태로 구성.
    """
    steps = []
    step_number = 1
    for i in range(1, 21):
        text_key = f"MANUAL{i:02d}"
        img_key = f"MANUAL_IMG{i:02d}"
        text = row.get(text_key)
        if text and text.strip():
            image_url = row.get(img_key)
            steps.append(
                {
                    "step_number": step_number,
                    "text": text.strip(),
                    "image_url": image_url.strip() if image_url and image_url.strip() else None,
                }
            )
            step_number += 1
    return steps


def rewrite_steps_for_beginners(dish_name: str, steps: list[dict]) -> list[dict]:
    """
    기존 단계별 조리법(steps)의 '텍스트'만 요리 초보자도 이해하기 쉽게 다시 씀.
    사진과의 연결(단계 개수와 순서)은 절대 바꾸지 않음 - 텍스트만 교체.
    OPENAI_API_KEY가 없거나 개수가 안 맞으면 원문 그대로 사용(안전장치).
    """
    if not OPENAI_API_KEY or not steps:
        return steps

    from openai import OpenAI

    client = OpenAI(api_key=OPENAI_API_KEY)
    original_texts = [s["text"] for s in steps]

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {
                    "role": "system",
                    "content": (
                        f"다음은 '{dish_name}' 레시피의 조리 단계 설명 목록이다(JSON 배열, 이미 순서가 정해져 있음). "
                        "요리를 처음 해보는 초보자도 바로 따라할 수 있도록, 각 단계를 더 친절하고 "
                        "구체적으로 다시 써라. 예를 들어 '중약불'이면 어느 정도 세기인지, "
                        "'볶는다'면 색깔이 어떻게 변하는지 같은 눈에 보이는 기준을 덧붙여라. "
                        "단, 단계 개수와 순서는 절대 바꾸지 마라 - 입력 배열과 정확히 같은 개수, "
                        "같은 순서로 응답해야 한다. "
                        '반드시 {"steps": ["...", "..."]} 형태의 JSON 객체만 응답하라.'
                    ),
                },
                {"role": "user", "content": json.dumps(original_texts, ensure_ascii=False)},
            ],
            response_format={"type": "json_object"},
        )
        result = json.loads(response.choices[0].message.content)
        rewritten_texts = result.get("steps", [])

        if len(rewritten_texts) != len(steps):
            print("  ⚠️ 단계 개수가 안 맞아 원문 조리법을 그대로 사용합니다.")
            return steps

        return [{**s, "text": rewritten_texts[i]} for i, s in enumerate(steps)]

    except Exception as e:
        print(f"  ⚠️ 조리법 다듬기 실패, 원문 사용: {e}")
        return steps


def extract_instructions_fallback(steps: list[dict]) -> str:
    """steps 목록을 하나의 텍스트로 합쳐서, steps 렌더링을 지원 안 하는 경우를 위한 폴백으로 사용"""
    return "\n".join(f"{s['step_number']}. {s['text']}" for s in steps)


def register_recipe(row: dict):
    """한식 레시피 1건을 우리 서버의 POST /recipes 에 등록 (단계별 사진 + 다듬은 설명 + 영양 정보)"""
    name = row.get("RCP_NM")
    if not name:
        return

    # 이미 등록된 레시피는 건너뜀 (AI 호출 전에 확인해서 비용도 아낌)
    if already_registered(name):
        print(f"  ⏭️ 이미 있음: {name}")
        return

    raw_ingredients_text = row.get("RCP_PARTS_DTLS", "")
    ingredients = parse_ingredients_with_ai(raw_ingredients_text)

    steps = extract_steps(row)
    steps = rewrite_steps_for_beginners(name, steps)

    payload = {
        "name": name,
        "cuisine": "한식",
        "instructions": extract_instructions_fallback(steps),
        "steps": steps,
        "image_url": row.get("ATT_FILE_NO_MAIN") or None,
        "source": "식품안전나라(식약처)",
        # 식약처 레시피는 재료 분량과 영양 정보가 1인분 기준이라 1로 넣음 (요리 화면의 인분 조절 기준값)
        "servings": 1,
        "ingredients": [
            {
                "name": item.get("name"),
                "amount": item.get("amount"),
                "unit": item.get("unit") or None,
            }
            for item in ingredients
            if item.get("name")
        ],
        # 식약처가 제공하는 영양 정보 (1인분 기준)
        "calories": to_float(row.get("INFO_ENG")),
        "carbs_g": to_float(row.get("INFO_CAR")),
        "protein_g": to_float(row.get("INFO_PRO")),
        "fat_g": to_float(row.get("INFO_FAT")),
        "sodium_mg": to_float(row.get("INFO_NA")),
        "nutrition_estimated": False,
    }

    try:
        res = requests.post(f"{API_BASE}/recipes", json=payload, timeout=REGISTER_TIMEOUT)
    except requests.exceptions.RequestException as e:
        # 시간 초과여도 서버는 등록을 끝냈을 수 있음 -> 다시 실행하면 '이미 있음'으로 건너뜀
        print(f"  ⚠️ 등록 요청 실패: {name} - {e}")
        return

    if res.status_code == 200:
        photo_step_count = sum(1 for s in steps if s["image_url"])
        print(f"  ✅ 등록됨: {name} (단계 {len(steps)}개, 사진 있는 단계 {photo_step_count}개, 열량 {payload['calories']})")
    else:
        print(f"  ⚠️ 실패: {name} - {res.status_code} {res.text[:200]}")


def main():
    if not FOODSAFETYKOREA_API_KEY:
        print("❌ .env 에 FOODSAFETYKOREA_API_KEY 가 없습니다. 먼저 발급받아 등록해주세요.")
        print("   https://www.foodsafetykorea.go.kr/api/main.do")
        return

    print(f"[한식] 레시피 {START_IDX}~{END_IDX}번 가져오는 중...")
    rows = fetch_recipes(START_IDX, END_IDX)
    print(f"  {len(rows)}개 발견")

    if not rows:
        print("가져온 레시피가 없습니다. 인증키가 올바른지, 승인이 완료됐는지 확인해주세요.")
        return

    print("\n레시피 등록 중... (단계별 설명을 AI로 다듬고 있어서 레시피당 시간이 조금 걸려요)")
    for row in rows:
        try:
            register_recipe(row)
        except Exception as e:
            # 레시피 하나가 실패해도 나머지는 계속 등록
            print(f"  ⚠️ 건너뜀: {row.get('RCP_NM')} - {e}")
        time.sleep(0.3)

    print(f"\n완료! 총 {len(rows)}개 레시피 등록 시도했습니다. /recipes-page 에서 검색해보세요.")
    print("중간에 실패한 레시피가 있으면 이 스크립트를 다시 실행하세요. 이미 등록된 건 건너뛰어요.")


if __name__ == "__main__":
    main()