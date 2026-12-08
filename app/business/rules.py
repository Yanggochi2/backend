"""RULE-01·02·04. 규칙은 병동별 행(WardRule)으로 저장하고 검증·생성용 Rules로 변환한다"""
import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.business import audit, members, schedules
from app.business.common import ApiException, bad_request, conflict, month_end, not_found
from app.domain.model import Preset, Rules, RuleSetting, ScheduleStatus, Severity
from app.domain.rule_catalog import CATALOG, MINIMAL_OFF, parameters
from app.persistence.models import Holiday, Schedule, WardRule

HARD, SOFT = Severity.HARD, Severity.SOFT
_MINIMAL_OFF = MINIMAL_OFF
# 매년 같은 날짜인 공휴일. 설·추석·대체공휴일 등은 병동에서 보정(RULE-02)한다
# ponytail: 음력·대체공휴일 자동 계산 없음. 필요하면 공공데이터 특일 API 연동
DEFAULT_HOLIDAYS = {(1, 1): "신정", (3, 1): "삼일절", (5, 5): "어린이날", (6, 6): "현충일", (8, 15): "광복절",
                    (10, 3): "개천절", (10, 9): "한글날", (12, 25): "기독탄신일"}
# 2026년 공휴일법 개정으로 추가 (그 전 해에는 공휴일 아님)
HOLIDAYS_SINCE_2026 = {(5, 1): "노동절", (7, 17): "제헌절"}


def seed(db: Session, ward_id: uuid.UUID, preset: Preset, staff: dict) -> None:
    for code in CATALOG:
        db.add(WardRule(ward_id=ward_id, code=code, **_preset_values(preset, code, staff)))


def rows(db: Session, ward_id: uuid.UUID) -> dict[str, WardRule]:
    """규칙이 추가되기 전에 만든 병동에는 새 규칙 행이 없다. 읽을 때 기본값으로 채운다 (마이그레이션 불필요)"""
    rs = {r.code: r for r in db.scalars(select(WardRule).where(WardRule.ward_id == ward_id)) if r.code in CATALOG}
    missing = [code for code in CATALOG if code not in rs]
    if missing and "COVERAGE" in rs:
        for code in missing:
            rs[code] = WardRule(ward_id=ward_id, code=code,
                                **_preset_values(Preset.STANDARD, code, rs["COVERAGE"].parameters))
            db.add(rs[code])
        db.flush()
    return rs


def load(db: Session, ward_id: uuid.UUID) -> Rules:
    rs = rows(db, ward_id)
    # 잠긴 규칙은 예전에 꺼 두었거나 완화해 둔 병동에서도 항상 켜진 HARD로 적용한다
    return Rules({code: RuleSetting(r.enabled or CATALOG[code].locked, HARD if CATALOG[code].locked else r.severity,
                                    parameters(code, r.parameters))
                  for code, r in rs.items()})


def staffing(db: Session, ward_id: uuid.UUID) -> dict:
    return dict(rows(db, ward_id)["COVERAGE"].parameters)


def list_(db: Session, user_id: uuid.UUID) -> list[dict]:
    m = members.require_head(db, user_id)
    return [view(r) for r in sorted(rows(db, m.ward_id).values(), key=lambda r: list(CATALOG).index(r.code))]


def patch(db: Session, user_id: uuid.UUID, rule_id: uuid.UUID, changes: dict, reason: str | None,
          version: int | None) -> dict:
    m = members.require_head(db, user_id)
    r = db.get(WardRule, rule_id)
    if r is None or r.ward_id != m.ward_id or r.code not in CATALOG:
        raise not_found("RULE_NOT_FOUND")
    if version is not None and version != r.version:
        raise conflict("VERSION_CONFLICT", "다른 사용자가 먼저 수정했습니다")
    d = CATALOG[r.code]
    enabled = (r.enabled or d.locked) if changes.get("enabled") is None else changes["enabled"]
    severity = changes.get("severity") or (HARD if d.locked else r.severity)
    params = changes.get("parameters", r.parameters)
    if d.locked and (not enabled or severity != HARD):
        raise conflict("RULE_CONFLICT", f"'{d.name}' 규칙은 끄거나 완화할 수 없습니다")
    params = _check_params(r.code, params)
    before = view(r)
    r.enabled, r.severity, r.parameters = enabled, severity, dict(params)
    db.flush()
    audit.log(db, m.ward_id, user_id, "RULE_CHANGED", "RULE", r.code, before, {**view(r), "reason": reason})
    return {"rule": view(r), "violationSummary": schedules.violation_summary(db, m.ward_id)}


def soften(db: Session, m: members.Member, code: str, reason: str) -> None:
    """GEN-04 완화안: HARD 규칙을 SOFT로 낮춘다"""
    r = rows(db, m.ward_id)[code]
    if CATALOG[code].locked or not r.enabled or r.severity != HARD:
        raise ApiException(422, "RELAXATION_NOT_ALLOWED", f"'{CATALOG[code].name}' 규칙은 완화할 수 없습니다")
    before = view(r)
    r.severity = SOFT
    db.flush()
    audit.log(db, m.ward_id, m.user_id, "RULE_CHANGED", "RULE", code, before, {**view(r), "reason": reason})


def relaxable(db: Session, ward_id: uuid.UUID, code: str) -> bool:
    r = rows(db, ward_id).get(code)
    return r is not None and not CATALOG[code].locked and r.enabled and r.severity == HARD


def apply_preset(db: Session, user_id: uuid.UUID, preset_id: str) -> list[dict]:
    """RULE-04. 필요 인원(COVERAGE 값)은 유지한다"""
    m = members.require_head(db, user_id)
    try:
        preset = Preset(preset_id)
    except ValueError:
        raise not_found("PRESET_NOT_FOUND") from None
    rs = rows(db, m.ward_id)
    staff = rs["COVERAGE"].parameters
    for code, r in rs.items():
        for k, v in _preset_values(preset, code, staff).items():
            setattr(r, k, v)
    db.flush()
    audit.log(db, m.ward_id, user_id, "RULE_PRESET_APPLIED", "WARD", m.ward_id, None, preset)
    return list_(db, user_id)


def view(r: WardRule) -> dict:
    definition = CATALOG[r.code]
    return {"id": r.id, "code": r.code, "name": definition.name, "severity": HARD if definition.locked else r.severity,
            "enabled": r.enabled or definition.locked, "parameters": parameters(r.code, r.parameters),
            "locked": definition.locked, "version": r.version}


def check_staffing(staff: dict) -> None:
    if set(staff) != {"D", "E", "N"} or any(not isinstance(v, int) or isinstance(v, bool) or v < 0
                                            for v in staff.values()) or sum(staff.values()) == 0:
        raise ApiException(422, "INVALID_STAFFING", "필요 인원은 D/E/N 각각 0 이상, 합계 1 이상이어야 합니다")


def _check_params(code: str, params) -> dict:
    try:
        return parameters(code, params)
    except ValueError as exc:
        raise bad_request("INVALID_RULE_VALUE", str(exc), "parameters") from None


def _preset_values(preset: Preset, code: str, staff: dict) -> dict:
    d = CATALOG[code]
    return {"enabled": d.enabled and not (preset == Preset.MINIMAL and code in _MINIMAL_OFF), "severity": d.severity,
            "parameters": dict(staff) if code == "COVERAGE" else dict(d.params)}


# --- 공휴일 (RULE-02)
def in_month(db: Session, ward_id: uuid.UUID, first: date) -> list[dict]:
    """기본 공휴일에 병동 보정을 덮어쓴 결과. isHoliday=false는 기본 공휴일을 근무일로 바꾼 보정"""
    out = {first.replace(day=d): {"date": first.replace(day=d).isoformat(), "name": name, "isHoliday": True,
                                  "source": "DEFAULT", "reason": None}
           for (mo, d), name in (DEFAULT_HOLIDAYS | (HOLIDAYS_SINCE_2026 if first.year >= 2026 else {})).items()
           if mo == first.month}
    for h in db.scalars(select(Holiday).where(Holiday.ward_id == ward_id, Holiday.date >= first,
                                              Holiday.date <= month_end(first))):
        out[h.date] = {"date": h.date.isoformat(), "name": h.name, "isHoliday": h.is_holiday, "source": "WARD",
                       "reason": h.reason}
    return [out[d] for d in sorted(out)]


def holiday_dates(db: Session, ward_id: uuid.UUID, first: date) -> set[date]:
    return {date.fromisoformat(h["date"]) for h in in_month(db, ward_id, first) if h["isHoliday"]}


def holidays(db: Session, user_id: uuid.UUID, first: date) -> list[dict]:
    return in_month(db, members.require_head(db, user_id).ward_id, first)


def put_holiday(db: Session, user_id: uuid.UUID, d: date, is_holiday: bool, name: str | None,
                reason: str | None) -> dict:
    m = members.require_head(db, user_id)
    # 확정된 달의 공휴일이 바뀌면 OFF 목표·통계가 확정본과 어긋난다
    if db.scalar(select(Schedule.id).where(Schedule.ward_id == m.ward_id, Schedule.year_month == d.strftime("%Y-%m"),
                                           Schedule.status.in_([ScheduleStatus.CONFIRMED, ScheduleStatus.ARCHIVED]))):
        raise ApiException(422, "DATE_OUT_OF_SCOPE", "확정된 달의 공휴일은 보정할 수 없습니다")
    h = db.scalar(select(Holiday).where(Holiday.ward_id == m.ward_id, Holiday.date == d))
    before = None if h is None else (h.is_holiday, h.name)
    if h is None:
        h = Holiday(ward_id=m.ward_id, date=d)
        db.add(h)
    h.is_holiday = is_holiday
    h.name = (name or "").strip() or DEFAULT_HOLIDAYS.get((d.month, d.day)) or ("공휴일" if is_holiday else "근무일")
    h.reason = reason
    db.flush()
    audit.log(db, m.ward_id, user_id, "HOLIDAY_CHANGED", "HOLIDAY", d, before, (is_holiday, h.name))
    return next(x for x in in_month(db, m.ward_id, d.replace(day=1)) if x["date"] == d.isoformat())


def catalog(db: Session, user_id: uuid.UUID) -> list[dict]:
    members.require_head(db, user_id)
    return [{"code": code, "name": d.name, "severity": d.severity, "locked": d.locked,
             "defaultParameters": d.params} for code, d in CATALOG.items()]


def delete_holiday(db: Session, user_id: uuid.UUID, d: date) -> None:
    m = members.require_head(db, user_id)
    if db.scalar(select(Schedule.id).where(Schedule.ward_id == m.ward_id, Schedule.year_month == d.strftime("%Y-%m"),
                                           Schedule.status.in_([ScheduleStatus.CONFIRMED, ScheduleStatus.ARCHIVED]))):
        raise ApiException(422, "DATE_OUT_OF_SCOPE", "확정된 달의 공휴일은 보정할 수 없습니다")
    h = db.scalar(select(Holiday).where(Holiday.ward_id == m.ward_id, Holiday.date == d))
    if h is None:
        raise not_found("HOLIDAY_OVERRIDE_NOT_FOUND")
    audit.log(db, m.ward_id, user_id, "HOLIDAY_RESET", "HOLIDAY", d, (h.is_holiday, h.name), None)
    db.delete(h)
    db.flush()
