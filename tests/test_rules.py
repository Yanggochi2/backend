from dataclasses import replace
from datetime import date, timedelta

from app.domain.generator import generate
from app.domain.model import Duty, DutyRole, NurseInfo, NurseStatus, Preset, Roster, Rules, Severity
from app.domain.validator import validate

OCT = date(2026, 10, 1)
START = OCT


def nurse(i, role=DutyRole.GENERAL, status=NurseStatus.ACTIVE):
    return NurseInfo(i, f"n{i}", role, status, START)


def ids(vs):
    return {v.rule_id for v in vs}


def day(n):
    return START + timedelta(days=n)


def test_detects_hard_violations():
    rules = isolated_rules(Preset.STANDARD, 0, 0, 0)
    rules.settings["MAX_CONSECUTIVE_NIGHTS"] = replace(rules.settings["MAX_CONSECUTIVE_NIGHTS"], parameters={"max": 1})
    rules.settings["MAX_CONSECUTIVE_WORK"] = replace(rules.settings["MAX_CONSECUTIVE_WORK"], parameters={"max": 31})
    rules.settings["CHARGE_DAY_ONLY"] = replace(rules.settings["CHARGE_DAY_ONLY"], parameters={"allowedDuties": ["D"]})
    ns = [nurse(1, DutyRole.CHARGE), nurse(2, DutyRole.NEW), nurse(3, status=NurseStatus.PREGNANT)]
    cells = {1: {START: Duty.N}, 2: {day(1): Duty.N}, 3: {START: Duty.N, day(1): Duty.N, day(2): Duty.D}}
    # 신입(2)은 같은 날 임신자(3)가 N에 있어 단독이 아님. 3번의 N N D는 역순환 (야간 휴식은 3일 연속부터)
    quotas = {START: {"N": 2}, day(1): {"N": 2}, day(2): {"D": 1}}
    violations = validate(Roster(OCT, ns, cells, rules, 0, daily_staffing=quotas))
    assert {v.rule_id for v in violations if v.severity == Severity.HARD} == {
        "CHARGE_DAY_ONLY", "PREGNANT_NIGHT", "MAX_CONSECUTIVE_NIGHTS", "NIGHT_TO_DAY", "WEEKDAY_DAY_ONLY"}
    alone = Roster(OCT, [ns[1]], {2: {START: Duty.N}}, rules, 0)
    assert "NEW_NIGHT_ALONE" in ids(validate(alone))


def test_generator_satisfies_hard_rules_when_staff_is_enough():
    ns = [nurse(1, DutyRole.CHARGE), nurse(2, DutyRole.NEW), nurse(3, status=NurseStatus.PREGNANT)]
    ns += [nurse(i) for i in range(4, 15)]
    rules = isolated_rules(Preset.STANDARD, 3, 2, 2)
    # 차지 1명뿐이라 근무마다 차지·고연차는 끈다
    for code in ("CHARGE_EVERY_SHIFT", "SENIOR_EVERY_SHIFT"):
        rules.settings[code] = replace(rules.settings[code], enabled=False)
    cells = generate(Roster(OCT, ns, {5: {day(9): Duty.AL}}, rules, 0))
    out = Roster(OCT, ns, cells, rules, 0)
    assert out.cell(5, day(9)) == Duty.AL, "연차는 유지"
    assert [v for v in validate(out) if v.severity == Severity.HARD] == []


def test_reports_coverage_shortage_when_staff_is_short():
    rules = isolated_rules(Preset.STANDARD, 3, 3, 3)
    ns = [nurse(1)]
    cells = generate(Roster(OCT, ns, {}, rules, 0))
    assert "COVERAGE" in ids(validate(Roster(OCT, ns, cells, rules, 0)))


def test_generator_keeps_fixed_cells_and_counts_them_toward_coverage():
    ns = [nurse(i) for i in range(1, 13)]
    rules = isolated_rules(Preset.STANDARD, 2, 2, 2)
    cells = generate(Roster(OCT, ns, {1: {START: Duty.N}}, rules, 0))
    assert cells[1][START] == Duty.N
    assert sum(1 for n in ns if cells[n.id].get(START) == Duty.N) == 2, "고정 셀 포함 필요 인원만큼만 배정"


def test_coverage_disallows_staff_above_quota():
    rules = isolated_rules(Preset.STANDARD, 1, 0, 0)
    ns = [nurse(1), nurse(2)]
    roster = Roster(OCT, ns, {1: {START: Duty.D}, 2: {START: Duty.D}}, rules, 15)
    assert any(v.rule_id == "COVERAGE_EXCESS" and v.date == START and v.severity == Severity.HARD for v in validate(roster))


def test_off_target_detects_both_excess_and_shortage():
    rules = Rules.preset(Preset.STANDARD, 0, 0, 0)
    ns = [nurse(1), nurse(2)]
    days = Roster(OCT, ns, {}, rules, 10).days()
    cells = {
        1: {d: Duty.O if i < 13 else Duty.D for i, d in enumerate(days)},
        2: {d: Duty.O if i < 7 else Duty.D for i, d in enumerate(days)},
    }
    violations = [v for v in validate(Roster(OCT, ns, cells, rules, 10)) if v.rule_id == "OFF_TARGET"]
    assert {v.nurse_id for v in violations} == {1, 2}
    assert any("과다" in v.message for v in violations)
    assert any("부족" in v.message for v in violations)


def test_generator_distributes_off_within_target_tolerance():
    ns = [nurse(i) for i in range(1, 11)]
    rules = Rules.preset(Preset.STANDARD, 2, 2, 1)
    roster = Roster(OCT, ns, {}, rules, 15)
    result = roster.with_cells(generate(roster))
    assert not [v for v in validate(result) if v.rule_id in {"COVERAGE", "COVERAGE_EXCESS"}]
    offs = [sum(result.cell(n.id, d) == Duty.O for d in result.days()) for n in ns]
    assert all(o >= 15 for o in offs) and sum(offs) == 5 * len(result.days()), offs


def test_consecutive_rules_span_month_boundary():
    """리뷰 #1: 9/29~10/3 연속 야간 5일은 월이 바뀌어도 위반이어야 한다"""
    rules = isolated_rules(Preset.STANDARD, 0, 0, 0)  # 연속 야간 최대 3, N→D 금지
    ns = [nurse(1), nurse(2)]
    before = {1: {day(-2): Duty.N, day(-1): Duty.N}, 2: {day(-1): Duty.N}}
    cells = {1: {START: Duty.N, day(1): Duty.N, day(2): Duty.N}, 2: {START: Duty.D}}
    vs = validate(Roster(OCT, ns, cells, rules, 0, before=before))
    assert [v.date for v in vs if v.rule_id == "MAX_CONSECUTIVE_NIGHTS"] == [day(1), day(2)]
    assert any(v.rule_id == "NIGHT_TO_DAY" and v.nurse_id == 2 and v.date == START for v in vs)
    assert all(v.date is None or v.date >= START for v in vs), "이전 달 날짜는 위반으로 보고하지 않음"


def test_generator_respects_previous_month_streak():
    rules = isolated_rules(Preset.STANDARD, 0, 0, 1)
    ns = [nurse(1), nurse(2)]
    before = {1: {day(-3): Duty.N, day(-2): Duty.N, day(-1): Duty.N}}
    cells = generate(Roster(OCT, ns, {}, rules, 0, before=before))
    assert cells[1].get(START) != Duty.N, "전달 말 N 3연속이면 1일 N 불가"


def test_wish_duty_is_preferred_and_checked():
    """리뷰 #9: 희망 근무는 생성에 반영되고, 미반영 시 소프트 위반"""
    rules = isolated_rules(Preset.STANDARD, 1, 0, 0)
    ns = [nurse(1), nurse(2)]
    wish = {2: {START: Duty.D}}
    cells = generate(Roster(OCT, ns, {}, rules, 0, wish_duties=wish))
    assert cells[2][START] == Duty.D, "희망한 사람이 먼저 배정"
    ignored = {1: {START: Duty.D}, 2: {START: Duty.O}}
    vs = validate(Roster(OCT, ns, ignored, rules, 0, wish_duties=wish))
    assert any(v.rule_id == "WISH_DUTY_IGNORED" and v.severity == Severity.SOFT for v in vs)


def isolated_rules(*args):
    from dataclasses import replace
    rules = Rules.preset(*args)
    rules.settings["OFF_TARGET"] = replace(rules.settings["OFF_TARGET"], enabled=False)
    return rules


def test_night_gap_warns_but_does_not_block_confirm():
    """나이트 사이 휴무 하루(NIGHT_GAP)는 SOFT라, 손으로 짠 근무표도 경고를 확인하면 확정할 수 있다 (12/1 시연)"""
    from conftest import YM, add_nurses, ward_head
    h = ward_head(0, 0, 1)
    ns = add_nurses(h, 1)
    s = h.data("POST", "/wards/me/schedules", {"yearMonth": YM})
    days = sorted({c["date"] for c in s["cells"]})
    pattern = ["N", "N", "O", "N", "N"] + ["O"] * (len(days) - 5)  # N N · 휴무 하루 · N N
    off = next(r for r in h.data("GET", "/wards/me/rules") if r["code"] == "OFF_TARGET")
    h.data("PATCH", f"/wards/me/rules/{off['id']}", {"enabled": False})
    cov = next(r for r in h.data("GET", "/wards/me/rules") if r["code"] == "COVERAGE")
    h.data("PATCH", f"/wards/me/rules/{cov['id']}", {"enabled": False})
    h.data("PATCH", f"/wards/me/schedules/{s['id']}/cells",
           {"baseVersion": s["version"], "changes": [{"nurseId": ns[0], "date": d, "dutyCode": x} for d, x in zip(days, pattern)]})
    vs = h.data("GET", f"/wards/me/schedules/{s['id']}/violations")
    vs = vs if isinstance(vs, list) else vs.get("items", vs.get("violations", []))
    gap = [v for v in vs if v.get("ruleId") == "NIGHT_GAP" or v.get("ruleCode") == "NIGHT_GAP"]
    assert gap and all(v["severity"] == "SOFT" for v in gap), vs
    hard = [v for v in vs if v["severity"] == "HARD"]
    assert not hard, hard
    r = h("POST", f"/wards/me/schedules/{s['id']}/confirm", {"acknowledgedSoftViolationIds": [v["id"] for v in vs]})
    assert r.status_code == 200, r.text


def test_night_rest_is_locked_hard():
    from conftest import err, ward_head
    h = ward_head(1, 1, 1)
    rule = next(r for r in h.data("GET", "/wards/me/rules") if r["code"] == "NIGHT_REST")
    assert rule["locked"] is True
    err(h("PATCH", f"/wards/me/rules/{rule['id']}", {"enabled": False}), 409, "RULE_CONFLICT")
    err(h("PATCH", f"/wards/me/rules/{rule['id']}", {"severity": "SOFT"}), 409, "RULE_CONFLICT")


def test_migration_turns_old_disabled_locked_rule_back_on():
    from sqlalchemy import text
    from app.persistence.db import engine
    from app.persistence.migrations import upgrade
    from conftest import ward_head
    h = ward_head(1, 1, 1)
    rule = next(r for r in h.data("GET", "/wards/me/rules") if r["code"] == "NIGHT_REST")
    with engine.begin() as c:  # UUID 저장 형식은 DB마다 다르다 (SQLite 32자리 hex / PostgreSQL uuid)
        hit = sum(c.execute(text("UPDATE ward_rules SET enabled = FALSE, severity = 'SOFT' WHERE CAST(id AS VARCHAR(36)) = :id"),
                            {"id": i}).rowcount for i in (rule["id"], rule["id"].replace("-", "")))
    assert hit == 1
    upgrade(engine)
    rule = next(r for r in h.data("GET", "/wards/me/rules") if r["code"] == "NIGHT_REST")
    assert rule["enabled"] is True and rule["severity"] == "HARD"
