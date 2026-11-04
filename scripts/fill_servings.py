"""
이미 DB에 들어 있는 레시피 중 '몇 인분'이 비어 있는 것만 채우는 스크립트 (한 번만 돌리면 됨).
적재 스크립트를 다시 돌리면 레시피가 중복으로 쌓이니까, 대신 이걸 쓰세요.

- 식약처 레시피  -> 1인분 (재료 분량과 영양 정보가 1인분 기준)
- 그 외(TheMealDB) -> AI가 재료를 보고 몇 인분인지 추정. AI를 못 쓰면 4인분으로 넣음.

실행 (프로젝트 맨 위 폴더에서, 서버는 켜져 있어도 됨):
    python scripts/fill_servings.py
"""
import os
import sys
import json

# scripts 폴더 안에서 실행해도 프로젝트 파일(models, database)과 data/app.db를 찾도록
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_ROOT)
sys.path.insert(0, PROJECT_ROOT)

from dotenv import load_dotenv  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import selectinload  # noqa: E402

from database import SessionLocal  # noqa: E402
import models  # noqa: E402

load_dotenv()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

DEFAULT_SERVINGS = 4  # AI를 못 쓸 때 TheMealDB 레시피에 넣을 값 (서양 레시피는 보통 4인분 기준)
BATCH_SIZE = 15       # AI에 한 번에 물어볼 레시피 수

ESTIMATE_SERVINGS_TOOL = {
    "type": "function",
    "function": {
        "name": "estimate_servings",
        "description": "각 레시피의 재료 전체가 몇 인분인지 추정한다.",
        "parameters": {
            "type": "object",
            "properties": {
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer", "description": "입력으로 받은 레시피 id 그대로"},
                            "servings": {"type": "integer", "description": "몇 인분인지 (1 이상 정수)"},
                        },
                        "required": ["id", "servings"],
                    },
                }
            },
            "required": ["results"],
        },
    },
}


def estimate_with_ai(recipes: list[models.Recipe]) -> dict[int, int]:
    """레시피 여러 개를 AI 한 번 호출로 추정. 실패하면 빈 dict."""
    if not OPENAI_API_KEY or not recipes:
        return {}

    lines = []
    for r in recipes:
        ings = ", ".join(
            f"{link.ingredient.name} {'%g' % link.amount if link.amount else ''}{link.unit or ''}".strip()
            for link in r.ingredient_links
        )
        lines.append(f"id={r.id} | {r.name} | {ings}")

    try:
        from openai import OpenAI

        client = OpenAI(api_key=OPENAI_API_KEY)
        response = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "각 줄은 'id | 요리 이름 | 재료 목록'이다. 재료 목록 전체로 만들어지는 양이 "
                        "몇 인분인지 추정해서 estimate_servings 함수로 답하라. 대략적인 값이면 된다."
                    ),
                },
                {"role": "user", "content": "\n".join(lines)},
            ],
            tools=[ESTIMATE_SERVINGS_TOOL],
            tool_choice={"type": "function", "function": {"name": "estimate_servings"}},
        )
        args = json.loads(response.choices[0].message.tool_calls[0].function.arguments)
        valid_ids = {r.id for r in recipes}
        result = {}
        for row in args.get("results", []):
            try:
                rid = int(row.get("id"))
                servings = int(round(float(row.get("servings"))))
            except (TypeError, ValueError):
                continue
            if rid in valid_ids and 1 <= servings <= 20:
                result[rid] = servings
        return result
    except Exception as e:
        print(f"  ⚠️ AI 추정 실패: {e}")
        return {}


def main():
    db = SessionLocal()
    try:
        recipes = db.execute(
            select(models.Recipe)
            .options(selectinload(models.Recipe.ingredient_links).selectinload(models.RecipeIngredient.ingredient))
            .where(models.Recipe.servings.is_(None))
        ).scalars().all()

        if not recipes:
            print("인분이 비어 있는 레시피가 없어요. 할 일이 없습니다.")
            return

        print(f"인분이 비어 있는 레시피 {len(recipes)}개를 채웁니다.")

        korean = [r for r in recipes if r.source and "식약처" in r.source]
        others = [r for r in recipes if r not in korean]

        # 1) 식약처: 1인분
        for r in korean:
            r.servings = 1
            print(f"  ✅ {r.name}: 1인분 (식약처)")

        # 2) 그 외: AI 추정 (안 되면 기본값)
        if others and not OPENAI_API_KEY:
            print(f"  (OPENAI_API_KEY 없음 - 나머지는 {DEFAULT_SERVINGS}인분으로 넣습니다)")
        for start in range(0, len(others), BATCH_SIZE):
            batch = others[start:start + BATCH_SIZE]
            guessed = estimate_with_ai(batch)
            for r in batch:
                r.servings = guessed.get(r.id, DEFAULT_SERVINGS)
                how = "AI 추정" if r.id in guessed else "기본값"
                print(f"  ✅ {r.name}: {r.servings}인분 ({how})")

        db.commit()
        print(f"\n완료! {len(recipes)}개 레시피의 인분을 채웠어요. 틀린 게 있으면 DB에서 직접 고치면 됩니다.")
    finally:
        db.close()


if __name__ == "__main__":
    main()