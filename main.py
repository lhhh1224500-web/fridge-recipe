"""
FastAPI 앱 진입점.

실행 방법 (터미널에서):
    pip install -r requirements.txt
    uvicorn main:app --reload --host 0.0.0.0 --port 8000

실행 후:
    - 브라우저: http://localhost:8000            (웹 화면)
    - API 문서: http://localhost:8000/docs        (Swagger, 테스트용)
    - 휴대폰: 컴퓨터와 같은 wifi에서 http://<컴퓨터 IP>:8000 접속
"""
from datetime import date

from fastapi import FastAPI, Request, Depends, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import select, inspect

from database import Base, engine, get_db, add_missing_columns, SessionLocal
import models  # noqa: F401  (Base.metadata에 테이블을 등록하기 위해 반드시 import 필요)
from categories import (
    CATEGORIES,
    fill_missing_categories,
    group_pantry_items,
    seed_default_staples,
)
from routers import ingredients, recipes, chat, recipe_chat

# 앱 시작 시 DB 파일/테이블이 없으면 자동 생성
_is_new_db = not inspect(engine).has_table("ingredients")
Base.metadata.create_all(bind=engine)
# 이미 있는 표에 나중에 추가한 칸(재료 카테고리, 유통기한 등)을 채워 넣음
_added_columns = add_missing_columns()

# 처음 한 번만: 기본 양념(소금, 간장 ...)을 '항상 있는 재료'로 등록
if _is_new_db or "ingredients.is_staple" in _added_columns:
    with SessionLocal() as _db:
        seed_default_staples(_db)

app = FastAPI(title="1인 가구 냉장고 레시피 추천")

app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

# 기능별로 라우터 파일을 분리해서 등록
app.include_router(ingredients.router)
app.include_router(recipes.router)
app.include_router(chat.router)
app.include_router(recipe_chat.router)


def _load_recipe_or_404(db: Session, recipe_id: int) -> models.Recipe:
    """재료 정보까지 함께 로딩해서 레시피를 가져오고, 없으면 404."""
    stmt = (
        select(models.Recipe)
        .options(
            selectinload(models.Recipe.ingredient_links).selectinload(
                models.RecipeIngredient.ingredient
            )
        )
        .where(models.Recipe.id == recipe_id)
    )
    recipe = db.execute(stmt).scalar_one_or_none()
    if recipe is None:
        raise HTTPException(status_code=404, detail="레시피를 찾을 수 없습니다.")
    return recipe


@app.get("/")
def home(request: Request, db: Session = Depends(get_db)):
    """메인 화면: 내 냉장고 재료(카테고리별) + 채팅 입력 UI"""
    today = date.today()
    pantry_items = ingredients.list_pantry(db)

    # 아직 분류 안 된 재료가 있으면 여기서 한 번에 분류해서 저장 (다음부터는 바로 나옴)
    fill_missing_categories(db, [p.ingredient for p in pantry_items])

    pantry_groups = group_pantry_items(pantry_items, include_empty=True, today=today)
    staples = db.execute(
        select(models.Ingredient)
        .where(models.Ingredient.is_staple.is_(True))
        .order_by(models.Ingredient.name)
    ).scalars().all()

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "pantry_items": pantry_items,
            "pantry_groups": pantry_groups,
            "soon_total": sum(g["soon_count"] for g in pantry_groups),
            "categories": CATEGORIES,
            "staples": staples,
            "today": today,
        },
    )


@app.get("/recipes-page")
def recipes_page(request: Request):
    """레시피 검색 + 추천 화면"""
    return templates.TemplateResponse(request=request, name="recipes.html", context={})


@app.get("/my-recipe")
def my_recipe_page(request: Request):
    """확정한 레시피로 돌아오는 '내 요리' 탭 (확정 정보는 브라우저에 저장되어 있음)"""
    return templates.TemplateResponse(request=request, name="my_recipe.html", context={})


@app.get("/cook/{recipe_id}")
def cook_page(recipe_id: int, request: Request, db: Session = Depends(get_db)):
    """레시피를 크게 보여주는 '요리 모드' 전체 화면"""
    recipe = _load_recipe_or_404(db, recipe_id)
    return templates.TemplateResponse(
        request=request, name="cook.html", context={"recipe": recipe}
    )


@app.get("/cook/{recipe_id}/nutrition")
def nutrition_page(recipe_id: int, request: Request, db: Session = Depends(get_db)):
    """요리 모드의 '옆 페이지': 칼로리/단백질 등 영양 정보"""
    recipe = _load_recipe_or_404(db, recipe_id)
    return templates.TemplateResponse(
        request=request, name="nutrition.html", context={"recipe": recipe}
    )


@app.get("/health")
def health_check():
    """서버가 살아있는지 확인용 (배포 후 정상 동작 체크할 때 사용)"""
    return {"status": "ok"}