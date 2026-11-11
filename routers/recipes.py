import os
import json
import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import select
from pydantic import BaseModel

from database import get_db, SessionLocal
import models
import schemas
from pantry_utils import consume_from_pantry
from categories import is_expiring_soon
from routers.ingredients import get_or_create_ingredient, user_pantry, user_staples
from auth import require_user, get_optional_user, is_admin
import recipe_fetcher
import jobs
import avoid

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


# 주의: 아래 두 경로는 /{recipe_id} 보다 위에 있어야 함 ("lookup"을 레시피 번호로 착각하지 않게)
@router.get("/lookup", response_model=schemas.RecipeLookupOut)
def lookup_recipes(q: str = Query(..., description="요리 이름 또는 문장 (예: 부대찌개 레시피 알려줘)"), db: Session = Depends(get_db)):
    """
    문장에서 요리 이름만 뽑아서 DB에서 검색.
    이름이 정확히 같은 게 없으면(비슷한 것만 있어도) 화면이 /fetch-jobs 로 외부 찾기를 시작함.
    """
    name = recipe_fetcher.clean_dish_query(q)
    exact, similar = split_by_name(db, name)
    return schemas.RecipeLookupOut(query=name, recipes=exact, similar=similar[:5])


TOO_SIMILAR_RATIO = 0.85  # '다른 레시피'인데 재료가 이만큼 겹치면 사실상 같은 레시피로 봄
MAX_RECIPES_PER_DISH = 3  # 같은 이름의 레시피는 최대 몇 개까지 저장할지 (다른 레시피 찾기가 끝없이 쌓이지 않게)


def _ingredient_names(ingredients) -> set[str]:
    """재료 목록 -> 이름 집합 (레시피 모델이든 등록용 dict든)"""
    names = set()
    for item in ingredients or []:
        if isinstance(item, dict):
            names.add(item.get("name"))
        else:
            names.add(item.ingredient.name)
    return {n for n in names if n}


def _too_similar(payload: dict, existing: list[models.Recipe]) -> models.Recipe | None:
    """새로 찾은 레시피가 이미 저장된 레시피와 재료가 거의 같으면 그 레시피를 돌려줌"""
    new_names = _ingredient_names(payload.get("ingredients"))
    if not new_names:
        return None
    for recipe in existing:
        old_names = _ingredient_names(recipe.ingredient_links)
        if not old_names:
            continue
        overlap = len(new_names & old_names) / len(new_names | old_names)
        if overlap >= TOO_SIMILAR_RATIO:
            return recipe
    return None


def _avoid_info(existing: list[models.Recipe]) -> dict:
    """'다른 레시피'를 찾을 때 웹 검색에 알려줄 기존 레시피 정보 (재료, 이미 참고한 글)"""
    urls = []
    for recipe in existing:
        urls += [link.get("url") for link in recipe.source_links if link.get("url")]
        if recipe.source_url:
            urls.append(recipe.source_url)
    return {
        "ingredients": [sorted(_ingredient_names(r.ingredient_links)) for r in existing],
        "urls": list(dict.fromkeys(urls)),
    }


def search_and_save(db: Session, name: str, another: bool = False, user_id: int | None = None,
                    should_stop=None) -> schemas.ExternalFetchOut:
    """
    DB에 없는 레시피를 식품안전나라 -> TheMealDB -> 웹 검색 순서로 찾아서, 찾으면 DB에 저장.
    AI로 재료 정리/조리법 다듬기/번역을 해서 30초~1분 정도 걸릴 수 있음.
    이름이 정확히 같은 요리만 찾음 (김치찌개를 찾는데 완자김치찌개는 X)
    같은 원본 레시피가 다른 이름으로 이미 있으면 새로 만들지 않음 (사진 주소로 확인)

    another=True: 이미 저장된 레시피 '말고 다른' 레시피를 찾음 ("다른 김치찌개 레시피 알려줘")
      - 이미 저장된 원본은 건너뛰고 다음 곳에서 계속 찾음
      - 웹 검색에는 기존 레시피의 재료와 참고 글을 알려줘서 다른 레시피를 고르게 함
      - 찾은 레시피가 기존 것과 재료가 거의 같으면 저장하지 않음
      - 같은 이름(김치찌개)으로 하나 더 저장되고, 한 줄 소개로 구분함
      - 같은 이름의 레시피는 최대 MAX_RECIPES_PER_DISH개까지
    user_id: 찾아온 사람 -> 새로 저장한 레시피에 기록 (그 사람이 나중에 지울 수 있게)
    should_stop: '그만 찾기'를 눌렀는지 알려주는 함수. 다음 곳으로 넘어가기 전, 저장하기 직전에 확인
      (이미 보낸 웹 검색은 중간에 끊을 수 없어서, 응답이 오면 저장하지 않고 버림)
    """
    def stopped() -> bool:
        return bool(should_stop and should_stop())

    def stop_result() -> schemas.ExternalFetchOut:
        return schemas.ExternalFetchOut(query=name, found=False, message=f"'{name}' 찾기를 멈췄어요.", recipes=[])

    # 그 사이 다른 요청으로 이미 저장됐을 수도 있으니 한 번 더 확인
    existing, _ = split_by_name(db, name)
    if existing and not another:
        return schemas.ExternalFetchOut(
            query=name, found=True, source="DB",
            message=f"'{name}' 레시피가 이미 저장돼 있어요.", recipes=existing,
        )
    another = another and bool(existing)  # 저장된 게 없으면 평소처럼 찾으면 됨
    if another and len(existing) >= MAX_RECIPES_PER_DISH:
        return schemas.ExternalFetchOut(
            query=name, found=False,
            message=(
                f"'{name}' 레시피는 최대 {MAX_RECIPES_PER_DISH}개까지 저장할 수 있어요. "
                "마음에 안 드는 레시피를 지운 뒤 다시 찾아 주세요."
            ),
            recipes=[],
        )
    avoid = _avoid_info(existing) if another else None

    def is_saved(image_url: str) -> bool:
        return find_recipe_by_image(db, image_url) is not None

    errors = []
    skipped = []  # '다른 레시피'를 찾다가 건너뛴 이유
    for source_name, finder in recipe_fetcher.SOURCES:
        if stopped():
            return stop_result()
        try:
            payload = finder(name, is_saved=is_saved, avoid=avoid)
        except Exception as e:  # 외부 API 장애, 키 오류 등 -> 다음 곳에서 계속 찾음
            logger.error(f"{source_name} 검색 실패 ({name}): {e}")
            errors.append(source_name)
            continue
        if not payload:
            continue

        # 같은 원본 레시피가 다른 이름으로 이미 저장돼 있음 ('에어프라이어 에그롤' / '에어프라이어 춘권')
        if payload.get("already_saved"):
            recipe = find_recipe_by_image(db, payload["image_url"])
            if another:
                skipped.append(f"{source_name}의 레시피는 이미 저장돼 있어요")
                continue  # 다른 레시피를 찾는 중이니 다음 곳에서 계속
            return schemas.ExternalFetchOut(
                query=name, found=True, source="DB",
                message=f"{source_name}에서 찾은 레시피가 이미 '{recipe.name}'(으)로 저장돼 있어요.",
                recipes=[recipe],
            )

        if another:
            twin = _too_similar(payload, existing)
            if twin:
                logger.info(f"'{name}' 다른 레시피 찾기: {source_name} 결과가 기존 레시피(id={twin.id})와 거의 같아서 건너뜀")
                skipped.append(f"{source_name}에서 찾은 건 저장된 레시피와 거의 같았어요")
                continue
            if stopped():
                return stop_result()
            recipe = _save_found_recipe(db, payload, user_id)
            return schemas.ExternalFetchOut(
                query=name, found=True, source=source_name,
                message=f"{source_name}에서 다른 '{recipe.name}' 레시피를 찾아서 저장했어요.",
                recipes=[recipe],
            )

        # 찾은 레시피 이름이 이미 DB에 있으면 새로 만들지 않음
        same, _ = split_by_name(db, payload["name"])
        if not same and stopped():
            return stop_result()
        recipe = same[0] if same else _save_found_recipe(db, payload, user_id)
        return schemas.ExternalFetchOut(
            query=name, found=True, source=source_name,
            message=f"{source_name}에서 '{recipe.name}' 레시피를 찾아서 저장했어요.",
            recipes=[recipe],
        )

    if another:
        message = f"'{name}'의 다른 레시피를 찾지 못했어요."
        if skipped:
            message += " (" + ", ".join(skipped) + ")"
    else:
        message = f"'{name}' 레시피를 찾을 수 없어요."
    if errors:
        message += f" ({', '.join(errors)} 연결에 실패했어요. 잠시 후 다시 시도해 주세요.)"
    note = recipe_fetcher.missing_keys_note()
    if note:
        message += " " + note
    return schemas.ExternalFetchOut(query=name, found=False, message=message, recipes=[])


def _save_found_recipe(db: Session, payload: dict, user_id: int | None) -> models.Recipe:
    """외부에서 찾은 레시피를 저장하고, 찾아온 사람을 기록"""
    recipe = create_recipe(_RecipeInput(**payload), db)
    if user_id is not None:
        recipe.created_by = user_id
        db.commit()
        db.refresh(recipe)
    return recipe


@router.post("/fetch-external", response_model=schemas.ExternalFetchOut)
def fetch_external_recipe(
    q: str = Query(..., description="요리 이름 또는 문장"),
    user: models.User = Depends(require_user),
    db: Session = Depends(get_db),
):
    """(기다렸다가 결과를 바로 받는 방식) 지금 화면은 아래 /fetch-jobs 를 씀"""
    return search_and_save(db, recipe_fetcher.clean_dish_query(q), user_id=user.id)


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


def avoid_warning(db: Session, user_id: int | None, recipes: list) -> str:
    """
    찾은 레시피에 내 못 먹는 재료가 있으면 결과 문구 뒤에 붙일 경고 (없으면 빈 문자열)
    recipes: 검색 결과의 레시피 (화면용 형태여도 됨 -> 번호로 DB에서 다시 읽음)
    """
    matchers = avoid.load_matchers(db, user_id)
    ids = [r.id for r in recipes]
    if not matchers or not ids:
        return ""
    rows = db.execute(_recipe_query(db).where(models.Recipe.id.in_(ids))).scalars().all()
    hits = [h for r in rows for h in avoid.recipe_hits(matchers, r)]
    return avoid.warning_text(hits)


def search_job_work(job_id: str, name: str, another: bool = False, user_id: int | None = None):
    """작업 스레드에서 실행: 외부에서 찾아서 저장하고 결과를 돌려줌 ('그만 찾기'를 누르면 저장하지 않음)"""
    def work():
        db = SessionLocal()
        try:
            result = search_and_save(db, name, another=another, user_id=user_id,
                                     should_stop=lambda: jobs.is_cancelled(job_id))
            message = result.message
            if result.found:
                warning = avoid_warning(db, user_id, result.recipes)
                if warning:
                    message += " " + warning
            return {
                "found": result.found,
                "source": result.source,
                "message": message,
                "recipe_ids": [r.id for r in result.recipes],
            }
        finally:
            db.close()
    return work


@router.post("/fetch-jobs", response_model=schemas.FetchJobOut)
def start_fetch_job(
    q: str = Query(..., description="요리 이름 또는 문장"),
    another: bool = Query(False, description="True면 이미 저장된 레시피 말고 다른 레시피를 찾음"),
    user: models.User = Depends(require_user),  # 외부 찾기는 AI 요금이 들어서 로그인한 사람만
    db: Session = Depends(get_db),
):
    """외부 찾기 시작. 바로 작업 번호를 돌려주고, 실제 찾기는 서버가 뒤에서 계속 함."""
    name = recipe_fetcher.clean_dish_query(q)
    # 같은 요리를 찾는 중이면 그 작업을 그대로 (다른 레시피 찾기는 매번 새로)
    job, is_new = jobs.create("search", name, dedupe=not another, user_id=user.id)
    if is_new:
        jobs.run_in_background(job["id"], search_job_work(job["id"], name, another, user.id))
    return job_out(db, job)


@router.get("/fetch-jobs/{job_id}", response_model=schemas.FetchJobOut)
def get_fetch_job(job_id: str, db: Session = Depends(get_db)):
    """작업 진행 상황 (화면이 2초마다 물어봄). 레시피 찾기와 AI 채팅 작업 모두 여기서 확인."""
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="작업이 없어요. 서버가 다시 시작됐을 수 있어요.")
    return job_out(db, job)


@router.post("/fetch-jobs/{job_id}/cancel", response_model=schemas.FetchJobOut)
def cancel_fetch_job(job_id: str, user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """
    '그만 찾기': 진행 중인 찾기(레시피 찾기, AI 채팅 모두)를 멈춤. 시작한 사람(또는 관리자)만.
    이미 끝난 작업이면 그 결과를 그대로 돌려줌 (status "done")
    """
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="작업이 없어요. 이미 끝났거나 서버가 다시 시작됐을 수 있어요.")
    if job.get("user_id") != user.id and not is_admin(user):
        raise HTTPException(status_code=403, detail="내가 시작한 찾기만 멈출 수 있어요.")
    return job_out(db, jobs.cancel(job_id) or job)


@router.get("/{recipe_id}", response_model=schemas.RecipeOut)
def get_recipe(recipe_id: int, db: Session = Depends(get_db)):
    """레시피 상세 (필요 재료 + 단계별 조리법 + 영양 정보 포함)"""
    stmt = _recipe_query(db).where(models.Recipe.id == recipe_id)
    recipe = db.execute(stmt).scalar_one_or_none()
    if recipe is None:
        raise HTTPException(status_code=404, detail="레시피를 찾을 수 없습니다.")
    return recipe


@router.delete("/{recipe_id}")
def delete_recipe(recipe_id: int, user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """
    레시피 삭제. 그 레시피를 찾아온 사람 또는 관리자만.
    (적재 스크립트로 넣은 기본 레시피는 찾아온 사람이 없어서 관리자만 지울 수 있음)
    """
    recipe = db.get(models.Recipe, recipe_id)
    if recipe is None:
        raise HTTPException(status_code=404, detail="레시피를 찾을 수 없습니다.")
    if not (is_admin(user) or (recipe.created_by is not None and recipe.created_by == user.id)):
        raise HTTPException(status_code=403, detail="직접 찾아온 레시피만 지울 수 있어요.")
    db.delete(recipe)  # 레시피-재료 연결도 같이 지워짐 (냉장고 재료는 그대로)
    db.commit()
    return {"ok": True}


@router.get("/", response_model=list[schemas.RecipeMatchOut])
def recommend_recipes(
    response: Response,
    min_match: int = Query(1, description="최소 몇 개 이상 재료가 매칭되어야 하는지"),
    user: models.User = Depends(require_user),
    db: Session = Depends(get_db),
):
    """
    내 냉장고(Pantry) 재료 기준으로 만들 수 있는 레시피를 추천.
    - '항상 있는 재료'(소금, 간장 ...)는 있는 재료로도, 부족한 재료로도 세지 않음
    - 유통기한이 임박한(0~3일) 재료를 쓰는 레시피를 더 위로 올림
      (점수 = 맞는 재료 수 + 임박 재료 수, 같으면 부족한 재료가 적은 순)
    - 내 못 먹는 재료 (내 정보 탭)
      · 알레르기 재료가 확실히 들어 있으면 추천에서 뺌 (뺀 개수는 X-Avoid-Excluded 헤더로 알려줌)
      · 알레르기 성분이 있을 수 있거나(간장의 밀 등) 안 좋아하는 재료가 있으면 맨 뒤로
    """
    today = date.today()

    # 재료 이름 -> 가장 빠른 유통기한 (같은 재료가 여러 줄이면 제일 급한 것 기준)
    pantry_expiry: dict[str, date | None] = {}
    for p in user_pantry(db, user.id):
        name = p.ingredient.name
        current = pantry_expiry.get(name)
        if name not in pantry_expiry or (p.expires_on and (current is None or p.expires_on < current)):
            pantry_expiry[name] = p.expires_on

    if not pantry_expiry:
        raise HTTPException(
            status_code=400,
            detail="냉장고에 등록된 재료가 없습니다. 먼저 재료를 등록해주세요.",
        )

    staple_names = {i.name for i in user_staples(db, user.id)}
    matchers = avoid.load_matchers(db, user.id)
    excluded = 0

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
            hits = avoid.recipe_hits(matchers, recipe)
            if avoid.is_blocked(hits):
                excluded += 1
                continue
            results.append(
                schemas.RecipeMatchOut(
                    recipe=recipe,
                    matched_count=len(matched),
                    total_count=len(counted),
                    missing_ingredients=missing,
                    expiring_ingredients=expiring,
                    avoid_hits=hits,
                )
            )

    results.sort(
        key=lambda r: (
            bool(r.avoid_hits),  # 못 먹는 재료가 있을 수 있는 레시피는 맨 뒤로
            -(r.matched_count + len(r.expiring_ingredients)),
            len(r.missing_ingredients),
        )
    )
    response.headers["X-Avoid-Excluded"] = str(excluded)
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
    summary: str | None = None     # 한 줄 소개
    ingredients: list[_RecipeIngredientInput] = []

    # 1인분 기준 영양 정보
    calories: float | None = None
    carbs_g: float | None = None
    protein_g: float | None = None
    fat_g: float | None = None
    sodium_mg: float | None = None
    nutrition_estimated: bool = False  # True면 AI 추정치


def check_loader_access(request: Request, user: models.User | None = Depends(get_optional_user)):
    """
    레시피 직접 등록(POST /recipes)은 적재 스크립트용.
    - .env에 ADMIN_TOKEN이 없으면(내 PC) 그대로 허용 -> 적재 스크립트가 지금처럼 동작
    - ADMIN_TOKEN이 있으면(배포 서버) 헤더 X-Admin-Token이 맞거나 관리자로 로그인해야 함
    """
    token = os.getenv("ADMIN_TOKEN")
    if not token or request.headers.get("X-Admin-Token") == token or is_admin(user):
        return
    raise HTTPException(status_code=403, detail="레시피 직접 등록은 관리자만 할 수 있어요.")


@router.post("", response_model=schemas.RecipeOut, dependencies=[Depends(check_loader_access)])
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
        summary=payload.summary,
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
    user: models.User = Depends(require_user),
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
        result = consume_from_pantry(db, link.ingredient_id, amount, link.unit, user_id=user.id)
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
