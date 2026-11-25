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
import os
import secrets
import logging
from datetime import date

from fastapi import FastAPI, Request, Depends, HTTPException
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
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
from routers import ingredients, recipes, chat, recipe_chat, account
import auth
from auth import get_optional_user, password_change_gate, PasswordChangeRequired

logger = logging.getLogger(__name__)

# 앱 시작 시 DB 파일/테이블이 없으면 자동 생성
_is_new_db = not inspect(engine).has_table("ingredients")
Base.metadata.create_all(bind=engine)
# 이미 있는 표에 나중에 추가한 칸(재료 카테고리, 유통기한 등)을 채워 넣음
_added_columns = add_missing_columns()

# 처음 한 번만: 기본 양념(소금, 간장 ...)을 '항상 있는 재료'로 등록
if _is_new_db or "ingredients.is_staple" in _added_columns:
    with SessionLocal() as _db:
        seed_default_staples(_db)

# password_change_gate: 임시 비밀번호로 로그인한 사람은 새 비밀번호를 정하기 전까지 다른 곳에 못 감
app = FastAPI(title="한끼곳간 - 1인 가구 냉장고 레시피 추천", dependencies=[Depends(password_change_gate)])


@app.exception_handler(PasswordChangeRequired)
def _password_change_required(request: Request, exc: PasswordChangeRequired):
    """화면을 열려고 하면 비밀번호 변경 화면으로, API면 403"""
    if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
        return RedirectResponse("/me/password", status_code=303)
    return JSONResponse(
        status_code=403,
        content={"detail": "임시 비밀번호로 로그인했어요. '내 정보'에서 새 비밀번호를 먼저 정해 주세요."},
    )


# 로그인 상태를 서명된 쿠키에 저장. SECRET_KEY가 없으면 서버를 켤 때마다 새로 만들어서
# 서버를 다시 켜면 모두 로그아웃됨 -> 배포 서버에서는 .env/Render에 SECRET_KEY를 꼭 넣기
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    SECRET_KEY = secrets.token_hex(32)
    logger.warning("SECRET_KEY가 없어서 임시 키를 만들었어요. 서버를 다시 켜면 로그인이 풀려요.")
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    max_age=60 * 60 * 24 * 30,                 # 30일 동안 로그인 유지
    same_site="lax",
    https_only=bool(os.getenv("RENDER")),      # Render(https)에서는 https에서만 쿠키를 보냄
)

app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

# 기능별로 라우터 파일을 분리해서 등록
app.include_router(ingredients.router)
app.include_router(recipes.router)
app.include_router(chat.router)
app.include_router(recipe_chat.router)
app.include_router(auth.router)
app.include_router(account.router)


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
def home(request: Request, db: Session = Depends(get_db), user=Depends(get_optional_user)):
    """메인 화면: 내 냉장고 재료(카테고리별) + 채팅 입력 UI. 로그인한 사람만"""
    if user is None:
        return RedirectResponse("/login?next=/", status_code=303)
    today = date.today()
    pantry_items = ingredients.user_pantry(db, user.id)

    # 아직 분류 안 된 재료가 있으면 여기서 한 번에 분류해서 저장 (다음부터는 바로 나옴)
    fill_missing_categories(db, [p.ingredient for p in pantry_items])

    pantry_groups = group_pantry_items(pantry_items, include_empty=True, today=today)
    staples = ingredients.user_staples(db, user.id)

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