"""규칙의 기본값·파라미터 계약. HTTP와 저장소에 의존하지 않는다."""
from copy import deepcopy
from dataclasses import dataclass, field


@dataclass(frozen=True)
class RuleDef:
    name: str
    severity: str
    locked: bool = False
    params: dict = field(default_factory=dict)
    enabled: bool = True  # 새 병동의 기본 켜짐


CATALOG = {
    "COVERAGE": RuleDef("듀티별 정원 미달", "HARD", params={"D": 0, "E": 0, "N": 0}),
    "COVERAGE_EXCESS": RuleDef("듀티별 정원 초과 금지", "HARD", locked=True),
    "MAX_CONSECUTIVE_NIGHTS": RuleDef("연속 야간 최대 일수", "HARD", params={"max": 3}),
    "MAX_CONSECUTIVE_DAYS": RuleDef("연속 데이 최대 일수", "SOFT", params={"max": 4}),
    "MAX_CONSECUTIVE_EVENINGS": RuleDef("연속 이브닝 최대 일수", "SOFT", params={"max": 4}),
    "MAX_CONSECUTIVE_WORK": RuleDef("연속 근무 최대 일수", "HARD", params={"max": 5}),
    "NIGHT_TO_DAY": RuleDef("역순환 금지 (E→D, N→D, N→E)", "HARD"),
    # 나이트를 이어서 3번 하면 다음 날은 반드시 OFF (11/30: "나이트 3번당 오프 +1" 대신). 끄거나 완화할 수 없다
    "NIGHT_REST": RuleDef("야간 연속 후 다음 날 OFF", "HARD", params={"nights": 3}, locked=True),
    "NIGHT_RECOVERY": RuleDef("연속 야간 후 이틀 회복", "SOFT"),
    # 나이트 사이 휴무가 하루뿐인 N·휴무·N (12/1 시연: N N N O N N N). 자동 생성은 이 패턴을 만들지 않고(큰 감점),
    # 손으로 짜거나 엑셀로 가져온 근무표는 경고만 한다. HARD면 예전 근무표·실제 병원 근무표의 확정이 막히기 때문이다
    "NIGHT_GAP": RuleDef("나이트 사이 휴무 이틀 이상", "SOFT"),
    "PING_PONG": RuleDef("퐁당퐁당 금지 (근무·휴무 교대, 매일 다른 근무, 연속 근무 안에 D·N 섞임)", "HARD"),
    # 10/26: 차지는 평일 D, 주말·공휴일 O. 근무마다 차지 배치는 기본 해제.
    "WEEKDAY_DAY_ONLY": RuleDef("수간호사·차지 평일 D, 주말·공휴일 O", "HARD", locked=True),
    "CHARGE_DAY_ONLY": RuleDef("차지 허용 근무", "HARD", params={"allowedDuties": ["D"]}),
    "CHARGE_EVERY_SHIFT": RuleDef("근무마다 차지 1명 이상 (이전 기준)", "HARD", enabled=False),
    "SENIOR_EVERY_SHIFT": RuleDef("근무마다 차지 1명 이상 (이전 고연차 기준)", "HARD", enabled=False),
    "PREGNANT_NIGHT": RuleDef("임신 중 N 금지", "HARD", locked=True),
    "NEW_NIGHT_ALONE": RuleDef("신입 N 지원 인원", "HARD", params={"minExperienced": 1}),
    "OUT_OF_AFFILIATION": RuleDef("소속 기간 밖 배정 금지", "HARD", locked=True),
    "OFF_TARGET": RuleDef("월 OFF 목표", "HARD", locked=True, params={"maxDeviation": 0}),
    "WISH_OFF_IGNORED": RuleDef("희망 오프 반영", "SOFT"),
    "WISH_DUTY_IGNORED": RuleDef("희망 근무 반영", "SOFT"),
    "PRECEPTOR_MISMATCH": RuleDef("프리셉터·신입 듀티 일치", "SOFT"),
    # 근거: docs/superpowers/specs/2026-10-26-cp-sat-generator-design.md (복지부 야간근무 가이드라인, 병원 단협)
    "MAX_MONTHLY_NIGHTS": RuleDef("월 야간 최대 횟수", "SOFT", params={"max": 6}),
    "NIGHT_OFF_DAY": RuleDef("나이트-오프-데이 피하기", "SOFT"),
    "ISOLATED_SHIFT": RuleDef("고립된 근무·휴무 피하기", "SOFT"),
    "WEEKLY_REST": RuleDef("주마다 연속 휴무 2일", "SOFT"),
    "SHIFT_BLOCK": RuleDef("같은 근무 2일 이상 이어서", "SOFT"),
    "SKILL_MIX": RuleDef("근무별 평균 숙련도", "SOFT", params={"target": 3}),
}
MINIMAL_OFF = {"MAX_CONSECUTIVE_NIGHTS", "MAX_CONSECUTIVE_WORK", "NIGHT_TO_DAY"}


def parameters(code: str, supplied: dict) -> dict:
    """구형 빈 파라미터는 기본값으로 읽되, 알 수 없는 키와 잘못된 타입은 거절한다."""
    definition = CATALOG[code]
    if not isinstance(supplied, dict) or set(supplied) - set(definition.params):
        raise ValueError(f"parameters 허용 키: {sorted(definition.params)}")
    values = {**deepcopy(definition.params), **deepcopy(supplied)}
    if code == "COVERAGE":
        if set(supplied) != {"D", "E", "N"} or any(type(v) is not int or v < 0 for v in values.values()) or not sum(values.values()):
            raise ValueError("D/E/N은 각각 0 이상 정수, 합계 1 이상이어야 합니다")
    for key in ("max", "minExperienced", "nights"):
        if key in values and (type(values[key]) is not int or not 1 <= values[key] <= 31):
            raise ValueError(f"{key}는 1~31 정수여야 합니다")
    if "target" in values and (type(values["target"]) is not int or not 1 <= values["target"] <= 5):
        raise ValueError("target은 1~5 정수여야 합니다")
    if "maxDeviation" in values and (type(values["maxDeviation"]) is not int or not 0 <= values["maxDeviation"] <= 31):
        raise ValueError("maxDeviation은 0~31 정수여야 합니다")
    if "allowedDuties" in values:
        duties = values["allowedDuties"]
        if (not isinstance(duties, list) or not duties or any(x not in ("D", "E", "N") for x in duties)
                or len(duties) != len(set(duties))):
            raise ValueError("allowedDuties는 중복 없는 D/E/N 목록이어야 합니다")
    return values
