"""
이미 DB에 들어 있는 레시피 중 'AI가 추정한 영양 정보'를 새 방식으로 다시 계산하는 스크립트.
(재료별 값을 AI가 추정 -> 코드가 더해서 인분 수로 나눔)
식약처 레시피처럼 공식 영양 정보가 있는 레시피는 건드리지 않음.

실행 (프로젝트 맨 위 폴더에서, 서버는 켜져 있어도 됨):
    python scripts/reestimate_nutrition.py            # 추정값인 레시피 전부
    python scripts/reestimate_nutrition.py 김치찌개    # 이름이 정확히 같은 레시피만 (여러 개면 띄어서)
"""
import os
import sys

# scripts 폴더 안에서 실행해도 프로젝트 파일(models, database)과 data/app.db를 찾도록
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_ROOT)
sys.path.insert(0, PROJECT_ROOT)

from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import selectinload  # noqa: E402

from database import SessionLocal  # noqa: E402
import models  # noqa: E402
from scripts.load_themealdb import estimate_nutrition, NUTRIENT_KEYS, OPENAI_API_KEY  # noqa: E402


def main():
    if not OPENAI_API_KEY:
        print(".env 에 OPENAI_API_KEY가 없어서 실행할 수 없어요.")
        return

    names = sys.argv[1:]
    db = SessionLocal()
    try:
        stmt = select(models.Recipe).options(
            selectinload(models.Recipe.ingredient_links).selectinload(models.RecipeIngredient.ingredient)
        )
        if names:
            stmt = stmt.where(models.Recipe.name.in_(names))
        else:
            stmt = stmt.where(models.Recipe.nutrition_estimated.is_(True))
        recipes = db.execute(stmt).scalars().all()

        # 공식 영양 정보(식약처)는 다시 계산하지 않음
        recipes = [r for r in recipes if r.nutrition_estimated or r.calories is None]
        if not recipes:
            print("다시 계산할 레시피가 없어요.")
            return
        print(f"{len(recipes)}개 레시피의 영양 정보를 다시 계산해요.\n")

        changed = 0
        for recipe in recipes:
            ingredients = [
                {"name": link.ingredient.name, "amount": link.amount, "unit": link.unit}
                for link in recipe.ingredient_links
            ]
            result = estimate_nutrition(recipe.name, ingredients, servings=recipe.servings)
            if not result:
                print(f"- {recipe.name}: 건너뜀 (추정 실패)")
                continue

            before = f"{recipe.calories:.0f}kcal" if recipe.calories is not None else "없음"
            for key in NUTRIENT_KEYS:
                setattr(recipe, key, result[key])
            recipe.nutrition_estimated = True
            if not recipe.servings:
                recipe.servings = result["servings"]
            db.commit()  # 하나씩 저장 -> 중간에 멈춰도 앞의 것은 남음
            changed += 1
            print(f"- {recipe.name} ({recipe.servings}인분): 1인분 {before} -> {recipe.calories:.0f}kcal")

        print(f"\n완료: {changed}개 바꿨어요.")
    finally:
        db.close()


if __name__ == "__main__":
    main()