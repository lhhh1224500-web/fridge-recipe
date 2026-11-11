"""
내 정보 탭
- 닉네임 변경, 비밀번호 변경 (아이디는 바꿀 수 없음)
- 못 먹는 재료 (알레르기 / 안 좋아함) 등록 -> avoid.py가 레시피와 비교
- 내가 찾아온 레시피 목록
- 회원 탈퇴
- 관리자: 임시 비밀번호로 초기화, 간단한 현황
"""
import secrets
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, func, update, delete
from sqlalchemy.orm import Session, selectinload

from database import get_db
import models
import schemas
import avoid
from auth import (
    require_user, get_optional_user, is_admin, hash_password, verify_password, login_session, PASSWORD_MIN,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["account"])
templates = Jinja2Templates(directory="templates")

NICKNAME_MAX = 20
TEMP_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # 헷갈리는 글자(0/o, 1/l/i) 뺌


# ---------------------------------------------------------------------------
# 화면
# ---------------------------------------------------------------------------
@router.get("/me")
def me_page(request: Request, user: models.User | None = Depends(get_optional_user)):
    if user is None:
        return RedirectResponse("/login?next=/me", status_code=303)
    return templates.TemplateResponse(
        request=request, name="me.html",
        context={"me": user, "admin": is_admin(user), "force_password": False, "password_min": PASSWORD_MIN},
    )


@router.get("/me/password")
def password_page(request: Request, user: models.User | None = Depends(get_optional_user)):
    """임시 비밀번호로 로그인했을 때 오는 화면 (새 비밀번호만 정할 수 있음)"""
    if user is None:
        return RedirectResponse("/login?next=/me", status_code=303)
    if not user.must_change_password:
        return RedirectResponse("/me#password", status_code=303)
    return templates.TemplateResponse(
        request=request, name="me.html",
        context={"me": user, "admin": False, "force_password": True, "password_min": PASSWORD_MIN},
    )


# ---------------------------------------------------------------------------
# 기본 정보
# ---------------------------------------------------------------------------
@router.get("/me/info", response_model=schemas.MeOut)
def my_info(user: models.User = Depends(require_user)):
    return schemas.MeOut(
        username=user.username, nickname=user.nickname, created_at=user.created_at,
        is_admin=is_admin(user), must_change_password=bool(user.must_change_password),
    )


@router.patch("/me/nickname", response_model=schemas.MeOut)
def change_nickname(payload: schemas.NicknameIn, request: Request,
                    user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    nickname = payload.nickname.strip()
    if not 1 <= len(nickname) <= NICKNAME_MAX:
        raise HTTPException(status_code=400, detail=f"닉네임은 1~{NICKNAME_MAX}자로 적어 주세요.")
    user.nickname = nickname
    db.commit()
    login_session(request, user)  # 위쪽 이름 표시도 바로 바뀌게
    return my_info(user)


@router.post("/me/password")
def change_password(payload: schemas.PasswordChangeIn, request: Request,
                    user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """
    현재 비밀번호를 확인한 뒤 새 비밀번호로 바꿈 (로그인된 폰을 누가 잠깐 들고 있어도 못 바꾸게)
    바꾸면 다른 기기의 로그인은 풀리고, 지금 기기는 그대로 로그인 유지
    """
    if not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="현재 비밀번호가 맞지 않아요.")
    if len(payload.new_password) < PASSWORD_MIN:
        raise HTTPException(status_code=400, detail=f"새 비밀번호는 {PASSWORD_MIN}자 이상이어야 해요.")
    if payload.new_password != payload.new_password2:
        raise HTTPException(status_code=400, detail="새 비밀번호 확인이 맞지 않아요.")
    if payload.new_password == payload.current_password:
        raise HTTPException(status_code=400, detail="지금과 다른 비밀번호로 정해 주세요.")

    user.password_hash = hash_password(payload.new_password)
    user.must_change_password = False
    user.session_version = (user.session_version or 0) + 1
    db.commit()
    login_session(request, user)
    return {"ok": True, "message": "비밀번호를 바꿨어요. 다른 기기에서는 다시 로그인해야 해요."}


# ---------------------------------------------------------------------------
# 못 먹는 재료
# ---------------------------------------------------------------------------
def _avoid_out(item: models.UserAvoid) -> schemas.AvoidOut:
    info = avoid.describe(item.term)
    return schemas.AvoidOut(id=item.id, term=item.term, level=item.level, **info)


@router.get("/me/avoids", response_model=list[schemas.AvoidOut])
def list_avoids(user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    return [_avoid_out(a) for a in avoid.user_avoids(db, user.id)]


@router.post("/me/avoids", response_model=schemas.AvoidOut)
def add_avoid(payload: schemas.AvoidIn, user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """등록 (이미 있는 이름이면 단계만 바꿈: 안 좋아함 -> 알레르기 등)"""
    term = " ".join(payload.term.split())
    if not 1 <= len(term) <= avoid.MAX_TERM_LEN:
        raise HTTPException(status_code=400, detail=f"재료 이름은 1~{avoid.MAX_TERM_LEN}자로 적어 주세요.")
    if payload.level not in avoid.LEVELS:
        raise HTTPException(status_code=400, detail="알레르기 또는 안 좋아함 중에서 골라 주세요.")

    items = avoid.user_avoids(db, user.id)
    same = next((a for a in items if avoid.norm(a.term) == avoid.norm(term)), None)
    if same:
        same.level = payload.level
        db.commit()
        return _avoid_out(same)
    if len(items) >= avoid.MAX_TERMS:
        raise HTTPException(status_code=400, detail=f"최대 {avoid.MAX_TERMS}개까지 등록할 수 있어요.")
    item = models.UserAvoid(user_id=user.id, term=term, level=payload.level)
    db.add(item)
    db.commit()
    db.refresh(item)
    return _avoid_out(item)


@router.delete("/me/avoids/{avoid_id}")
def delete_avoid(avoid_id: int, user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    item = db.get(models.UserAvoid, avoid_id)
    if item is None or item.user_id != user.id:  # 남의 것은 있는지도 알려주지 않음
        raise HTTPException(status_code=404, detail="등록된 재료가 없어요.")
    db.delete(item)
    db.commit()
    return {"ok": True}


@router.post("/me/avoid-check", response_model=schemas.AvoidCheckOut)
def check_recipes(payload: schemas.AvoidCheckIn, user: models.User = Depends(require_user),
                  db: Session = Depends(get_db)):
    """화면에 보이는 레시피들에 내 못 먹는 재료가 있는지 (레시피 카드/상세 화면의 경고 표시용)"""
    ids = list(dict.fromkeys(payload.recipe_ids))[:100]
    matchers = avoid.load_matchers(db, user.id)
    result: dict[int, list[schemas.AvoidHit]] = {i: [] for i in ids}
    if matchers and ids:
        stmt = select(models.Recipe).options(
            selectinload(models.Recipe.ingredient_links).selectinload(models.RecipeIngredient.ingredient)
        ).where(models.Recipe.id.in_(ids))
        for recipe in db.execute(stmt).scalars().all():
            result[recipe.id] = [schemas.AvoidHit(**h) for h in avoid.recipe_hits(matchers, recipe)]
    return schemas.AvoidCheckOut(has_avoids=bool(matchers), disclaimer=avoid.DISCLAIMER, hits=result)


# ---------------------------------------------------------------------------
# 내가 찾아온 레시피
# ---------------------------------------------------------------------------
@router.get("/me/recipes", response_model=list[schemas.RecipeOut])
def my_recipes(user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    stmt = select(models.Recipe).options(
        selectinload(models.Recipe.ingredient_links).selectinload(models.RecipeIngredient.ingredient)
    ).where(models.Recipe.created_by == user.id).order_by(models.Recipe.name, models.Recipe.id)
    return db.execute(stmt).scalars().all()


# ---------------------------------------------------------------------------
# 회원 탈퇴
# ---------------------------------------------------------------------------
@router.post("/me/delete")
def delete_account(payload: schemas.DeleteAccountIn, request: Request,
                   user: models.User = Depends(require_user), db: Session = Depends(get_db)):
    """
    비밀번호 확인 후 탈퇴.
    - 지움: 계정, 내 냉장고, 항상 있는 재료, 못 먹는 재료
    - 남김: 내가 찾아온 레시피 (다른 사람도 쓰니까) -> '찾아온 사람' 표시만 비움 (이후 관리자만 삭제 가능)
    """
    if not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=400, detail="비밀번호가 맞지 않아요.")
    uid = user.id
    db.execute(delete(models.PantryItem).where(models.PantryItem.user_id == uid))
    db.execute(delete(models.UserStaple).where(models.UserStaple.user_id == uid))
    db.execute(delete(models.UserAvoid).where(models.UserAvoid.user_id == uid))
    db.execute(update(models.Recipe).where(models.Recipe.created_by == uid).values(created_by=None))
    db.delete(user)
    db.commit()
    request.session.clear()
    logger.info(f"회원 탈퇴: id={uid}")
    return {"ok": True}


# ---------------------------------------------------------------------------
# 관리자
# ---------------------------------------------------------------------------
def require_admin(user: models.User = Depends(require_user)) -> models.User:
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="관리자만 할 수 있어요.")
    return user


def make_temp_password() -> str:
    """'k7m2-p9qx' 처럼 읽어 주기 쉬운 임시 비밀번호"""
    chars = [secrets.choice(TEMP_PASSWORD_ALPHABET) for _ in range(8)]
    return "".join(chars[:4]) + "-" + "".join(chars[4:])


@router.post("/admin/reset-password", response_model=schemas.TempPasswordOut)
def reset_password(payload: schemas.ResetPasswordIn, admin: models.User = Depends(require_admin),
                   db: Session = Depends(get_db)):
    """
    비밀번호를 잊은 회원에게 임시 비밀번호를 만들어 줌 (화면에 한 번만 보여줌, DB에는 해시만 저장)
    - 그 사람의 다른 기기 로그인은 모두 풀림
    - 임시 비밀번호로 로그인하면 새 비밀번호부터 정해야 함
    """
    username = payload.username.strip().lower()
    target = db.execute(select(models.User).where(models.User.username == username)).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=404, detail="그 아이디로 가입한 사람이 없어요.")
    if target.id == admin.id:
        raise HTTPException(status_code=400, detail="내 비밀번호는 위쪽 '비밀번호 변경'에서 바꿔 주세요.")
    temp = make_temp_password()
    target.password_hash = hash_password(temp)
    target.must_change_password = True
    target.session_version = (target.session_version or 0) + 1
    db.commit()
    logger.info(f"관리자 '{admin.username}'가 '{target.username}'의 비밀번호를 초기화함")
    return schemas.TempPasswordOut(username=target.username, nickname=target.nickname, temp_password=temp)


@router.get("/admin/stats")
def admin_stats(admin: models.User = Depends(require_admin), db: Session = Depends(get_db)):
    count = lambda model: db.execute(select(func.count()).select_from(model)).scalar() or 0  # noqa: E731
    return {
        "users": count(models.User),
        "recipes": count(models.Recipe),
        "found_by_users": db.execute(
            select(func.count()).select_from(models.Recipe).where(models.Recipe.created_by.is_not(None))
        ).scalar() or 0,
    }
