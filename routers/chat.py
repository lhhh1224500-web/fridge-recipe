import os
import re
import json
import base64
import logging

from fastapi import APIRouter, Depends, UploadFile, File, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from dotenv import load_dotenv

from database import get_db
import models
import schemas
from routers.ingredients import get_or_create_ingredient
from pantry_utils import add_to_pantry, parse_quantity
from synonyms import canonicalize
from auth import require_user

load_dotenv()
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["chat"])

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")  # 비전(이미지)도 지원하는 모델

# 사진 하나당 처리할 최대 용량 (5MB) - 너무 큰 이미지로 인한 과금/지연 방지
MAX_PHOTO_SIZE_BYTES = 5 * 1024 * 1024

# OpenAI에게 "이 형식으로만 답해"라고 강제하기 위한 tool(function) 정의.
# 텍스트 채팅과 사진 인식 둘 다 이 tool을 공통으로 재사용함.
EXTRACT_INGREDIENTS_TOOL = {
    "type": "function",
    "function": {
        "name": "extract_ingredients",
        "description": "문장 또는 이미지에서 확인되는 식재료와 수량을 추출한다.",
        "parameters": {
            "type": "object",
            "properties": {
                "ingredients": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "재료 이름 (예: 대파, 계란)"},
                            "quantity": {
                                "type": "string",
                                "description": (
                                    "수량. 반드시 아라비아 숫자+단위로 (예: 3개, 200g, 1.5kg). "
                                    "한글 수는 숫자로 바꿔라 (두 개 -> 2개, 반 개 -> 0.5개). "
                                    "수량을 말하지 않았으면 빈 문자열."
                                ),
                            },
                        },
                        "required": ["name"],
                    },
                }
            },
            "required": ["ingredients"],
        },
    },
}


# ---------------------------------------------------------------------------
# 텍스트 채팅 파싱
# ---------------------------------------------------------------------------
# 대체 파서에서 수량을 찾는 패턴 (예: 3개, 200g, 1.5kg, 2 개)
_FALLBACK_QTY = re.compile(
    r"(\d+(?:\.\d+)?)\s*(kg|g|ml|l|개|큰술|작은술|컵|단|모|봉지|팩|마리)?",
    re.IGNORECASE,
)


# 대체 파서에서 재료 이름 뒤에 붙는 말 (예: "대파 있어요", "계란 있음.")
_FALLBACK_TAIL = re.compile(r"\s*(있어요|있어|있음|있고|있다|있습니다|있네|추가해\s*줘|넣어\s*줘)?[\s.!~]*$")


def _fallback_parse(message: str) -> list[dict]:
    """
    OpenAI 키가 없을 때 쓰는 아주 단순한 대체 파서 (개발/테스트용).
    "계란 3개랑 대파 있어" -> [{"name": "계란", "quantity": "3개"}, {"name": "대파", "quantity": None}]
    """
    # 쉼표, '그리고', '랑/이랑/하고' 뒤에서 나눔 ('과/와'는 '사과' 같은 이름이 잘려서 뺐음)
    parts = re.split(r"[,，]|\s그리고\s|(?:이랑|랑|하고)\s", message)
    results = []
    for part in parts:
        part = part.strip()
        if not part:
            continue

        quantity = None
        match = _FALLBACK_QTY.search(part)
        if match:
            quantity = match.group(0).replace(" ", "")
            part = (part[: match.start()] + part[match.end():]).strip()

        # 끝에 붙은 "있어", "있어요" 같은 말만 떼어냄 (글자 단위로 지우면 '연어'가 '연'이 됨)
        name = _FALLBACK_TAIL.sub("", part).strip()
        if name:
            results.append({"name": name, "quantity": quantity})
    return results


def _call_openai_with_tool(messages: list) -> list[dict]:
    """
    OpenAI 호출 공통 함수 (텍스트/사진 둘 다 여기를 거침).
    API 장애, 키 오류, 응답 형식 이상 등을 대비해 예외 처리를 해둠.
    실패 시 빈 리스트를 반환하고, 호출한 쪽에서 사용자에게 안내 메시지를 보여줌.
    """
    from openai import OpenAI, OpenAIError

    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        response = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=messages,
            tools=[EXTRACT_INGREDIENTS_TOOL],
            tool_choice={"type": "function", "function": {"name": "extract_ingredients"}},
        )
        tool_calls = response.choices[0].message.tool_calls
        if not tool_calls:
            return []
        arguments = json.loads(tool_calls[0].function.arguments)
        return arguments.get("ingredients", [])

    except OpenAIError as e:
        # 키 오류, 요청 한도 초과, 서버 장애 등 OpenAI 쪽 문제
        logger.error(f"OpenAI API 오류: {e}")
        raise HTTPException(
            status_code=502,
            detail="AI 서버 호출에 실패했어요. 잠시 후 다시 시도해주세요.",
        )
    except (json.JSONDecodeError, KeyError, IndexError) as e:
        # 응답 형식이 예상과 다를 때 (모델이 이상하게 응답한 경우 등)
        logger.error(f"OpenAI 응답 파싱 오류: {e}")
        return []


def _parse_with_openai(message: str) -> list[dict]:
    """텍스트 메시지를 OpenAI function calling으로 구조화해서 추출."""
    messages = [
        {
            "role": "system",
            "content": (
                "사용자가 보유한 식재료를 말하면 extract_ingredients 함수를 호출해서 구조화하라. "
                "수량을 말했으면 quantity에 숫자+단위로 넣어라."
            ),
        },
        {"role": "user", "content": message},
    ]
    return _call_openai_with_tool(messages)


# ---------------------------------------------------------------------------
# 사진(Vision) 파싱
# ---------------------------------------------------------------------------
def _parse_photo_with_openai(base64_image: str, mime_type: str) -> list[dict]:
    """사진 속 식재료를 OpenAI Vision + function calling으로 추출."""
    messages = [
        {
            "role": "system",
            "content": (
                "이미지에서 눈에 보이는 개별 식재료(채소, 고기, 계란, 유제품, 양념 등)만 "
                "최대한 정확히 찾아서 extract_ingredients 함수를 호출하라. "
                "개수를 셀 수 있으면 quantity에 넣고(예: 3개), 확실하지 않으면 빈 문자열로 둬라. "
                "이미 조리된 완성 요리는 재료로 넣지 말고, 확실하지 않은 것은 제외하라."
            ),
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "이 사진에 보이는 식재료를 알려줘."},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{base64_image}"},
                },
            ],
        },
    ]
    return _call_openai_with_tool(messages)


# ---------------------------------------------------------------------------
# 공통: 추출된 재료를 실제로 DB(Pantry)에 저장
# ---------------------------------------------------------------------------
def _save_ingredients_to_pantry(db: Session, parsed: list[dict], user_id: int) -> tuple[list[str], list[str]]:
    """
    추출된 재료를 user_id 사용자의 냉장고에 저장. 같은 재료가 있으면 새 줄 대신 수량을 더함.
    반환: (재료 이름 목록, 화면에 보여줄 글자 목록 예: ["계란 3개", "대파"])
    """
    added: list[str] = []
    labels: list[str] = []
    for item in parsed:
        name = (item.get("name") or "").strip()
        if not name:
            continue
        ingredient = get_or_create_ingredient(db, name)
        quantity, unit = parse_quantity(item.get("quantity"))
        add_to_pantry(db, ingredient.id, quantity, unit, user_id=user_id)  # 안에서 commit 함

        added.append(ingredient.name)
        if quantity is not None:
            labels.append(f"{ingredient.name} {quantity:g}{unit or '개'}")
        else:
            labels.append(ingredient.name)
    return added, labels


# ---------------------------------------------------------------------------
# 엔드포인트
# ---------------------------------------------------------------------------
@router.post("", response_model=schemas.ChatResponse)
def chat_add_ingredients(payload: schemas.ChatRequest, user: models.User = Depends(require_user),
                         db: Session = Depends(get_db)):
    """채팅 메시지 -> 재료 추출 -> 내 냉장고(Pantry)에 자동 저장까지 한 번에 처리."""

    if OPENAI_API_KEY:
        parsed = _parse_with_openai(payload.message)
    else:
        parsed = _fallback_parse(payload.message)

    added, labels = _save_ingredients_to_pantry(db, parsed, user.id)

    reply = (
        f"냉장고에 추가했어요: {', '.join(labels)}"
        if added
        else "재료를 인식하지 못했어요. 다시 한 번 말씀해주세요."
    )
    return schemas.ChatResponse(reply=reply, added_ingredients=added)


# ---------------------------------------------------------------------------
# 사진: 1) 미리보기(저장 안 함) -> 2) 사용자가 확인/수정 -> 3) 저장
# ---------------------------------------------------------------------------
class PhotoItem(BaseModel):
    """사진에서 찾은 재료 1개 (확인 화면에서 사용자가 고칠 수 있음)"""
    name: str
    quantity: str | None = None  # "3개", "200g" 같은 글자. 모르면 빈 값


class PhotoPreviewResponse(BaseModel):
    items: list[PhotoItem] = []


class ConfirmRequest(BaseModel):
    items: list[PhotoItem] = []


async def _recognize_photo(file: UploadFile) -> list[dict]:
    """사진 검사 + AI 인식까지 (저장은 안 함)"""
    if not OPENAI_API_KEY:
        raise HTTPException(
            status_code=400,
            detail="사진 인식을 쓰려면 .env 에 OPENAI_API_KEY를 설정해야 합니다.",
        )

    if file.content_type not in ("image/jpeg", "image/png", "image/webp"):
        raise HTTPException(status_code=400, detail="jpg, png, webp 이미지만 지원합니다.")

    image_bytes = await file.read()
    if len(image_bytes) > MAX_PHOTO_SIZE_BYTES:
        raise HTTPException(status_code=400, detail="이미지 용량이 너무 큽니다 (5MB 이하로 올려주세요).")

    base64_image = base64.b64encode(image_bytes).decode("utf-8")
    return _parse_photo_with_openai(base64_image, file.content_type)


@router.post("/photo/preview", response_model=PhotoPreviewResponse)
async def preview_photo_ingredients(file: UploadFile = File(...), user: models.User = Depends(require_user)):
    """
    사진 속 재료를 인식만 하고 저장하지 않음.
    화면에서 "이 재료들이 맞나요?"로 보여주고, 사용자가 고친 뒤 /chat/confirm 으로 저장.
    """
    parsed = await _recognize_photo(file)

    items: list[PhotoItem] = []
    seen: set[str] = set()
    for row in parsed:
        name = canonicalize((row.get("name") or "").strip())  # 달걀 -> 계란처럼 미리 통일해서 보여줌
        if not name or name in seen:
            continue
        seen.add(name)
        items.append(PhotoItem(name=name, quantity=(row.get("quantity") or "").strip() or None))
    return PhotoPreviewResponse(items=items)


@router.post("/confirm", response_model=schemas.ChatResponse)
def confirm_ingredients(payload: ConfirmRequest, user: models.User = Depends(require_user),
                        db: Session = Depends(get_db)):
    """확인 화면에서 사용자가 고르고 고친 재료만 냉장고에 저장"""
    parsed = [
        {"name": i.name.strip(), "quantity": (i.quantity or "").strip() or None}
        for i in payload.items
        if i.name and i.name.strip()
    ]
    if not parsed:
        raise HTTPException(status_code=400, detail="저장할 재료를 하나 이상 골라 주세요.")

    added, labels = _save_ingredients_to_pantry(db, parsed, user.id)
    return schemas.ChatResponse(
        reply=f"냉장고에 추가했어요: {', '.join(labels)}",
        added_ingredients=added,
    )


@router.post("/photo", response_model=schemas.ChatResponse)
async def chat_add_ingredients_from_photo(
    file: UploadFile = File(...), user: models.User = Depends(require_user), db: Session = Depends(get_db)
):
    """
    (예전 방식) 사진 업로드 -> 인식 -> 확인 없이 바로 저장.
    지금 화면은 /photo/preview + /confirm 을 쓰고, 이건 호환용으로 남겨둠.
    """
    parsed = await _recognize_photo(file)
    added, labels = _save_ingredients_to_pantry(db, parsed, user.id)

    reply = (
        f"사진에서 인식해서 추가했어요: {', '.join(labels)}"
        if added
        else "사진에서 식재료를 인식하지 못했어요. 더 선명한 사진으로 다시 시도해주세요."
    )
    return schemas.ChatResponse(reply=reply, added_ingredients=added)
