from datetime import date
from typing import Optional, List
from pydantic import BaseModel


# ---------- Ingredient ----------
class IngredientCreate(BaseModel):
    name: str


class IngredientOut(BaseModel):
    id: int
    name: str
    category: Optional[str] = None  # 채소, 고기 ... (아직 분류 전이면 null)
    is_staple: bool = False         # 항상 있는 기본 양념이면 True

    class Config:
        from_attributes = True


# ---------- Pantry (내 냉장고) ----------
class PantryItemCreate(BaseModel):
    ingredient_name: str
    quantity: Optional[float] = None
    unit: Optional[str] = None
    expires_on: Optional[date] = None  # 비우면 카테고리별 기본 보관 일수로 자동 계산


class PantryItemOut(BaseModel):
    id: int
    ingredient: IngredientOut
    quantity: Optional[float]
    unit: Optional[str]
    added_on: Optional[date] = None
    expires_on: Optional[date] = None

    class Config:
        from_attributes = True


# ---------- Recipe ----------
class RecipeIngredientOut(BaseModel):
    ingredient: IngredientOut
    amount: Optional[float]
    unit: Optional[str]

    class Config:
        from_attributes = True


class RecipeStepOut(BaseModel):
    """조리 단계 1개 (사진이 있으면 image_url이 채워짐, 없으면 null)"""
    step_number: int
    text: str
    image_url: Optional[str] = None


class SourceLinkOut(BaseModel):
    """인터넷 레시피와 관련된 글 1개 (서버가 직접 열어서 확인한 페이지)"""
    url: str
    title: Optional[str] = None
    cited: bool = False  # True: 참고한 글 (AI가 답에 직접 인용) / False: 함께 본 글 (검색하면서 본 글)


class RecipeOut(BaseModel):
    id: int
    name: str
    cuisine: Optional[str]
    instructions: Optional[str]  # 단계 정보가 없는 예전 방식 레시피를 위한 폴백 텍스트
    steps: List[RecipeStepOut] = []  # 있으면 이걸 우선 사용해서 사진과 함께 보여줌
    cook_time_minutes: Optional[int]
    servings: Optional[int]
    image_url: Optional[str]
    source: Optional[str] = None      # "식품안전나라(식약처)", "TheMealDB", "웹 검색" ...
    source_url: Optional[str] = None  # 인터넷에서 찾은 레시피면 첫 번째 참고 글 주소
    source_links: List[SourceLinkOut] = []  # 인터넷에서 찾은 레시피의 참고한 글 + 함께 본 글 (확인된 것만)
    summary: Optional[str] = None     # 한 줄 소개 (같은 이름의 레시피가 여러 개일 때 구분용)
    created_by: Optional[int] = None  # 찾아온 사람의 번호 (그 사람과 관리자만 삭제 가능)
    ingredients: List[RecipeIngredientOut] = []

    # 1인분 기준 영양 정보
    calories: Optional[float] = None
    carbs_g: Optional[float] = None
    protein_g: Optional[float] = None
    fat_g: Optional[float] = None
    sodium_mg: Optional[float] = None
    nutrition_estimated: Optional[bool] = False

    class Config:
        from_attributes = True


class RecipeLookupOut(BaseModel):
    """검색: 문장에서 뽑은 요리 이름 + DB에서 찾은 레시피"""
    query: str                      # "부대찌개 레시피 알려줘" -> "부대찌개"
    recipes: List[RecipeOut] = []   # 이름이 정확히 같은 레시피 (김치찌개)
    similar: List[RecipeOut] = []   # 이름에 검색어가 들어간 다른 레시피 (완자김치찌개)


class ExternalFetchOut(BaseModel):
    """DB에 없을 때 외부(식약처 -> TheMealDB)에서 찾아본 결과"""
    query: str
    found: bool
    source: Optional[str] = None    # "식품안전나라", "TheMealDB", 이미 있었으면 "DB"
    message: str
    recipes: List[RecipeOut] = []


class FetchJobOut(BaseModel):
    """
    서버가 뒤에서 처리하는 작업 (화면을 옮겨도 계속 진행)
    - kind "search": 레시피 이름으로 외부에서 찾기
    - kind "chat":   AI 채팅 질문 (DB에 없는 요리면 외부 찾기까지 이어서 함)
    """
    job_id: str
    kind: str = "search"
    query: str                      # 찾는 요리 이름 (채팅은 요리 이름을 알기 전엔 질문 글)
    status: str                     # "running" 진행 중 / "done" 끝남 / "cancelled" 그만 찾기로 멈춤
    stage: Optional[str] = None     # 채팅: "thinking" AI 답변 중 / "searching" 외부에서 찾는 중
    reply: Optional[str] = None     # 채팅: AI 답변
    missing_dish: Optional[str] = None  # 채팅: DB에 없어서 외부에서 찾은 요리 이름
    found: Optional[bool] = None    # 끝났을 때만: 찾았는지
    source: Optional[str] = None
    message: Optional[str] = None
    recipes: List[RecipeOut] = []


class RecipeMatchOut(BaseModel):
    recipe: RecipeOut
    matched_count: int
    total_count: int
    missing_ingredients: List[str]
    expiring_ingredients: List[str] = []  # 이 레시피에 쓰이는 재료 중 유통기한 임박(0~3일)한 것


# ---------- Chat ----------
class ChatRequest(BaseModel):
    message: str


class ChatResponse(BaseModel):
    reply: str
    added_ingredients: List[str] = []


# ---------- Recipe Chat (레시피 검색 채팅) ----------
class ChatHistoryItem(BaseModel):
    role: str  # "user" 또는 "assistant"
    content: str


class RecipeChatRequest(BaseModel):
    message: str
    history: List[ChatHistoryItem] = []


class RecipeChatResponse(BaseModel):
    reply: str
    recipes: List[RecipeOut] = []
    # 사용자가 특정 요리를 물었는데 DB에 없으면 그 요리 이름 (외부 검색을 이어서 함)
    missing_dish: Optional[str] = None
    # True면 '이미 있는 레시피 말고 다른 레시피'를 찾아야 함 ("다른 김치찌개 레시피 알려줘")
    find_another: bool = False
