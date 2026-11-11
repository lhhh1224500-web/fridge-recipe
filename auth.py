"""
회원가입 / 로그인 / 로그아웃 (아이디 + 비밀번호)

- 비밀번호는 그대로 저장하지 않고 PBKDF2 해시로 저장 (파이썬 기본 기능, 추가 설치 없음)
- 로그인 상태는 서명된 쿠키(세션)에 저장 -> main.py의 SessionMiddleware가 처리
- 다른 라우터에서 쓰는 것:
    require_user      : 로그인 필수 API에 Depends(require_user)
    get_optional_user : 로그인 안 해도 되는 곳에서 로그인한 사람이 누군지 알고 싶을 때
    is_admin          : 관리자인지 (.env의 ADMIN_USERNAMES에 적힌 아이디)
    login_session     : 로그인 상태를 세션에 넣음 (비밀번호를 바꾼 뒤에도 씀)
- 임시 비밀번호로 로그인하면(관리자가 초기화) 새 비밀번호를 정하기 전까지 다른 화면/기능을 못 씀
  -> main.py가 모든 경로에 password_change_gate를 걸어 둠
- 비밀번호를 바꾸거나 초기화하면 users.session_version이 올라가서 다른 기기의 로그인은 풀림
"""
import os
import re
import hashlib
import hmac
import secrets
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Form
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from database import get_db
import models
from categories import seed_default_staples

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])
templates = Jinja2Templates(directory="templates")

# 관리자 아이디 (쉼표로 여러 개). 관리자는 모든 레시피를 지울 수 있음
ADMIN_USERNAMES = {
    name.strip().lower() for name in os.getenv("ADMIN_USERNAMES", "").split(",") if name.strip()
}

USERNAME_RULE = re.compile(r"^[a-z0-9_]{3,20}$")
PASSWORD_MIN = 6
PBKDF2_ROUNDS = 200_000


# ---------------------------------------------------------------------------
# 비밀번호 해시
# ---------------------------------------------------------------------------
def hash_password(password: str) -> str:
    """'pbkdf2_sha256$반복수$소금$해시' 형태로 저장 (같은 비밀번호도 사람마다 다르게 저장됨)"""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), PBKDF2_ROUNDS).hex()
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, rounds, salt, digest = stored.split("$")
        check = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(rounds)).hex()
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(check, digest)


# ---------------------------------------------------------------------------
# 지금 로그인한 사람
# ---------------------------------------------------------------------------
def is_admin(user: models.User | None) -> bool:
    return bool(user) and user.username.lower() in ADMIN_USERNAMES


def _session_info(user: models.User) -> dict:
    """
    세션 쿠키에 넣을 정보 (화면 위쪽 닉네임 표시, 삭제 버튼 표시에 씀)
    sv: 로그인할 때의 session_version (비밀번호가 바뀌면 달라져서 로그인이 풀림)
    must_change: 임시 비밀번호로 로그인함 -> 새 비밀번호부터 정해야 함
    """
    return {
        "id": user.id, "username": user.username, "nickname": user.nickname, "is_admin": is_admin(user),
        "sv": user.session_version or 0, "must_change": bool(user.must_change_password),
    }


def login_session(request: Request, user: models.User):
    request.session["user"] = _session_info(user)


def get_optional_user(request: Request, db: Session = Depends(get_db)) -> models.User | None:
    """로그인했으면 그 사용자, 아니면 None"""
    info = request.session.get("user") or {}
    user_id = info.get("id")
    if not user_id:
        return None
    user = db.get(models.User, user_id)
    if user is None:  # 계정이 지워졌거나 DB가 바뀜 -> 로그아웃 처리
        request.session.pop("user", None)
        return None
    if info.get("sv", 0) != (user.session_version or 0):
        # 다른 기기에서 비밀번호를 바꿨거나 관리자가 초기화함 -> 이 기기는 다시 로그인
        request.session.pop("user", None)
        return None
    return user


def require_user(user: models.User | None = Depends(get_optional_user)) -> models.User:
    """로그인 필수 API용. 로그인 안 했으면 401"""
    if user is None:
        raise HTTPException(status_code=401, detail="로그인이 필요해요.")
    return user


# ---------------------------------------------------------------------------
# 임시 비밀번호로 로그인한 사람은 새 비밀번호를 정하기 전까지 다른 곳에 못 감
# ---------------------------------------------------------------------------
class PasswordChangeRequired(Exception):
    """main.py의 예외 처리기가 화면이면 /me/password 로 보내고, API면 403으로 답함"""


# 새 비밀번호를 정하기 전에도 갈 수 있는 곳
_ALLOWED_WHILE_TEMP = ("/me/password", "/auth/logout", "/auth/me", "/login", "/signup", "/health")


def password_change_gate(request: Request):
    """모든 경로에 걸어 두는 검사 (세션만 보고 판단해서 DB를 읽지 않음)"""
    info = request.session.get("user") or {}
    if info.get("must_change") and not request.url.path.startswith(_ALLOWED_WHILE_TEMP):
        raise PasswordChangeRequired()


def _safe_next(next_url: str | None) -> str:
    """로그인 후 돌아갈 주소 (우리 사이트 안의 주소만 허용)"""
    if next_url and next_url.startswith("/") and not next_url.startswith("//"):
        return next_url
    return "/"


# ---------------------------------------------------------------------------
# 처음 가입한 사람에게 로그인 전 데이터 옮겨 주기
# ---------------------------------------------------------------------------
def _give_old_data_to_first_user(db: Session, user: models.User):
    """
    로그인 기능을 넣기 전에 쓰던 냉장고 재료와 '항상 있는 재료'를 처음 가입한 사람에게 옮김.
    (혼자 쓰던 데이터를 잃지 않게)
    """
    for item in db.execute(select(models.PantryItem).where(models.PantryItem.user_id.is_(None))).scalars():
        item.user_id = user.id
    old_staples = db.execute(
        select(models.Ingredient).where(models.Ingredient.is_staple.is_(True))
    ).scalars().all()
    have = {
        sid for (sid,) in db.execute(
            select(models.UserStaple.ingredient_id).where(models.UserStaple.user_id == user.id)
        ).all()
    }
    for ingredient in old_staples:
        if ingredient.id not in have:
            db.add(models.UserStaple(user_id=user.id, ingredient_id=ingredient.id))
    db.commit()


# ---------------------------------------------------------------------------
# 화면 + 처리
# ---------------------------------------------------------------------------
def _auth_page(request: Request, mode: str, next_url: str, error: str = "", values: dict | None = None, status: int = 200):
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"mode": mode, "next": next_url, "error": error, "values": values or {}},
        status_code=status,
    )


@router.get("/login")
def login_page(request: Request, next: str = "/"):
    if request.session.get("user"):
        return RedirectResponse(_safe_next(next), status_code=303)
    return _auth_page(request, "login", _safe_next(next))


@router.get("/signup")
def signup_page(request: Request, next: str = "/"):
    if request.session.get("user"):
        return RedirectResponse(_safe_next(next), status_code=303)
    return _auth_page(request, "signup", _safe_next(next))


@router.post("/auth/login")
def login(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    username = username.strip().lower()
    user = db.execute(select(models.User).where(models.User.username == username)).scalar_one_or_none()
    if user is None or not verify_password(password, user.password_hash):
        return _auth_page(request, "login", _safe_next(next), "아이디 또는 비밀번호가 맞지 않아요.",
                          {"username": username}, status=400)
    login_session(request, user)
    if user.must_change_password:  # 임시 비밀번호로 로그인 -> 새 비밀번호부터
        return RedirectResponse("/me/password", status_code=303)
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/auth/signup")
def signup(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    password2: str = Form(""),
    nickname: str = Form(""),
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    username = username.strip().lower()
    nickname = nickname.strip()
    values = {"username": username, "nickname": nickname}

    error = ""
    if not USERNAME_RULE.match(username):
        error = "아이디는 영어 소문자, 숫자, _ 로 3~20자예요."
    elif len(password) < PASSWORD_MIN:
        error = f"비밀번호는 {PASSWORD_MIN}자 이상이어야 해요."
    elif password != password2:
        error = "비밀번호 확인이 맞지 않아요."
    elif not 1 <= len(nickname) <= 20:
        error = "닉네임은 1~20자로 적어 주세요."
    elif db.execute(select(models.User.id).where(models.User.username == username)).first():
        error = "이미 쓰고 있는 아이디예요."
    if error:
        return _auth_page(request, "signup", _safe_next(next), error, values, status=400)

    is_first = (db.execute(select(func.count(models.User.id))).scalar() or 0) == 0
    user = models.User(username=username, password_hash=hash_password(password), nickname=nickname)
    db.add(user)
    db.commit()
    db.refresh(user)

    seed_default_staples(db, user.id)  # 소금, 간장 같은 기본 양념을 '항상 있는 재료'로
    if is_first:
        _give_old_data_to_first_user(db, user)
        logger.info(f"첫 가입자 '{username}'에게 로그인 전 냉장고 데이터를 옮겼어요.")

    login_session(request, user)
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/auth/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/recipes-page", status_code=303)


@router.get("/auth/me")
def me(user: models.User | None = Depends(get_optional_user)):
    """지금 로그인한 사람 (로그인 안 했으면 null)"""
    if user is None:
        return None
    return _session_info(user)
