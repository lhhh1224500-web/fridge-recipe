"""
재료 동의어 기본 사전 (AI 판단 전에 먼저 확인하는 최소한의 목록).
여기에 없는 이름은 ingredient_resolver.py 에서 AI가 판단해서 DB에 저장한다.
"""

SYNONYMS: dict[str, list[str]] = {
    "계란": ["달걀"],
    "대파": ["파"],
    "소고기": ["쇠고기"],
    "고춧가루": ["고추가루"],
}


def _normalize(name: str) -> str:
    """비교용 정규화: 앞뒤 공백 제거, 소문자, 내부 공백 제거."""
    return "".join(name.strip().lower().split())


_LOOKUP: dict[str, str] = {}
for _canonical, _aliases in SYNONYMS.items():
    _LOOKUP[_normalize(_canonical)] = _canonical
    for _alias in _aliases:
        _LOOKUP[_normalize(_alias)] = _canonical


def canonicalize(name: str) -> str:
    """재료 이름을 대표 이름으로 변환. 사전에 없으면 공백만 정리해서 그대로 반환."""
    cleaned = name.strip()
    return _LOOKUP.get(_normalize(cleaned), cleaned)