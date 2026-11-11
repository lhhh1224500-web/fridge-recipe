"""
냉장고(Pantry) 수량 계산 도우미.

- parse_quantity      : "3개", "200g", "1.5kg", "1/2개" 같은 글자를 (숫자, 단위)로 분리
- add_to_pantry       : 같은 재료는 한 줄로 합치고 수량을 더함 (계란 1개 + 계란 2개 = 계란 3개)
- consume_from_pantry : 레시피가 쓴 만큼 수량을 줄임 (계란 3개 - 1개 = 2개)

단위 규칙
- g/kg, ml/l(리터)는 서로 환산해서 계산한다.
- 단위가 비어 있으면 '개'로 본다. (레시피 원본에 "계란 2"처럼 숫자만 있는 경우가 많아서)
- 그 외 단위(큰술, 컵, 단 ...)는 글자가 같을 때만 서로 계산한다.
- 단, PIECE_GRAMS 표에 있는 재료는 '개 <-> g'도 환산한다. (계란 1개 = 50g)
"""
import re
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

import models
from categories import ensure_category, default_expiry

_EPS = 1e-9

# 환산 가능한 단위: 단위 -> (기준 단위, 기준 단위 몇 개에 해당하는지)
_UNIT_CONVERSION = {
    "g": ("g", 1.0),
    "그램": ("g", 1.0),
    "kg": ("g", 1000.0),
    "ml": ("ml", 1.0),
    "l": ("ml", 1000.0),
    "리터": ("ml", 1000.0),
}

# 재료 1단위가 대략 몇 g인지 (손질 전 보통 크기 기준). 필요한 재료는 여기에 추가하면 됨.
# 재료 이름은 synonyms.py의 대표 이름으로 적기 (달걀 X -> 계란 O)
PIECE_GRAMS: dict[str, dict[str, float]] = {
    "계란": {"개": 50},
    "메추리알": {"개": 10},
    "감자": {"개": 150},
    "고구마": {"개": 200},
    "양파": {"개": 200},
    "당근": {"개": 150},
    "애호박": {"개": 300},
    "오이": {"개": 200},
    "가지": {"개": 150},
    "토마토": {"개": 150},
    "방울토마토": {"개": 15},
    "파프리카": {"개": 150},
    "피망": {"개": 100},
    "고추": {"개": 10},
    "청양고추": {"개": 10},
    "풋고추": {"개": 15},
    "마늘": {"개": 5, "쪽": 5, "톨": 5, "통": 50},
    "생강": {"개": 15, "톨": 15},
    "대파": {"개": 100, "대": 100, "뿌리": 100, "단": 800},
    "쪽파": {"단": 300},
    "무": {"개": 1000},
    "배추": {"개": 2000, "포기": 2000},
    "양배추": {"개": 1000, "통": 1000},
    "브로콜리": {"개": 300, "송이": 300},
    "표고버섯": {"개": 20},
    "새송이버섯": {"개": 80},
    "팽이버섯": {"개": 150, "봉지": 150},
    "두부": {"개": 300, "모": 300},
    "레몬": {"개": 100},
    "사과": {"개": 250},
    "배": {"개": 500},
    "바나나": {"개": 120},
    "깻잎": {"장": 2},
    "상추": {"장": 10},
    "식빵": {"개": 35, "장": 35},
}

# "1 1/2", "1/2", "1.5", "3" 모두 인식
_NUMBER = r"(\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)"


def unit_key(unit):
    """단위를 (기준단위, 배수)로 바꿈. 기준단위가 같은 것끼리만 더하고 뺄 수 있음."""
    u = (unit or "").strip().lower() or "개"
    return _UNIT_CONVERSION.get(u, (u, 1.0))


def grams_per_unit(name: str, unit) -> float | None:
    """
    이 재료 1단위가 몇 g인지. 모르면 None.
    예) ("계란", "개") -> 50,  ("돼지고기", "kg") -> 1000,  ("계란", "큰술") -> None
    """
    u = (unit or "").strip().lower() or "개"
    base, factor = unit_key(u)
    if base == "g":
        return factor
    weights = PIECE_GRAMS.get(name)
    if not weights:
        return None
    if u == "알":  # 계란 1알 = 계란 1개
        u = "개"
    return weights.get(u)


def parse_quantity(text):
    """
    "3개" -> (3.0, "개"),  "200g" -> (200.0, "g"),  "1/2개" -> (0.5, "개")
    숫자를 읽을 수 없으면 (None, None)
    """
    if text is None:
        return None, None
    if isinstance(text, (int, float)):
        return float(text), None

    match = re.match(rf"^{_NUMBER}\s*(.*)$", str(text).strip())
    if not match:
        return None, None

    amount_str, rest = match.group(1), match.group(2).strip()
    try:
        if " " in amount_str:  # 혼합 분수 (1 1/2)
            whole, frac = amount_str.split()
            n, d = frac.split("/")
            amount = float(whole) + float(n) / float(d)
        elif "/" in amount_str:
            n, d = amount_str.split("/")
            amount = float(n) / float(d)
        else:
            amount = float(amount_str)
    except (ValueError, ZeroDivisionError):
        return None, None

    return round(amount, 2), (rest or None)


def _rows_for(db: Session, ingredient_id: int, user_id: int | None):
    """이 사용자의 냉장고에서 이 재료로 등록된 줄들을 모두 가져옴"""
    stmt = select(models.PantryItem).where(
        models.PantryItem.ingredient_id == ingredient_id,
        models.PantryItem.user_id == user_id if user_id is not None else models.PantryItem.user_id.is_(None),
    )
    return db.execute(stmt).scalars().all()


def _earlier(a: date | None, b: date | None) -> date | None:
    """두 날짜 중 빠른 것 (한쪽이 없으면 있는 쪽)"""
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def _save(db: Session, row):
    db.commit()
    db.refresh(row)
    return row


def add_to_pantry(db: Session, ingredient_id: int, quantity=None, unit=None, expires_on: date | None = None,
                  user_id: int | None = None):
    """
    user_id 사용자의 냉장고에 재료를 넣음. 같은 재료가 이미 있으면 새 줄을 만들지 않고 수량을 더함.
    - 수량 없이 넣으면(예: "대파 있어"): 이미 있는 줄은 그대로 두고, 없을 때만 새로 만듦
    - 단위가 달라도 환산할 수 있으면 합침 (계란 3개 + 계란 100g -> 계란 5개)
    - 환산할 수 없으면(예: 대파 1단 + 대파 큰술): 별도 줄로 둠
    - 유통기한: 안 넣으면 카테고리 기본값. 이미 있는 줄에 더할 땐 더 빠른 날짜를 남김(안전하게)
    """
    ingredient = db.get(models.Ingredient, ingredient_id)
    # 아직 분류 안 된 재료면 사전으로 카테고리를 붙여 둠 (AI는 화면 열 때 한 번에)
    ensure_category(db, ingredient)

    today = date.today()
    new_expiry = expires_on or default_expiry(ingredient.category if ingredient else None, today)

    rows = _rows_for(db, ingredient_id, user_id)
    unit = (unit or "").strip() or None
    if quantity is not None and quantity <= 0:
        quantity = None

    if quantity is None:
        if rows:
            row = rows[0]
            if expires_on is not None:      # 날짜를 직접 넣었으면 그걸로
                row.expires_on = expires_on
            elif row.expires_on is None:    # 기한이 비어 있던 줄이면 기본값으로 채움
                row.expires_on = new_expiry
            return _save(db, row)
        item = models.PantryItem(
            user_id=user_id, ingredient_id=ingredient_id, quantity=None, unit=None,
            added_on=today, expires_on=new_expiry,
        )
        db.add(item)
        return _save(db, item)

    base, factor = unit_key(unit)

    # 1) 같은 단위(또는 g/kg처럼 바로 환산되는 단위)로 등록된 줄이 있으면 거기에 더함
    for row in rows:
        if row.quantity is None:
            continue
        row_base, row_factor = unit_key(row.unit)
        if row_base == base:
            row.quantity = round(row.quantity + quantity * factor / row_factor, 4)
            if row.unit is None and unit:
                row.unit = unit
            row.expires_on = _earlier(row.expires_on, new_expiry)
            return _save(db, row)

    # 2) 개 <-> g 환산이 되는 줄이 있으면 그 줄의 단위로 바꿔서 더함
    name = ingredient.name if ingredient else ""
    new_g = grams_per_unit(name, unit)
    if new_g:
        for row in rows:
            if row.quantity is None:
                continue
            row_g = grams_per_unit(name, row.unit)
            if row_g:
                row.quantity = round(row.quantity + quantity * new_g / row_g, 4)
                row.expires_on = _earlier(row.expires_on, new_expiry)
                return _save(db, row)

    # 3) 수량 모름으로 등록된 줄이 있으면 거기에 수량을 채워 넣음
    for row in rows:
        if row.quantity is None:
            row.quantity = quantity
            row.unit = unit
            row.expires_on = _earlier(row.expires_on, new_expiry)
            return _save(db, row)

    # 4) 없으면 새 줄
    item = models.PantryItem(
        user_id=user_id, ingredient_id=ingredient_id, quantity=quantity, unit=unit,
        added_on=today, expires_on=new_expiry,
    )
    db.add(item)
    return _save(db, item)


def consume_from_pantry(db: Session, ingredient_id: int, amount, unit, user_id: int | None = None):
    """
    레시피가 쓰는 양(amount, unit)만큼 user_id 사용자의 냉장고에서 줄임. (commit은 호출한 쪽에서)

    반환값의 status:
      "no_stock"      냉장고에 없는 재료
      "no_amount"     레시피에 분량이 없음("약간" 등) -> 손대지 않음
      "reduced"       수량을 줄임 (used: 쓴 양, remaining: 남은 양, unit: 단위)
      "removed"       다 써서 냉장고에서 뺌
      "unit_mismatch" 단위가 달라 계산할 수 없어서 손대지 않음
    """
    rows = _rows_for(db, ingredient_id, user_id)
    if not rows:
        return {"status": "no_stock"}
    if amount is None or amount <= 0:
        return {"status": "no_amount"}

    # (줄, 그 줄 단위 1개가 '기준 단위'로 얼마인지) 목록과 필요량
    base, factor = unit_key(unit)
    need = amount * factor
    usable = [
        (r, unit_key(r.unit)[1])
        for r in rows
        if r.quantity is not None and unit_key(r.unit)[0] == base
    ]

    # 같은 단위 줄이 없으면 g로 바꿔서 계산해 봄 (냉장고엔 계란 3개, 레시피엔 달걀 50g)
    if not usable:
        ingredient = db.get(models.Ingredient, ingredient_id)
        name = ingredient.name if ingredient else ""
        need_g_per_unit = grams_per_unit(name, unit)
        if need_g_per_unit:
            need = amount * need_g_per_unit
            usable = [
                (r, g)
                for r in rows
                if r.quantity is not None and (g := grams_per_unit(name, r.unit))
            ]

    if usable:
        first_unit = usable[0][0].unit
        first_factor = usable[0][1]
        used_base = 0.0
        remaining_base = 0.0

        # 같은 재료 줄이 여러 개여도 앞에서부터 차례로 차감
        for row, row_factor in usable:
            have = row.quantity * row_factor
            take = min(have, need)
            need -= take
            used_base += take
            left = have - take
            if left <= _EPS:
                db.delete(row)
            else:
                row.quantity = round(left / row_factor, 4)
                remaining_base += left

        db.flush()  # 같은 재료가 레시피에 두 번 나와도 이중 차감되지 않도록 바로 반영

        shown_unit = first_unit or "개"
        if remaining_base <= _EPS:
            return {"status": "removed", "used": round(used_base / first_factor, 2), "unit": shown_unit}
        return {
            "status": "reduced",
            "used": round(used_base / first_factor, 2),
            "remaining": round(remaining_base / first_factor, 2),
            "unit": shown_unit,
        }

    # 수량을 모르는 채로 등록된 재료: 얼마나 남았는지 알 수 없으니 다 쓴 것으로 보고 뺌
    unknown = [r for r in rows if r.quantity is None]
    if unknown:
        for row in unknown:
            db.delete(row)
        db.flush()
        return {"status": "removed"}

    return {"status": "unit_mismatch"}
