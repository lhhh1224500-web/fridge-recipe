import json
import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import select
from pydantic import BaseModel

from database import get_db, SessionLocal
import models
import schemas
from pantry_utils import consume_from_pantry
from categories import is_expiring_soon
from routers.ingredients import get_or_create_ingredient
import recipe_fetcher
import jobs

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/recipes", tags=["recipes"])


def _recipe_query(db: Session):
    """재료 정보까지 한 번에 로딩(N+1 쿼리 방지)"""
    return select(models.Recipe).options(
        selectinload(models.Recipe.ingredient_links).selectinload(
            models.RecipeIngredient.ingredient
        )
    )


@router.get("/search", response_model=list[schemas.RecipeOut])
def search_recipes(q: str = Query(..., description="레시피 이름 검색어"), db: Session = Depends(get_db)):
    """레시피 이름으로 검색 -> 필요한 재료 목록까지 같이 반환."""
    stmt = _recipe_query(db).where(models.Recipe.name.ilike(f"%{q}%"))
    results = db.execute(stmt).scalars().all()
    return results


def find_recipes_by_name(db: Session, name: str) -> list[models.Recipe]:
    """이름에 검색어가 들어간 레시피 (정확히 같은 이름이 맨 앞)"""
    stmt = _recipe_query(db).where(models.Recipe.name.ilike(f"%{name}%"))
    rows = db.execute(stmt).scalars().all()
    return sorted(rows, key=lambda r: (r.name != name, len(r.name)))


SIMILAR_NAME_RATIO = 0.8  # 이름이 이만큼 비슷하면 오타일 수 있는 '비슷한 레시피'로 보여줌


def split_by_name(db: Session, name: str) -> tuple[list[models.Recipe], list[models.Recipe]]:
    """
    (이름이 정확히 같은 레시피, 비슷한 레시피)
    - 정확히 같음: 띄어쓰기/기호 무시 ('김치 찌개' == '김치찌개')
    - 비슷함: 이름에 검색어가 들어감 ('완자김치찌개') 또는 오타 수준으로 비슷함 ('에어프라이 에그롤' -> '에어프라이어 에그롤')
      더 비슷한 것이 앞에 옴
    """
    rows = find_recipes_by_name(db, name)
    found_ids = {r.id for r in rows}
    if " " in name.strip():  # '김치 찌개'로 검색해도 '김치찌개'가 걸리게
        extra = [r for r in find_recipes_by_name(db, name.replace(" ", "")) if r.id not in found_ids]
        rows += extra
        found_ids |= {r.id for r in extra}

    # 오타 수준으로 비슷한 이름 (이름에 검색어가 그대로 들어 있지 않아도)
    close_ids = [
        rid for rid, rname in db.execute(select(models.Recipe.id, models.Recipe.name)).all()
        if rid not in found_ids and recipe_fetcher.name_similarity(rname, name) >= SIMILAR_NAME_RATIO
    ]
    if close_ids:
        rows += db.execute(_recipe_query(db).where(models.Recipe.id.in_(close_ids))).scalars().all()

    exact = [r for r in rows if recipe_fetcher.same_dish(r.name, name)]
    similar = [r for r in rows if not recipe_fetcher.same_dish(r.name, name)]
    similar.sort(key=lambda r: -recipe_fetcher.name_similarity(r.name, name))
    return exact, similar


def find_recipe_by_image(db: Session, image_url: str) -> models.Recipe | None:
    """사진 주소가 같은 레시피 = 같은 원본(TheMealDB, 식약처)에서 온 레시피"""
    if not image_url:
        return None
    stmt = _recipe_query(db).where(models.Recipe.image_url == image_url)
    return db.execute(stmt).scalars().first()


# 주의: 아래 경로들은 /{recipe_id} 보다 위에 있어야 함 ("lookup"을 레시피 번호로 착각하지 않게)
@router.get("/lookup", response_model=schemas.RecipeLookupOut)
def lookup_recipes(q: str = Query(..., description="요리 이름 또는 문장 (예: 부대찌개 레시피 알려줘)"), db: Session = Depends(get_db)):
    """
    문장에서 요리 이름만 뽑아서 DB에서 검색.
    이름이 정확히 같은 게 없으면(비슷한 것만 있어도) 화면이 /fetch-jobs 로 외부 찾기를 시작함.
    """
    name = recipe_fetcher.clean_dish_query(q)
    exact, similar = split_by_name(db, name)
    return schemas.RecipeLookupOut(query=name, recipes=exact, similar=similar[:5])


def search_and_save(db: Session, name: str) -> schemas.ExternalFetchOut:
    """
    DB에 없는 레시피를 식품안전나라 -> TheMealDB -> 웹 검색 순서로 찾아서, 찾으면 DB에 저장.
    AI로 재료 정리/조리법 다듬기/번역을 해서 30초~1분 정도 걸릴 수 있음.
    이름이 정확히 같은 요리만 찾음 (김치찌개를 찾는데 완자김치찌개는 X)
    같은 원본 레시피가 다른 이름으로 이미 있으면 새로 만들지 않음 (사진 주소로 확인)
    """
    # 그 사이 다른 요청으로 이미 저장됐을 수도 있으니 한 번 더 확인
    existing, _ = split_by_name(db, name)
    if existing:
        return schemas.ExternalFetchOut(
            query=name, found=True, source="DB",
            message=f"'{name}' 레시피가 이미 저장돼 있어요.", recipes=existing,
        )

    def is_saved(image_url: str) -> bool:
        return find_recipe_by_image(db, image_url) is not None

    errors = []
    for source_name, finder in recipe_fetcher.SOURCES:
        try:
            payload = finder(name, is_saved=is_saved)
        except Exception as e:  # 외부 API 장애, 키 오류 등 -> 다음 곳에서 계속 찾음
            logger.error(f"{source_name} 검색 실패 ({name}): {e}")
            errors.append(source_name)
            continue
        if not payload:
            continue

        # 같은 원본 레시피가 다른 이름으로 이미 저장돼 있음 ('에어프라이어 에그롤' / '에어프라이어 춘권')
        if payload.get("already_saved"):
            recipe = find_recipe_by_image(db, payload["image_url"])
            return schemas.ExternalFetchOut(
                query=name, found=True, source="DB",
                message=f"{source_name}에서 찾은 레시피가 이미 '{recipe.name}'(으)로 저장돼 있어요.",
                recipes=[recipe],
            )

        # 찾은 레시피 이름이 이미 DB에 있으면 새로 만들지 않음
        same, _ = split_by_name(db, payload["name"])
        recipe = same[0] if same else create_recipe(_RecipeInput(**payload), db)
        return schemas.ExternalFetchOut(
            query=name, found=True, source=source_name,
            message=f"{source_name}에서 '{recipe.name}' 레시피를 찾아서 저장했어요.",
            recipes=[recipe],
        )

    message = f"'{name}' 레시피를 찾을 수 없어요."
    if errors:
        message += f" ({', '.join(errors)} 연결에 실패했어요. 잠시 후 다시 시도해 주세요.)"
    note = recipe_fetcher.missing_keys_note()
    if note:
        message += " " + note
    return schemas.ExternalFetchOut(query=name, found=False, message=message, recipes=[])


@router.post("/fetch-external", response_model=schemas.ExternalFetchOut)
def fetch_external_recipe(q: str = Query(..., description="요리 이름 또는 문장"), db: Session = Depends(get_db)):
    """(기다렸다가 결과를 바로 받는 방식) 지금 화면은 아래 /fetch-jobs 를 씀"""
    return search_and_save(db, recipe_fetcher.clean_dish_query(q))


# ---------------------------------------------------------------------------
# 외부 찾기 '작업': 서버가 뒤에서 찾아서, 화면을 옮기거나 새로고침해도 계속 진행됨 (jobs.py)
# ---------------------------------------------------------------------------
def job_out(db: Session, job: dict) -> schemas.FetchJobOut:
    """작업 정보 -> 화면에 돌려줄 형태 (레시피 번호는 실제 레시피로 바꿔서)"""
    recipes = []
    if job.get("recipe_ids"):
        stmt = _recipe_query(db).where(models.Recipe.id.in_(job["recipe_ids"]))
        by_id = {r.id: r for r in db.execute(stmt).scalars().all()}
        recipes = [by_id[i] for i in job["recipe_ids"] if i in by_id]  # 순서 유지
    return schemas.FetchJobOut(
        job_id=job["id"], kind=job.get("kind", "search"), query=job["query"], status=job["status"],
        stage=job.get("stage"), reply=job.get("reply"), missing_dish=job.get("missing_dish"),
        found=job.get("found"), source=job.get("source"), message=job.get("message"),
        recipes=recipes,
    )


def search_job_work(name: str):
    """작업 스레드에서 실행: 외부에서 찾아서 저장하고 결과를 돌려줌"""
    def work():
        db = SessionLocal()
        try:
            result = search_and_save(db, name)
            return {
                "found": result.found,
                "source": result.source,
                "message": result.message,
                "recipe_ids": [r.id for r in result.recipes],
            }
        finally:
            db.close()
    return work


@router.post("/fetch-jobs", response_model=schemas.FetchJobOut)
def start_fetch_job(q: str = Query(..., description="요리 이름 또는 문장"), db: Session = Depends(get_db)):
    """외부 찾기 시작. 바로 작업 번호를 돌려주고, 실제 찾기는 서버가 뒤에서 계속 함."""
    name = recipe_fetcher.clean_dish_query(q)
    job, is_new = jobs.create("search", name, dedupe=True)  # 같은 요리를 찾는 중이면 그 작업을 그대로
    if is_new:
        jobs.run_in_background(job["id"], search_job_work(name))
    return job_out(db, job)


@router.get("/fetch-jobs/{job_id}", response_model=schemas.FetchJobOut)
def get_fetch_job(job_id: str, db: Session = Depends(get_db)):
    """작업 진행 상황 (화면이 2초마다 물어봄). 레시피 찾기와 AI 채팅 작업 모두 여기서 확인."""
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="작업이 없어요. 서버가 다시 시작됐을 수 있어요.")
    return job_out(db, job)


@router.get("/{recipe_id}", response_model=schemas.RecipeOut)
def get_recipe(recipe_id: int, db: Session = Depends(get_db)):
    """레시피 상세 (필요 재료 + 단계별 조리법 + 영양 정보 포함)"""
    stmt = _recipe_query(db).where(models.Recipe.id == recipe_id)
    recipe = db.execute(stmt).scalar_one_or_none()
    if recipe is None:
        raise HTTPException(status_code=404, detail="레시피를 찾을 수 없습니다.")
    return recipe


@router.get("/", response_model=list[schemas.RecipeMatchOut])
def recommend_recipes(
    min_match: int = Query(1, description="최소 몇 개 이상 재료가 매칭되어야 하는지"),
    db: Session = Depends(get_db),
):
    """
    내 냉장고(Pantry) 재료 기준으로 만들 수 있는 레시피를 추천.
    - '항상 있는 재료'(소금, 간장 ...)는 있는 재료로도, 부족한 재료로도 세지 않음
    - 유통기한이 임박한(0~3일) 재료를 쓰는 레시피를 더 위로 올림
      (점수 = 맞는 재료 수 + 임박 재료 수, 같으면 부족한 재료가 적은 순)
    """
    today = date.today()

    # 재료 이름 -> 가장 빠른 유통기한 (같은 재료가 여러 줄이면 제일 급한 것 기준)
    pantry_expiry: dict[str, date | None] = {}
    for p in db.execute(select(models.PantryItem)).scalars().all():
        name = p.ingredient.name
        current = pantry_expiry.get(name)
        if name not in pantry_expiry or (p.expires_on and (current is None or p.expires_on < current)):
            pantry_expiry[name] = p.expires_on

    if not pantry_expiry:
        raise HTTPException(
            status_code=400,
            detail="냉장고에 등록된 재료가 없습니다. 먼저 재료를 등록해주세요.",
        )

    staple_names = {
        n for (n,) in db.execute(
            select(models.Ingredient.name).where(models.Ingredient.is_staple.is_(True))
        ).all()
    }

    recipes = db.execute(_recipe_query(db)).scalars().all()

    results: list[schemas.RecipeMatchOut] = []
    for recipe in recipes:
        # 같은 재료가 레시피에 두 번 적혀 있어도 한 번만 셈 (순서는 유지)
        names = list(dict.fromkeys(link.ingredient.name for link in recipe.ingredient_links))
        counted = [n for n in names if n not in staple_names]

        matched = [n for n in counted if n in pantry_expiry]
        missing = [n for n in counted if n not in pantry_expiry]
        expiring = [n for n in matched if is_expiring_soon(pantry_expiry[n], today)]

        if len(matched) >= min_match:
            results.append(
                schemas.RecipeMatchOut(
                    recipe=recipe,
                    matched_count=len(matched),
                    total_count=len(counted),
                    missing_ingredients=missing,
                    expiring_ingredients=expiring,
                )
            )

    results.sort(
        key=lambda r: (
            -(r.matched_count + len(r.expiring_ingredients)),
            len(r.missing_ingredients),
        )
    )
    return results


# ---------- 레시피 등록용 입력 스키마 (적재 스크립트가 사용) ----------
class _RecipeIngredientInput(BaseModel):
    name: str
    amount: float | None = None
    unit: str | None = None


class _RecipeStepInput(BaseModel):
    step_number: int
    text: str
    image_url: str | None = None


class _RecipeInput(BaseModel):
    name: str
    cuisine: str | None = None
    instructions: str | None = None  # 단계 정보가 없을 때의 폴백 텍스트
    steps: list[_RecipeStepInput] = []  # 있으면 이걸 우선 사용
    cook_time_minutes: int | None = None
    servings: int | None = None
    image_url: str | None = None
    source: str | None = None
    source_url: str | None = None  # 웹 검색으로 찾은 레시피의 첫 번째 참고 글
    source_links: list[dict] = []  # 웹 검색으로 찾은 레시피가 참고한 글 [{"url", "title"}]
    ingredients: list[_RecipeIngredientInput] = []

    # 1인분 기준 영양 정보
    calories: float | None = None
    carbs_g: float | None = None
    protein_g: float | None = None
    fat_g: float | None = None
    sodium_mg: float | None = None
    nutrition_estimated: bool = False  # True면 AI 추정치


@router.post("", response_model=schemas.RecipeOut)
def create_recipe(payload: _RecipeInput, db: Session = Depends(get_db)):
    """레시피 하나를 등록. 적재 스크립트(TheMealDB, 식약처)가 이 API를 재사용함."""
    steps_json = (
        json.dumps([s.dict() for s in payload.steps], ensure_ascii=False)
        if payload.steps
        else None
    )

    recipe = models.Recipe(
        name=payload.name,
        cuisine=payload.cuisine,
        instructions=payload.instructions,
        steps_json=steps_json,
        cook_time_minutes=payload.cook_time_minutes,
        servings=payload.servings,
        image_url=payload.image_url,
        source=payload.source,
        source_url=payload.source_url,
        source_links_json=json.dumps(payload.source_links, ensure_ascii=False) if payload.source_links else None,
        calories=payload.calories,
        carbs_g=payload.carbs_g,
        protein_g=payload.protein_g,
        fat_g=payload.fat_g,
        sodium_mg=payload.sodium_mg,
        nutrition_estimated=payload.nutrition_estimated,
    )
    db.add(recipe)
    db.flush()  # recipe.id 확보

    for item in payload.ingredients:
        ingredient = get_or_create_ingredient(db, item.name)
        db.add(
            models.RecipeIngredient(
                recipe_id=recipe.id,
                ingredient_id=ingredient.id,
                amount=item.amount,
                unit=item.unit,
            )
        )

    db.commit()
    db.refresh(recipe)
    return recipe


@router.post("/{recipe_id}/complete")
def complete_recipe(
    recipe_id: int,
    servings: float | None = Query(None, gt=0, description="실제로 만든 인분 (예: 4인분 레시피를 1인분만 만들었으면 1)"),
    db: Session = Depends(get_db),
):
    """
    요리 완성: 레시피가 쓰는 양만큼 내 냉장고 재료의 수량을 줄임.
    (계란 3개 보유, 레시피에 계란 1개 -> 계란 2개 남김 / 다 쓰면 냉장고에서 삭제)
    servings를 주면 그 인분만큼만 줄임 (4인분 레시피를 1인분 만들었으면 재료 양 x 1/4)
    """
    stmt = _recipe_query(db).where(models.Recipe.id == recipe_id)
    recipe = db.execute(stmt).scalar_one_or_none()
    if recipe is None:
        raise HTTPException(status_code=404, detail="레시피를 찾을 수 없습니다.")

    # 레시피의 원래 인분을 알 때만 비율을 적용 (모르면 레시피 양 그대로)
    factor = 1.0
    if servings and recipe.servings and recipe.servings > 0:
        factor = servings / recipe.servings

    removed: set[str] = set()      # 다 써서 냉장고에서 뺀 재료
    reduced: list[dict] = []       # 수량만 줄어든 재료
    skipped: set[str] = set()      # 단위가 달라서 계산하지 못한 재료

    for link in recipe.ingredient_links:
        amount = link.amount * factor if link.amount else link.amount
        result = consume_from_pantry(db, link.ingredient_id, amount, link.unit)
        name = link.ingredient.name
        status = result["status"]

        if status == "removed":
            removed.add(name)
        elif status == "reduced":
            reduced.append(
                {
                    "name": name,
                    "used": result["used"],
                    "remaining": result["remaining"],
                    "unit": result["unit"],
                }
            )
        elif status == "unit_mismatch":
            skipped.add(name)

    db.commit()

    # 같은 재료가 레시피에 두 번 나와서 '줄었다가 다 썼다'가 된 경우엔 '다 씀'만 남김
    reduced = [r for r in reduced if r["name"] not in removed]

    return {
        "ok": True,
        "removed_ingredients": sorted(removed),
        "reduced_ingredients": reduced,
        "skipped_ingredients": sorted(skipped),
        "servings": servings or recipe.servings,  # 실제로 계산에 쓴 인분
    }