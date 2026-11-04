"""
AI가 새 재료 이름을 보고, 이미 DB에 있는 재료 중 '같은 재료'가 있는지 판단한다.
- 확신이 없으면 합치지 않는다 (잘못 합치는 것보다 따로 두는 게 안전).
- 기존 목록에 없는 이름을 AI가 새로 만들어내지 못하게 한다.
"""
import os
import json
import logging

from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

MAX_CANDIDATES = 300  # AI에게 보여줄 기존 재료 최대 개수

MATCH_INGREDIENT_TOOL = {
    "type": "function",
    "function": {
        "name": "match_ingredient",
        "description": "새 재료 이름이 기존 재료 목록 중 하나와 같은 재료인지 판단한다.",
        "parameters": {
            "type": "object",
            "properties": {
                "match": {
                    "type": ["string", "null"],
                    "description": "같은 재료로 판단되는 기존 재료 이름(목록에 있는 것 그대로). 같은 게 없으면 null.",
                }
            },
            "required": ["match"],
        },
    },
}


def find_same_ingredient(new_name: str, existing_names: list[str]) -> str | None:
    """
    new_name과 같은 재료를 existing_names 중에서 찾아 그 이름을 반환.
    없거나, AI 호출이 실패하거나, 키가 없으면 None (= 새 재료로 등록).
    """
    if not OPENAI_API_KEY or not existing_names:
        return None

    candidates = existing_names[:MAX_CANDIDATES]

    try:
        from openai import OpenAI

        client = OpenAI(api_key=OPENAI_API_KEY)
        response = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "너는 요리 재료 이름 통일 도우미다. 새 재료 이름이 [기존 재료 목록] 중 "
                        "'같은 재료'를 다르게 부르는 이름인지 판단해서 match_ingredient 함수로 답하라.\n"
                        "규칙:\n"
                        "- 같은 재료의 다른 표기/동의어/영어 이름/띄어쓰기 차이만 합쳐라. "
                        "(예: 달걀=계란, green onion=대파, 다진 마늘=마늘)\n"
                        "- 요리에서 서로 대체할 수 없는 재료는 절대 합치지 마라. "
                        "(예: 표고버섯과 양송이버섯, 대파와 쪽파, 간장과 고추장은 서로 다름)\n"
                        "- 확신이 없으면 null로 답하라.\n"
                        "- match에는 목록에 있는 이름을 글자 그대로만 써라. 목록에 없는 이름을 만들지 마라."
                    ),
                },
                {
                    "role": "user",
                    "content": f"새 재료: {new_name}\n\n[기존 재료 목록]\n{', '.join(candidates)}",
                },
            ],
            tools=[MATCH_INGREDIENT_TOOL],
            tool_choice={"type": "function", "function": {"name": "match_ingredient"}},
        )
        args = json.loads(response.choices[0].message.tool_calls[0].function.arguments)
        match = args.get("match")

        # AI가 목록에 없는 이름을 지어내도 걸러냄
        if match and match in candidates:
            return match
        return None

    except Exception as e:
        logger.error(f"재료 이름 통일 AI 호출 실패 ({new_name}): {e}")
        return None