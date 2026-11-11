import os
import re
import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload
from dotenv import load_dotenv

from database import get_db, SessionLocal
import models
import schemas
import jobs
import avoid
from recipe_fetcher import clean_dish_query
from routers.recipes import split_by_name, search_and_save, job_out, avoid_warning
from routers.ingredients import user_pantry
from auth import require_user

load_dotenv()
logger = logging.getLogger(__name__)

router = APIRouter(prefix="/recipe-chat", tags=["recipe-chat"])

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

MAX_RESULTS = 5   # 한 번에 보여줄 최대 레시피 수
MAX_HISTORY = 6   # AI에게 같이 보낼 이전 대화 개수

# AI가 반드시 이 형식으로만 답하게 강제하는 tool 정의
SELECT_RECIPES_TOOL = {
    "type": "function",
    "function": {
        "name": "select_recipes",
        "description": "사용자의 요청에 맞는 레시피를 목록에서 골라 답변한다.",
        "parameters": {
            "type": "object",
            "properties": {
                "reply": {
                    "type": "string",
                    "description": "사용자에게 보여줄 한국어 답변. 왜 이 레시피들을 골랐는지 1~3문장으로 설명.",
                },
                "recipe_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "목록에 있는 레시피 id 중 조건에 맞는 것. 없으면 빈 배열.",
                },
                "requested_dish": {
                    "type": "string",
                    "description": (
                        "사용자가 특정 요리 하나의 레시피를 물었으면 그 요리 이름만 (예: '부대찌개 레시피 알려줘' -> '부대찌개', "
                        "'완자김치찌개 말고 기본 김치찌개' -> '김치찌개'). "
                        "'채소 안 들어간 요리'처럼 조건으로 찾는 질문이면 빈 문자열. "
                        "'다른 레시피 찾아줘'처럼 요리 이름을 생략했으면 앞 대화에서 이야기하던 요리 이름을 넣어라."
                    ),
                },
                "avoid_tip": {
                    "type": "string",
                    "description": (
                        "사용자의 [못 먹는 재료]가 요청한 요리에 흔히 들어가면, 그 재료를 빼거나 다른 재료로 바꿔 만드는 방법을 "
                        "한국어 한 문장으로 (예: '새우 대신 오징어나 버섯을 넣어도 맛있어요.'). 해당 없으면 빈 문자열."
                    ),
                },
                "want_another": {
                    "type": "boolean",
                    "description": (
                        "사용자가 같은 요리의 '다른 레시피'를 원하면 true. "
                        "(예: '다른 김치찌개 레시피 찾아줘', '이 레시피 말고 다른 방법', '마음에 안 들어 다른 거') "
                        "다른 '요리'를 추천해 달라는 뜻이면 false."
                    ),
                },
            },
            "required": ["reply", "recipe_ids"],
        },
    },
}


def _build_catalog(recipes: list[models.Recipe]) -> str:
    """레시피를 한 줄씩 요약한 목록 (AI가 재료를 보고 판단할 수 있게)"""
    lines = []
    for r in recipes:
        names = ", ".join(link.ingredient.name for link in r.ingredient_links)
        lines.append(f"[{r.id}] {r.name} | {r.cuisine or '분류없음'} | 재료: {names or '정보없음'}")
    return "\n".join(lines)


# "○○ 레시피 알려줘", "○○ 만드는 법" 처럼 특정 요리 하나를 묻는 문장인지
_DISH_REQUEST = re.compile(r"레시피|만드는\s*(법|방법)|만들어|조리\s*법|요리\s*법")

# 같은 요리의 '다른 레시피'를 원하는 문장인지 ("다른 레시피", "다른 방법", "맘에 안 들어")
_ANOTHER_REQUEST = re.compile(
    r"다른\s*(레시피|방법|버전|스타일|방식|걸로|거)|새로운\s*레시피|말고\s*다른|(마음|맘)에\s*안\s*들"
)

# 앞 대화의 답에서 요리 이름 찾기 ("'김치찌개' 레시피를 찾았어요!")
_DISH_IN_REPLY = re.compile(r"'([^']{1,30})'\s*(?:레시피|의 다른|가 없어요)")


def _dish_from_history(history: list) -> str:
    """'다른 레시피 찾아줘'처럼 요리 이름이 없을 때, 바로 앞 대화에서 이야기하던 요리 이름"""
    for h in reversed(history):
        if h.role != "assistant":
            continue
        match = _DISH_IN_REPLY.search(h.content or "")
        if match:
            return clean_dish_query(match.group(1))
    return ""


def _guess_requested_dish(message: str) -> str:
    """AI가 requested_dish를 빠뜨렸을 때 대신 문장에서 요리 이름을 뽑음. 못 뽑으면 빈 문자열."""
    if not _DISH_REQUEST.search(message):
        return ""
    dish = clean_dish_query(message)
    # 뽑은 게 원래 문장 그대로거나, 너무 길면(조건 문장일 가능성) 포기
    if dish == message.strip() or len(dish) > 15 or len(dish.split()) > 2:
        return ""
    return dish


@router.post("", response_model=schemas.RecipeChatResponse)
def recipe_chat(payload: schemas.RecipeChatRequest, user: models.User = Depends(require_user),
                db: Session = Depends(get_db)):
    """자연어 질문 -> 조건에 맞는 레시피 추천 (기다렸다가 결과를 바로 받는 방식)"""
    return answer_chat(db, payload.message, payload.history, user.id)


@router.post("/jobs", response_model=schemas.FetchJobOut)
def start_chat_job(payload: schemas.RecipeChatRequest, user: models.User = Depends(require_user),
                   db: Session = Depends(get_db)):
    """
    AI 채팅을 서버가 뒤에서 처리. 바로 작업 번호를 돌려줌 -> 다른 화면으로 가도 끝까지 진행.
    DB에 없는 요리를 물었으면 외부(식약처 -> TheMealDB) 찾기까지 이어서 함.
    진행 상황은 GET /recipes/fetch-jobs/{job_id} 로 확인.
    """
    if not OPENAI_API_KEY:
        raise HTTPException(status_code=400, detail=".env 에 OPENAI_API_KEY를 설정해야 해요.")

    message = payload.message.strip()
    history = list(payload.history)
    user_id = user.id
    job, _ = jobs.create("chat", message[:30], stage="thinking", user_id=user_id)
    stop_check = lambda: jobs.is_cancelled(job["id"])  # noqa: E731  ('그만 찾기'를 눌렀는지)

    def work():
        db2 = SessionLocal()
        try:
            resp = answer_chat(db2, message, history, user_id)
            if stop_check():  # AI 답을 기다리는 동안 멈췄으면 더 진행하지 않음
                return {}
            result = {
                "reply": resp.reply,
                "found": bool(resp.recipes),
                "recipe_ids": [r.id for r in resp.recipes],
            }
            if resp.missing_dish:
                # 화면에 "없어요 -> 다른 곳에서 찾는 중" 단계를 보여줄 수 있게 먼저 적어 둠
                jobs.update(job["id"], stage="searching", query=resp.missing_dish,
                            reply=resp.reply, missing_dish=resp.missing_dish)
                ext = search_and_save(db2, resp.missing_dish, another=resp.find_another, user_id=user_id,
                                      should_stop=stop_check)
                ext_message = ext.message
                if ext.found:  # 찾아온 레시피에 내 못 먹는 재료가 있으면 경고 + 바꿔 만드는 팁
                    warning = avoid_warning(db2, user_id, ext.recipes)
                    if warning:
                        ext_message += " " + warning + (f" {resp.avoid_tip}" if resp.avoid_tip else "")
                result.update(
                    missing_dish=resp.missing_dish, query=resp.missing_dish,
                    found=ext.found, source=ext.source, message=ext_message,
                    recipe_ids=[r.id for r in ext.recipes],
                )
            return result
        finally:
            db2.close()

    jobs.run_in_background(job["id"], work)
    return job_out(db, job)


def answer_chat(db: Session, message: str, history: list, user_id: int | None = None) -> schemas.RecipeChatResponse:
    """자연어 질문 -> 조건에 맞는 레시피 추천 (예: '채소 안 들어간 요리 찾아줘')"""

    if not OPENAI_API_KEY:
        raise HTTPException(status_code=400, detail=".env 에 OPENAI_API_KEY를 설정해야 해요.")

    stmt = select(models.Recipe).options(
        selectinload(models.Recipe.ingredient_links).selectinload(models.RecipeIngredient.ingredient)
    )
    recipes = db.execute(stmt).scalars().all()
    # 레시피가 하나도 없어도 AI에게 물어봄 -> 특정 요리를 물었으면 외부에서 찾아올 수 있게

    pantry_names = sorted({p.ingredient.name for p in user_pantry(db, user_id)}) if user_id else []
    matchers = avoid.load_matchers(db, user_id)  # 내 정보 탭의 못 먹는 재료

    system_prompt = (
        "너는 레시피 추천 도우미다. 아래 [레시피 목록]에서만 골라서 select_recipes 함수를 호출해 답하라.\n"
        "규칙:\n"
        "- 목록에 없는 레시피는 절대 만들어내지 마라. recipe_ids에는 목록에 있는 id만 넣어라.\n"
        "- '채소', '고기', '해산물', '유제품' 같은 범주 조건은 재료 이름을 보고 직접 판단하라. "
        "(예: 양파, 당근, 브로콜리, 파, 마늘, 버섯, 호박은 채소)\n"
        "- '~가 들어간/안 들어간', '~만 쓰는', '~는 빼고' 같은 재료 조건은 재료 목록을 꼼꼼히 확인하라. "
        "제외 조건이면 해당 재료가 하나라도 있는 레시피는 빼라.\n"
        "- 요리 종류(한식/중식/일식/양식) 조건도 반영하라.\n"
        f"- 결과는 최대 {MAX_RESULTS}개까지만 골라라. 조건에 맞는 게 없으면 빈 배열로 두고 솔직히 말하라.\n"
        "- 사용자가 냉장고/가진 재료를 언급할 때만 [내 냉장고 재료]를 참고하라.\n"
        "- 사용자가 특정 요리 하나의 레시피를 물었으면 requested_dish에 그 요리 이름을 넣어라. "
        "'그냥', '기본', '일반' 같은 꾸밈말은 빼고 요리 이름만 넣어라.\n"
        "- 요청한 요리와 이름이 정확히 같은 레시피만 그 요리다. 재료가 더해진 다른 요리"
        "(예: 김치찌개를 물었을 때 완자김치찌개, 참치김치찌개)로 대신하지 마라. 없으면 recipe_ids를 빈 배열로 둬라.\n"
        "- 사용자가 '~말고', '~빼고', '~아니고'라고 한 요리는 다시 고르지 마라.\n"
        "- 사용자가 같은 요리의 다른 레시피를 원하면 want_another를 true로 하고, "
        "requested_dish에 그 요리 이름을 넣어라 (생략했으면 앞 대화의 요리).\n"
        "- reply는 친근한 한국어로 짧게 써라.\n"
        "- [못 먹는 재료]의 '알레르기' 재료(묶음이면 예시 재료 포함)가 들어간 레시피는 고르지 마라. "
        "'안 좋아함' 재료가 들어간 레시피는 되도록 피하고, 골라야 하면 뒤쪽에 둬라.\n"
        "- 사용자가 못 먹는 재료가 흔히 들어가는 요리를 직접 물었으면, 그 요리는 그대로 찾되 avoid_tip에 "
        "빼거나 바꿔 만드는 방법을 적어라. 알레르기는 생명과 관련될 수 있으니 '괜찮다'고 단정하지 마라.\n\n"
        f"[내 냉장고 재료]\n{', '.join(pantry_names) if pantry_names else '없음'}\n\n"
        f"[못 먹는 재료]\n{avoid.prompt_text(matchers)}\n\n"
        f"[레시피 목록]\n{_build_catalog(recipes) or '(아직 없음)'}"
    )

    messages = [{"role": "system", "content": system_prompt}]
    for h in history[-MAX_HISTORY:]:
        if h.role in ("user", "assistant") and h.content.strip():
            messages.append({"role": h.role, "content": h.content})
    messages.append({"role": "user", "content": message})

    args = _ask_ai(messages)
    if args is None:
        return schemas.RecipeChatResponse(reply="죄송해요, 답변을 만들지 못했어요. 다시 말씀해주세요.", recipes=[])

    # AI가 목록에 없는 id를 지어내도 걸러냄 (존재하는 id만, 중복 제거, 최대 개수 제한)
    by_id = {r.id: r for r in recipes}
    selected, seen = [], set()
    for rid in args.get("recipe_ids", []):
        if rid in by_id and rid not in seen:
            seen.add(rid)
            selected.append(by_id[rid])

    # AI가 놓쳐도 코드가 한 번 더 확인: 알레르기 재료가 확실히 든 레시피는 빼고, 걸리는 게 있는 레시피는 뒤로
    removed = 0
    if matchers:
        checked = []
        for r in selected:
            hits = avoid.recipe_hits(matchers, r)
            if avoid.is_blocked(hits):
                removed += 1
            else:
                checked.append((bool(hits), r))
        selected = [r for _, r in sorted(checked, key=lambda x: x[0])]
    selected = selected[:MAX_RESULTS]
    avoid_tip = (args.get("avoid_tip") or "").strip()

    # 특정 요리를 물었으면: 이름이 '정확히 같은' 레시피만 인정 -> 없으면 외부 검색
    # (AI가 완자김치찌개를 골라 줬어도 '김치찌개'를 물었으면 기본 김치찌개를 찾으러 감)
    requested = clean_dish_query(args.get("requested_dish") or "")
    another = bool(args.get("want_another"))
    if not requested and another:
        requested = _dish_from_history(history)  # "다른 레시피 찾아줘" -> 앞 대화의 요리
    if requested and not another and _ANOTHER_REQUEST.search(message):
        another = True  # AI가 빠뜨려도 "다른 레시피", "맘에 안 들어"면 다른 레시피 찾기로
    if not requested and not selected:
        requested = _guess_requested_dish(message)  # AI가 빠뜨려도 "○○ 레시피 알려줘"면 직접 뽑음

    # 같은 요리의 다른 레시피: 저장된 것이 있으면 그 외의 레시피를 외부에서 새로 찾음
    if requested and another:
        exact, _ = split_by_name(db, requested)
        if exact:
            return schemas.RecipeChatResponse(
                reply=f"저장된 '{requested}' 레시피 말고 다른 레시피를 찾아볼게요.",
                recipes=[], missing_dish=requested, find_another=True,
            )

    if requested:
        exact, similar = split_by_name(db, requested)
        if exact:
            # 이름으로 직접 물은 요리는 알레르기 재료가 있어도 보여주고, 경고 + 바꿔 만드는 팁을 붙임
            exact = exact[:MAX_RESULTS]
            reply = f"'{requested}' 레시피를 찾았어요!"
            warning = avoid.warning_text([h for r in exact for h in avoid.recipe_hits(matchers, r)])
            if warning:
                reply += f" {warning}" + (f" {avoid_tip}" if avoid_tip else "")
            return schemas.RecipeChatResponse(reply=reply, recipes=exact)
        reply = f"저장된 레시피 중에 '{requested}'가 없어요."
        if similar:
            reply += f" (비슷한 레시피: {', '.join(r.name for r in similar[:3])})"
        return schemas.RecipeChatResponse(reply=reply, recipes=[], missing_dish=requested, avoid_tip=avoid_tip or None)

    reply = args.get("reply", "")
    if removed:
        reply += f" (알레르기 재료가 든 레시피 {removed}개는 뺐어요.)"
    return schemas.RecipeChatResponse(reply=reply, recipes=selected)


def _ask_ai(messages: list) -> dict | None:
    """select_recipes 함수 호출을 강제해서 답을 받음. 답이 없거나 형식이 이상하면 None."""
    from openai import OpenAI, OpenAIError

    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        response = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=messages,
            tools=[SELECT_RECIPES_TOOL],
            tool_choice={"type": "function", "function": {"name": "select_recipes"}},
        )
        tool_calls = response.choices[0].message.tool_calls
        if not tool_calls:
            return None
        return json.loads(tool_calls[0].function.arguments)
    except OpenAIError as e:
        logger.error(f"OpenAI API 오류: {e}")
        raise HTTPException(status_code=502, detail="AI 서버 호출에 실패했어요. 잠시 후 다시 시도해주세요.")
    except (json.JSONDecodeError, KeyError, IndexError) as e:
        logger.error(f"OpenAI 응답 파싱 오류: {e}")
        return None