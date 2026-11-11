from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import select

from database import get_db
import models
import schemas
from synonyms import canonicalize
from ingredient_resolver import find_same_ingredient
from pantry_utils import add_to_pantry
from categories import CATEGORIES, ensure_category
from auth import require_user, is_admin

router = APIRouter(prefix="/ingredients", tags=["ingredients"])


def _get_by_name(db: Session, name: str) -> models.Ingredient | None:
    return db.execute(
        select(models.Ingredient).where(models.Ingredient.name == name)
    ).scalar_one_or_none()


def get_or_create_ingredient(db: Session, name: str) -> models.Ingredient:
    """
    재료 이름을 받아 '같은 재료'로 통일된 Ingredient를 돌려준다.
    1) 기본 사전 -> 2) DB 이름 일치 -> 3) 학습된 별칭 -> 4) AI 판단 -> 5) 새 재료 등록
    """
    original = name.strip()

    # 1) 기본 사전으로 대표 이름 통일 (달걀 -> 계란 등)
    name = canonicalize(original)

    # 2) 이미 같은 이름의 재료가 있으면 그대로 사용
    ingredient = _get_by_name(db, name)
    if ingredient is not None:
        return ingredient

    # 3) 이전에 AI가 판단해서 저장해 둔 별칭이면 AI 호출 없이 사용
    alias_row = db.execute(
        select(models.IngredientAlias).where(models.IngredientAlias.alias == name)
    ).scalar_one_or_none()
    if alias_row is not None:
        return alias_row.ingredient

    # 4) 처음 보는 이름: 기존 재료 중 같은 게 있는지 AI에게 물어봄
    existing_names = [
        n for (n,) in db.execute(select(models.Ingredient.name)).all()
    ]
    matched_name = find_same_ingredient(name, existing_names)
    if matched_name:
        matched = _get_by_name(db, matched_name)
        if matched is not None:
            # 다음부터는 AI 없이 바로 처리되도록 별칭으로 저장
            db.add(models.IngredientAlias(alias=name, ingredient_id=matched.id))
            db.commit()
            return matched

    # 5) 정말 새로운 재료 -> 등록
    ingredient = models.Ingredient(name=name)
    db.add(ingredient)
    db.commit()
    db.refresh(ingredient)
    return ingredient


@router.get("", response_model=list[schemas.IngredientOut])
def list_ingredients(db: Session = Depends(get_db)):
    """재료 마스터 전체 목록 (자동완성 등에 활용 가능)"""
    return db.execute(select(models.Ingredient)).scalars().all()


@router.get("/aliases")
def list_aliases(db: Session = Depends(get_db)):
    """AI가 판단해서 저장한 별칭 목록 (잘못 합쳐진 게 없는지 확인용)"""
    rows = db.execute(select(models.IngredientAlias)).scalars().all()
    return [
        {"id": r.id, "alias": r.alias, "ingredient": r.ingredient.name} for r in rows
    ]


@router.delete("/aliases/{alias_id}")
def remove_alias(alias_id: int, user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """잘못 합쳐진 별칭 삭제 (이후 같은 이름이 들어오면 AI가 다시 판단). 모두가 같이 쓰는 데이터라 관리자만"""
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="관리자만 할 수 있어요.")
    row = db.get(models.IngredientAlias, alias_id)
    if row is None:
        raise HTTPException(status_code=404, detail="해당 별칭을 찾을 수 없습니다.")
    db.delete(row)
    db.commit()
    return {"ok": True}


def user_pantry(db: Session, user_id: int) -> list[models.PantryItem]:
    """이 사용자의 냉장고 재료 전부"""
    stmt = select(models.PantryItem).where(models.PantryItem.user_id == user_id)
    return db.execute(stmt).scalars().all()


def user_staples(db: Session, user_id: int) -> list[models.Ingredient]:
    """이 사용자의 '항상 있는 재료' (이름 순)"""
    stmt = (
        select(models.Ingredient)
        .join(models.UserStaple, models.UserStaple.ingredient_id == models.Ingredient.id)
        .where(models.UserStaple.user_id == user_id)
        .order_by(models.Ingredient.name)
    )
    return db.execute(stmt).scalars().all()


def _my_item(db: Session, item_id: int, user: models.User) -> models.PantryItem:
    """내 냉장고의 항목만 (다른 사람 항목이면 없는 것처럼 404)"""
    item = db.get(models.PantryItem, item_id)
    if item is None or item.user_id != user.id:
        raise HTTPException(status_code=404, detail="해당 항목을 찾을 수 없습니다.")
    return item


@router.get("/pantry", response_model=list[schemas.PantryItemOut])
def list_pantry(user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """내 냉장고에 있는 재료 목록 조회"""
    return user_pantry(db, user.id)


@router.post("/pantry", response_model=schemas.PantryItemOut)
def add_pantry_item(item: schemas.PantryItemCreate, user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """
    내 냉장고에 재료 추가.
    같은 재료가 이미 있으면 새 줄을 만들지 않고 수량을 더함 (계란 3개 + 2개 -> 계란 5개).
    """
    ingredient = get_or_create_ingredient(db, item.ingredient_name)
    return add_to_pantry(db, ingredient.id, item.quantity, item.unit, item.expires_on, user_id=user.id)


class PantryItemUpdate(BaseModel):
    """보유 재료 직접 수정용 입력. 보내지 않은 값은 그대로 둠."""
    quantity: float | None = None
    unit: str | None = None
    category: str | None = None  # 채소, 고기 ... (재료 자체의 분류라 같은 재료 전체에 적용)
    expires_on: date | None = None  # 유통기한. null을 직접 보내면 기한을 지움


@router.patch("/pantry/{item_id}")
def update_pantry_item(item_id: int, payload: PantryItemUpdate, user: models.User = Depends(require_user),
                       db: Session = Depends(get_db)):
    """
    실제 남은 양이나 카테고리를 직접 고침. (DB엔 계란 3개인데 실제로는 2개일 때)
    수량을 0 이하로 고치면 다 쓴 것으로 보고 냉장고에서 뺌.
    """
    item = _my_item(db, item_id, user)

    if payload.category is not None:
        if payload.category not in CATEGORIES:
            raise HTTPException(status_code=400, detail="없는 카테고리입니다.")
        item.ingredient.category = payload.category

    # 보낸 값만 반영 (expires_on을 아예 안 보내면 그대로, null로 보내면 지움)
    if "expires_on" in payload.model_fields_set:
        item.expires_on = payload.expires_on

    if payload.quantity is not None and payload.quantity <= 0:
        db.delete(item)
        db.commit()
        return {"ok": True, "deleted": True}

    if payload.quantity is not None:
        item.quantity = round(payload.quantity, 4)
        if payload.unit is not None:
            item.unit = payload.unit.strip() or None

    db.commit()
    db.refresh(item)
    return {
        "ok": True,
        "deleted": False,
        "id": item.id,
        "quantity": item.quantity,
        "unit": item.unit,
        "category": item.ingredient.category,
        "expires_on": item.expires_on,
    }


# ---------- 항상 있는 재료 (기본 양념) ----------
class StapleCreate(BaseModel):
    name: str


@router.get("/staples")
def list_staples(user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """내 '항상 있는 재료' 목록 (레시피 추천에서 부족한 재료로 세지 않음)"""
    return [{"id": r.id, "name": r.name} for r in user_staples(db, user.id)]


@router.post("/staples")
def add_staple(payload: StapleCreate, user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """내 '항상 있는 재료'에 추가 (달걀 -> 계란처럼 이름은 자동 통일)"""
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="재료 이름을 입력해 주세요.")
    ingredient = get_or_create_ingredient(db, name)
    ensure_category(db, ingredient)
    exists = db.execute(
        select(models.UserStaple).where(
            models.UserStaple.user_id == user.id, models.UserStaple.ingredient_id == ingredient.id
        )
    ).scalar_one_or_none()
    if exists is None:
        db.add(models.UserStaple(user_id=user.id, ingredient_id=ingredient.id))
    db.commit()
    return {"ok": True, "id": ingredient.id, "name": ingredient.name}


@router.delete("/staples/{ingredient_id}")
def remove_staple(ingredient_id: int, user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """내 '항상 있는 재료'에서 빼기 (재료 자체는 지우지 않음)"""
    row = db.execute(
        select(models.UserStaple).where(
            models.UserStaple.user_id == user.id, models.UserStaple.ingredient_id == ingredient_id
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="해당 재료를 찾을 수 없습니다.")
    db.delete(row)
    db.commit()
    return {"ok": True}


@router.delete("/pantry/{item_id}")
def remove_pantry_item(item_id: int, user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """다 써버린 재료를 냉장고 목록에서 삭제"""
    item = _my_item(db, item_id, user)
    db.delete(item)
    db.commit()
    return {"ok": True}
