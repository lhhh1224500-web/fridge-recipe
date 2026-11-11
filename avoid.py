"""
못 먹는 재료 (알레르기 / 안 좋아함) 확인.

AI 없이 '레시피 재료 이름'과 비교해서 판단함 -> 돈이 안 들고, 같은 레시피는 항상 같은 결과.
(AI 채팅에도 목록을 알려 주지만, 마지막 확인은 항상 이 코드가 함)

판단 방법
- 묶음 이름: '갑각류' -> 새우, 게, 랍스터 ... / '유제품' -> 우유, 치즈, 버터 ... 처럼 펼쳐서 봄
- 같은 재료의 다른 이름: '새우'를 등록하면 칵테일새우, 새우젓, 건새우도 잡음 (이름에 들어 있으면)
  · 한 글자 이름(게, 굴, 밀, 콩 ...)은 '굴비', '밀크', '배추'처럼 엉뚱한 재료에 걸리지 않게 목록에 적힌 이름만 봄
  · '땅콩버터'의 '버터'처럼 이름만 비슷한 것은 예외 목록으로 뺌
- 숨은 재료: 간장의 밀/대두, 어묵의 생선처럼 '들어 있을 수 있는' 것은 '확인 필요'로 따로 알려줌
- 재료 목록에 안 적힌 성분(시판 소스 안의 성분 등)은 알 수 없음 -> 화면에 항상 '참고용' 안내를 붙임
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

import models
from synonyms import canonicalize

LEVELS = ("allergy", "dislike")  # 알레르기(절대 안 됨) / 안 좋아함(뒤로 미룸)
LEVEL_LABELS = {"allergy": "알레르기", "dislike": "안 좋아함"}
MAX_TERM_LEN = 20
MAX_TERMS = 30

DISCLAIMER = "재료 목록을 기준으로 확인한 참고용이에요. 시판 소스·가공식품은 포장의 알레르기 표시를 꼭 확인해 주세요."


def norm(text: str) -> str:
    """비교용: 띄어쓰기 없애고 소문자"""
    return "".join((text or "").split()).lower()


# ---------------------------------------------------------------------------
# 묶음 (이 이름으로 등록하면 아래 재료들을 모두 확인)
# ---------------------------------------------------------------------------
_SHRIMP = ["새우", "대하", "중하", "보리새우", "꽃새우", "홍새우", "크릴"]
_CRAB = ["게", "꽃게", "대게", "홍게", "털게", "킹크랩", "크랩", "게살", "게장", "게딱지"]
_OYSTER = ["굴", "생굴", "석굴", "굴소스", "굴젓", "어리굴젓"]
_SHELLFISH = ["조개", "바지락", "홍합", "전복", "가리비", "꼬막", "관자", "재첩", "백합", "키조개",
              "소라", "골뱅이", "대합", "동죽", "맛조개", "피조개", "개조개"] + _OYSTER
_SQUID = ["오징어", "한치", "갑오징어", "꼴뚜기"]
_FISH = ["생선", "고등어", "연어", "참치", "명태", "동태", "대구", "갈치", "꽁치", "삼치", "멸치", "가자미",
         "광어", "우럭", "도미", "황태", "북어", "코다리", "노가리", "굴비", "조기", "장어", "아귀", "임연수",
         "까나리", "액젓", "피시소스", "어묵", "오뎅", "가쓰오부시", "가다랑어", "쥐포", "황석어", "청어",
         "정어리", "방어", "농어", "숭어", "메로", "열빙어", "날치알", "명란", "창란", "알탕"]
_SEAFOOD_ETC = ["문어", "낙지", "주꾸미", "쭈꾸미", "해삼", "멍게", "성게", "미더덕", "해물", "해산물"]

_EGG = ["계란", "달걀", "메추리알", "노른자", "흰자", "마요네즈", "에그", "지단"]
_MILK = ["우유", "치즈", "버터", "생크림", "휘핑크림", "크림", "요거트", "요구르트", "연유", "분유",
         "모짜렐라", "모차렐라", "파마산", "체다", "리코타", "마스카포네", "사워크림", "버터밀크", "유청"]
_WHEAT = ["밀", "밀가루", "통밀", "중력분", "강력분", "박력분", "부침가루", "튀김가루", "빵가루", "국수",
          "소면", "중면", "칼국수", "우동", "파스타", "스파게티", "마카로니", "펜네", "라면", "쫄면",
          "짜장면", "짬뽕면", "수제비", "만두피", "또띠아", "토르티야", "빵", "식빵", "바게트", "모닝빵",
          "핫케이크가루", "팬케이크가루", "쿠키", "비스킷", "크래커", "밀떡", "에그누들", "부침개가루"]
_BUCKWHEAT = ["메밀", "메밀면", "메밀국수", "메밀가루", "소바"]
_SOY = ["대두", "콩", "두부", "순두부", "연두부", "유부", "두유", "콩나물", "된장", "청국장", "낫토",
        "간장", "콩가루", "에다마메", "검은콩", "서리태", "메주", "춘장", "쌈장"]
_BEANS = _SOY + ["강낭콩", "완두콩", "병아리콩", "렌틸콩", "렌즈콩", "팥", "녹두", "땅콩"]
_PEANUT = ["땅콩", "피넛", "땅콩버터", "땅콩가루"]
_NUTS = ["견과", "견과류", "호두", "잣", "아몬드", "캐슈넛", "피스타치오", "헤이즐넛", "마카다미아",
         "피칸", "브라질너트"] + _PEANUT
_PORK = ["돼지", "돼지고기", "삼겹살", "오겹살", "목살", "항정살", "가브리살", "앞다리살", "뒷다리살",
         "갈매기살", "족발", "베이컨", "햄", "스팸", "소시지", "소세지", "비엔나", "돈가스", "돈까스", "제육", "돈육"]
_BEEF = ["소고기", "쇠고기", "한우", "차돌박이", "차돌", "우삼겹", "양지", "사태", "채끝", "부채살",
         "홍두깨", "우둔", "소불고기", "사골", "우족", "꼬리곰탕", "육우", "우육"]
_CHICKEN = ["닭", "닭고기", "닭가슴살", "닭다리", "닭봉", "닭날개", "닭안심", "통닭", "치킨", "닭발",
            "닭껍질", "닭육수", "삼계"]
_MEAT_ETC = ["고기", "육류", "오리", "오리고기", "양고기", "염소", "다짐육", "간고기", "육포"]

GROUPS: dict[str, dict] = {
    # key: 대표 이름 / label: 화면 표시 / words: 확실히 들어 있는 것
    "계란": {"label": "계란(달걀)", "words": _EGG},
    "우유": {"label": "우유·유제품", "words": _MILK},
    "밀": {"label": "밀(밀가루)", "words": _WHEAT},
    "메밀": {"label": "메밀", "words": _BUCKWHEAT},
    "대두": {"label": "대두(콩)", "words": _SOY},
    "콩류": {"label": "콩류", "words": _BEANS},
    "땅콩": {"label": "땅콩", "words": _PEANUT},
    "견과류": {"label": "견과류", "words": _NUTS},
    "새우": {"label": "새우", "words": _SHRIMP},
    "게": {"label": "게", "words": _CRAB},
    "갑각류": {"label": "갑각류(새우·게)", "words": _SHRIMP + _CRAB + ["랍스터", "가재", "바닷가재"]},
    "굴": {"label": "굴", "words": _OYSTER},
    "조개류": {"label": "조개류(굴·홍합·전복 등)", "words": _SHELLFISH},
    "오징어": {"label": "오징어", "words": _SQUID},
    "생선": {"label": "생선", "words": _FISH},
    "해산물": {"label": "해산물 전체",
              "words": _SHRIMP + _CRAB + ["랍스터", "가재"] + _SHELLFISH + _SQUID + _FISH + _SEAFOOD_ETC},
    "돼지고기": {"label": "돼지고기", "words": _PORK},
    "소고기": {"label": "소고기", "words": _BEEF},
    "닭고기": {"label": "닭고기", "words": _CHICKEN},
    "고기": {"label": "고기 전체", "words": _PORK + _BEEF + _CHICKEN + _MEAT_ETC},
    "복숭아": {"label": "복숭아", "words": ["복숭아", "황도", "백도"]},
    "토마토": {"label": "토마토", "words": ["토마토", "방울토마토", "케첩", "케찹", "토마토페이스트", "토마토퓨레"]},
}

# 사람들이 다르게 부르는 이름 -> 묶음
GROUP_ALIASES: dict[str, str] = {
    "달걀": "계란", "알류": "계란", "난류": "계란", "계란류": "계란",
    "유제품": "우유", "유당": "우유", "락토스": "우유", "우유류": "우유",
    "밀가루": "밀", "글루텐": "밀", "소맥": "밀",
    "콩": "콩류", "두류": "콩류",
    "견과": "견과류", "너트": "견과류", "넛츠": "견과류",
    "새우류": "새우", "게류": "게", "꽃게": "게",
    "조개": "조개류", "패류": "조개류", "어패류": "해산물",
    "어류": "생선", "물고기": "생선", "생선류": "생선",
    "해물": "해산물", "수산물": "해산물",
    "돼지": "돼지고기", "돈육": "돼지고기",
    "쇠고기": "소고기", "우육": "소고기",
    "닭": "닭고기", "치킨": "닭고기", "계육": "닭고기",
    "육류": "고기", "고기류": "고기",
}

# 이름에 단어가 들어 있어도 그 재료가 아닌 것 (단어 -> 예외 이름들)
EXCEPTIONS: dict[str, list[str]] = {
    "버터": ["땅콩버터", "피넛버터", "카카오버터", "쉐어버터"],
    "크림": ["아이스크림"],  # 아이스크림은 우유가 들어 있지만 '확인 필요'로 따로 잡음
    "치킨": ["치킨무"],
    "고기": ["물고기"],
    "에그": ["에그플랜트"],
    "게살": ["게살맛"],  # 게맛살류는 '확인 필요'
    "국수": ["쌀국수"],
    "햄": ["햄버거"],
}

# 한 글자지만 다른 재료 이름에 잘 안 섞이는 것 -> 이름에 들어 있으면 인정 ('생닭', '토막닭', '슬라이스햄')
SAFE_SINGLE = {"닭", "잣", "햄"}

# 숨은 재료: 이 재료에는 묶음의 재료가 '들어 있을 수 있음' -> 확인 필요로 알려줌
HIDDEN: dict[str, list[str]] = {
    "간장": ["밀"], "고추장": ["밀", "대두"], "춘장": ["밀"], "쌈장": ["밀"],
    "된장": ["밀"], "데리야끼": ["밀", "대두"], "쯔유": ["밀", "대두", "생선"],
    "굴소스": ["대두", "밀"], "액젓": ["새우", "갑각류"], "까나리액젓": ["새우"],
    "어묵": ["밀", "계란"], "오뎅": ["밀", "계란"], "맛살": ["게", "갑각류", "생선", "밀", "계란"],
    "게맛살": ["게", "갑각류", "생선", "밀", "계란"],
    "만두": ["밀", "돼지고기", "소고기", "대두"], "만두피": ["대두"], "떡볶이떡": ["밀"], "떡국떡": ["밀"],
    "라면": ["대두", "소고기", "우유"], "카레": ["밀", "우유", "대두"], "카레가루": ["밀", "우유", "대두"],
    "짜장": ["밀", "대두"], "빵": ["계란", "우유"], "식빵": ["계란", "우유"], "빵가루": ["계란", "우유"],
    "부침가루": ["계란", "우유", "대두"], "튀김가루": ["계란", "우유", "대두"],
    "파스타": ["계란"], "생면": ["계란"], "에그누들": ["계란"], "냉면": ["메밀", "밀"],
    "햄": ["대두", "닭고기"], "소시지": ["대두", "닭고기", "소고기"], "소세지": ["대두", "닭고기", "소고기"],
    "비엔나": ["대두", "닭고기"], "스팸": ["대두"], "돈가스": ["밀", "계란", "우유"], "돈까스": ["밀", "계란", "우유"],
    "다짐육": ["돼지고기", "소고기"], "간고기": ["돼지고기", "소고기"], "갈비": ["돼지고기", "소고기"],
    "등심": ["돼지고기", "소고기"], "안심": ["돼지고기", "소고기"], "목살": ["소고기"], "불고기": ["돼지고기", "소고기"],
    "수육": ["돼지고기", "소고기"], "순대": ["돼지고기"], "육수": ["소고기", "닭고기", "생선", "조개류"],
    "다시다": ["소고기", "조개류", "밀", "대두"], "치킨스톡": ["닭고기"], "치킨파우더": ["닭고기"],
    "마요네즈": ["대두"], "아이스크림": ["우유", "계란"], "초콜릿": ["우유", "대두", "땅콩", "견과류"],
    "과자": ["밀", "우유", "계란"], "시리얼": ["밀", "우유"], "그래놀라": ["견과류", "땅콩"],
    "바베큐소스": ["토마토", "대두", "밀"], "칠리소스": ["토마토"], "파스타소스": ["토마토", "우유"],
    "스파게티소스": ["토마토", "우유"], "피자": ["밀", "우유", "토마토"], "해물믹스": ["새우", "오징어", "조개류", "갑각류"],
    "모둠해물": ["새우", "오징어", "조개류", "갑각류"], "해물모듬": ["새우", "오징어", "조개류", "갑각류"],
    "참치캔": ["대두"], "참치액": ["생선", "대두", "밀"], "멸치육수": ["생선"], "다시팩": ["생선", "새우"],
}

# 숨은 재료를 볼 때 '상위 묶음'도 같이 봄 (갑각류를 등록했으면 '새우가 있을 수 있음'도 잡음)
_PARENTS: dict[str, list[str]] = {
    "새우": ["갑각류", "해산물"], "게": ["갑각류", "해산물"], "갑각류": ["해산물"],
    "굴": ["조개류", "해산물"], "조개류": ["해산물"], "오징어": ["해산물"], "생선": ["해산물"],
    "돼지고기": ["고기"], "소고기": ["고기"], "닭고기": ["고기"],
    "대두": ["콩류"], "땅콩": ["견과류", "콩류"],
}


def group_key(term: str) -> str | None:
    """등록한 이름이 묶음이면 그 대표 이름"""
    key = norm(term)
    if key in GROUPS:
        return key
    if key in GROUP_ALIASES:
        return GROUP_ALIASES[key]
    canon = norm(canonicalize(term))
    if canon in GROUPS:
        return canon
    return None


def word_in_name(word: str, name: str) -> bool:
    """재료 이름(name)이 단어(word)에 해당하는지"""
    w, n = norm(word), norm(name)
    if not w or not n:
        return False
    if n == w:
        return True
    if len(w) < 2 and w not in SAFE_SINGLE:  # 한 글자 단어는 이름이 정확히 같을 때만 ('굴' -> '굴비' X)
        return False
    if w not in n:
        return False
    return not any(norm(ex) in n for ex in EXCEPTIONS.get(w, []))


class Matcher:
    """등록한 못 먹는 재료 하나 -> 레시피 재료와 비교"""

    def __init__(self, term: str, level: str, words: list[str], hidden: list[str], group: str | None):
        self.term = term
        self.level = level
        self.words = list(dict.fromkeys(words))
        self.hidden = [h for h in dict.fromkeys(hidden) if h not in self.words]
        self.group = group

    def check(self, ingredient_name: str) -> dict | None:
        """해당하면 {"certain": True/False, "word": 걸린 단어}"""
        for w in self.words:
            if word_in_name(w, ingredient_name):
                return {"certain": True, "word": w}
        if self.level == "allergy":  # 숨은 재료는 알레르기일 때만 알려줌 (싫은 재료까지 하면 너무 많아짐)
            for h in self.hidden:
                if word_in_name(h, ingredient_name):
                    return {"certain": False, "word": h}
        return None


def _alias_words(db: Session | None, term: str) -> list[str]:
    """DB 별칭 표에서 같은 재료의 다른 이름 ('달걀' <-> '계란' 같은 것)"""
    if db is None:
        return []
    words = []
    key = term.strip()
    canon = canonicalize(key)
    for name in {key, canon}:
        row = db.execute(select(models.IngredientAlias).where(models.IngredientAlias.alias == name)).scalars().first()
        if row and row.ingredient:
            words.append(row.ingredient.name)
    target = db.execute(select(models.Ingredient).where(models.Ingredient.name.in_({key, canon}))).scalars().first()
    if target:
        words += [a for (a,) in db.execute(
            select(models.IngredientAlias.alias).where(models.IngredientAlias.ingredient_id == target.id)
        ).all()]
    return words


def build_matcher(term: str, level: str, db: Session | None = None) -> Matcher:
    group = group_key(term)
    if group:
        words = [term] + GROUPS[group]["words"]
        related = {group, *_PARENTS.get(group, [])}
        # 하위 묶음도 포함 (해산물 -> 새우/게/굴... 의 숨은 재료도)
        related |= {child for child, parents in _PARENTS.items() if group in parents}
    else:
        words = [term, canonicalize(term)] + _alias_words(db, term)
        related = set()
    hidden = [product for product, groups in HIDDEN.items() if related & set(groups)]
    return Matcher(term, level, words, hidden, group)


def describe(term: str) -> dict:
    """화면 안내용: 이 이름으로 무엇을 확인하는지 ('갑각류' -> 새우, 게, 랍스터 ...)"""
    group = group_key(term)
    if not group:
        return {"group": None, "covers": [], "maybe": []}
    m = build_matcher(term, "allergy")
    covers = [w for w in m.words if norm(w) != norm(term)]
    return {"group": GROUPS[group]["label"], "covers": covers[:12], "maybe": m.hidden[:8]}


# ---------------------------------------------------------------------------
# 사용자별
# ---------------------------------------------------------------------------
def user_avoids(db: Session, user_id: int | None) -> list[models.UserAvoid]:
    if not user_id:
        return []
    return db.execute(
        select(models.UserAvoid).where(models.UserAvoid.user_id == user_id).order_by(models.UserAvoid.id)
    ).scalars().all()


def load_matchers(db: Session, user_id: int | None) -> list[Matcher]:
    return [build_matcher(a.term, a.level, db) for a in user_avoids(db, user_id)]


def recipe_hits(matchers: list[Matcher], recipe: models.Recipe) -> list[dict]:
    """
    레시피에 들어 있는 못 먹는 재료 목록
    [{"term": 등록한 이름, "level": "allergy"|"dislike", "ingredient": 레시피 재료 이름, "certain": bool}]
    같은 등록 이름이 여러 재료에 걸리면 재료마다 하나씩 (확실한 것이 앞)
    """
    if not matchers:
        return []
    names = list(dict.fromkeys(link.ingredient.name for link in recipe.ingredient_links if link.ingredient))
    hits, seen = [], set()
    for m in matchers:
        for name in names:
            found = m.check(name)
            if found and (m.term, name) not in seen:
                seen.add((m.term, name))
                hits.append({"term": m.term, "level": m.level, "ingredient": name, "certain": found["certain"]})
    hits.sort(key=lambda h: (h["level"] != "allergy", not h["certain"]))
    return hits


def is_blocked(hits: list[dict]) -> bool:
    """알레르기 재료가 확실히 들어 있음"""
    return any(h["level"] == "allergy" and h["certain"] for h in hits)


def warning_text(hits: list[dict]) -> str:
    """채팅/알림에 붙일 한 줄 (해당 없으면 빈 문자열)"""
    sure = list(dict.fromkeys(h["ingredient"] for h in hits if h["level"] == "allergy" and h["certain"]))
    maybe = list(dict.fromkeys(f"{h['ingredient']}({h['term']})" for h in hits
                               if h["level"] == "allergy" and not h["certain"]))
    dislike = list(dict.fromkeys(h["ingredient"] for h in hits if h["level"] == "dislike"))
    parts = []
    if sure:
        parts.append(f"🚫 알레르기 재료({', '.join(sure)})가 들어 있어요.")
    if maybe:
        parts.append(f"⚠️ 알레르기 성분이 들어 있을 수 있어요: {', '.join(maybe)}.")
    if dislike:
        parts.append(f"🙅 안 좋아하는 재료({', '.join(dislike)})가 있어요.")
    return " ".join(parts)


def prompt_text(matchers: list[Matcher]) -> str:
    """AI 채팅에 알려줄 목록 (묶음이면 포함 재료 몇 개도 같이)"""
    if not matchers:
        return "없음"
    lines = []
    for m in matchers:
        extra = ""
        if m.group:
            covers = [w for w in m.words if norm(w) != norm(m.term)][:15]
            extra = f" (예: {', '.join(covers)} 등)"
        lines.append(f"- {LEVEL_LABELS[m.level]}: {m.term}{extra}")
    return "\n".join(lines)
