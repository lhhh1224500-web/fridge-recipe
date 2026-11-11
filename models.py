import json

from datetime import datetime

from sqlalchemy import Column, Integer, String, Float, ForeignKey, Text, Boolean, Date, DateTime, UniqueConstraint
from sqlalchemy.orm import relationship

from database import Base


class User(Base):
    """회원 (아이디 + 비밀번호 로그인)"""
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(30), unique=True, nullable=False, index=True)  # 로그인 아이디 (영문 소문자/숫자/_)
    password_hash = Column(String(200), nullable=False)  # 비밀번호는 그대로 저장하지 않고 해시만 저장
    nickname = Column(String(30), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    # 관리자가 임시 비밀번호로 바꿔 준 상태 -> 로그인하면 새 비밀번호부터 정해야 함
    must_change_password = Column(Boolean, nullable=False, default=False, server_default="0")
    # 비밀번호를 바꾸거나 초기화하면 1씩 올림 -> 다른 기기에 남은 로그인(세션)은 자동으로 풀림
    session_version = Column(Integer, nullable=False, default=0, server_default="0")


class UserAvoid(Base):
    """
    사용자별 못 먹는 재료 (본인만 볼 수 있는 건강 정보, 회원 탈퇴하면 같이 지움)
    term: 등록한 이름 그대로 ('새우', '갑각류', '오이' ...) -> 묶음/비슷한 이름은 avoid.py가 펼쳐서 확인
    level: "allergy" 알레르기(추천에서 뺌, 빨간 경고) / "dislike" 안 좋아함(추천 순위 뒤로, 회색 표시)
    """
    __tablename__ = "user_avoids"
    __table_args__ = (UniqueConstraint("user_id", "term", name="uq_user_avoid"),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    term = Column(String(30), nullable=False)
    level = Column(String(10), nullable=False, default="allergy")


class UserStaple(Base):
    """사용자별 '항상 있는 재료' (소금, 간장 ...) -> 레시피 추천에서 부족한 재료로 세지 않음"""
    __tablename__ = "user_staples"
    __table_args__ = (UniqueConstraint("user_id", "ingredient_id", name="uq_user_staple"),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    ingredient_id = Column(Integer, ForeignKey("ingredients.id"), nullable=False)

    ingredient = relationship("Ingredient")


class Ingredient(Base):
    """재료 마스터 테이블. 예: 대파, 계란, 돼지고기"""
    __tablename__ = "ingredients"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), unique=True, nullable=False, index=True)
    # 보유 재료 목록에서 묶어 보여줄 분류 (채소, 고기 ...). 비어 있으면 아직 분류 전.
    category = Column(String(30), nullable=True, index=True)
    # (예전 방식) 로그인 전에 쓰던 '항상 있는 재료' 표시. 지금은 사용자별 UserStaple을 씀.
    # 처음 가입한 사람에게 이 표시를 옮겨 줄 때만 사용
    is_staple = Column(Boolean, nullable=False, default=False, server_default="0")

    recipe_links = relationship("RecipeIngredient", back_populates="ingredient")


class IngredientAlias(Base):
    """AI가 판단해서 저장한 별칭. 예: '달걀' -> 계란 재료. 같은 이름이 또 들어오면 AI 없이 바로 처리."""
    __tablename__ = "ingredient_aliases"

    id = Column(Integer, primary_key=True, index=True)
    alias = Column(String(100), unique=True, nullable=False, index=True)
    ingredient_id = Column(Integer, ForeignKey("ingredients.id"), nullable=False)

    ingredient = relationship("Ingredient")


class Recipe(Base):
    """레시피 기본 정보 테이블"""
    __tablename__ = "recipes"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False, index=True)
    cuisine = Column(String(50), nullable=True, index=True)
    instructions = Column(Text, nullable=True)  # 조리법 전체를 하나의 텍스트로 (예전 방식, 폴백용)
    # 단계별 목록(JSON 문자열)을 저장: [{"step_number":1,"text":"...","image_url":"..."}, ...]
    # 사진이 있는 단계는 image_url이 채워지고, 없으면 null.
    steps_json = Column(Text, nullable=True)
    cook_time_minutes = Column(Integer, nullable=True)
    servings = Column(Integer, nullable=True)
    image_url = Column(String(500), nullable=True)
    source = Column(String(100), nullable=True)
    # 인터넷에서 찾아온 레시피면 참고한 페이지 주소 (첫 번째 참고 글, 예전 방식)
    source_url = Column(String(500), nullable=True)
    # 인터넷에서 찾아온 레시피가 참고한 글 목록(JSON 문자열): [{"url": "...", "title": "..."}, ...]
    # 서버가 페이지를 직접 열어서 제목에 요리 이름이 있는지 확인한 것만 저장됨
    source_links_json = Column(Text, nullable=True)
    # 한 줄 소개 (같은 이름의 레시피가 여러 개일 때 구분용. 예: "목살과 멸치육수로 깊은 맛")
    summary = Column(String(200), nullable=True)
    # 이 레시피를 '찾아온' 사용자 (외부에서 찾아 저장한 사람). 적재 스크립트로 넣은 기본 레시피는 비어 있음
    # -> 찾아온 사람(또는 관리자)만 삭제할 수 있음
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)

    # 1인분 기준 영양 정보
    calories = Column(Float, nullable=True)
    carbs_g = Column(Float, nullable=True)
    protein_g = Column(Float, nullable=True)
    fat_g = Column(Float, nullable=True)
    sodium_mg = Column(Float, nullable=True)
    nutrition_estimated = Column(Boolean, default=False)  # True면 AI 추정치

    ingredient_links = relationship(
        "RecipeIngredient", back_populates="recipe", cascade="all, delete-orphan"
    )

    @property
    def ingredients(self):
        """schemas.RecipeOut의 'ingredients' 필드와 이름을 맞추기 위한 프로퍼티."""
        return self.ingredient_links

    @property
    def source_links(self):
        """source_links_json(문자열) -> 리스트. 없으면 빈 리스트."""
        if not self.source_links_json:
            return []
        try:
            return json.loads(self.source_links_json)
        except (json.JSONDecodeError, TypeError):
            return []

    @property
    def steps(self):
        """
        steps_json(문자열)을 파이썬 리스트로 파싱해서 돌려줌.
        저장된 값이 없으면 빈 리스트.
        """
        if not self.steps_json:
            return []
        try:
            return json.loads(self.steps_json)
        except (json.JSONDecodeError, TypeError):
            return []


class RecipeIngredient(Base):
    """레시피와 재료를 이어주는 매핑 테이블."""
    __tablename__ = "recipe_ingredients"

    id = Column(Integer, primary_key=True, index=True)
    recipe_id = Column(Integer, ForeignKey("recipes.id"), nullable=False)
    ingredient_id = Column(Integer, ForeignKey("ingredients.id"), nullable=False)
    amount = Column(Float, nullable=True)
    unit = Column(String(30), nullable=True)

    recipe = relationship("Recipe", back_populates="ingredient_links")
    ingredient = relationship("Ingredient", back_populates="recipe_links")


class PantryItem(Base):
    """사용자가 '지금 집에 있다'고 등록한 재료 (내 냉장고 재고)"""
    __tablename__ = "pantry_items"

    id = Column(Integer, primary_key=True, index=True)
    # 누구의 냉장고인지 (로그인 전에 넣은 재료는 비어 있음 -> 처음 가입한 사람에게 옮겨 줌)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    ingredient_id = Column(Integer, ForeignKey("ingredients.id"), nullable=False)
    quantity = Column(Float, nullable=True)
    unit = Column(String(30), nullable=True)
    added_on = Column(Date, nullable=True)    # 처음 냉장고에 넣은 날
    expires_on = Column(Date, nullable=True)  # 유통기한 (직접 안 넣으면 카테고리별 기본값)

    ingredient = relationship("Ingredient")
