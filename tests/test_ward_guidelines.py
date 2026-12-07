"""병동 근무표 작성 유의사항: 야간 3일 후 다음 날 OFF(월 경계 포함), 퐁당퐁당 금지, 근무별 평균 숙련도, 못 쓴 O 이월"""
from dataclasses import replace
from datetime import date, timedelta

import pytest
from ortools.sat.python import cp_model

from app.domain import greedy
from app.domain.generator import _Model, generate
from app.domain.model import Duty, DutyRole, Gender, NurseInfo, NurseStatus, Preset, Role, Roster, Rules, Severity
from app.domain.rule_catalog import parameters
from app.domain.rule_engine import can_assign
from app.domain.validator import off_target, skill_mix, unused_offs, validate

NOV = date(2026, 11, 1)  # 일요일 시작, 주말 9일
DAYS = [NOV + timedelta(days=i) for i in range(30)]
LAST = NOV - timedelta(days=1)
D, E, N, O = Duty.D, Duty.E, Duty.N, Duty.O


def nurse(i, skill=3, start=date(2025, 1, 1), role=Role.NURSE):
    return NurseInfo(i, f"n{i}", DutyRole.GENERAL, NurseStatus.ACTIVE, start, role=role, skill_level=skill)


def rules(d=1, e=1, n=1, **settings):
    out = dict(Rules.preset(Preset.STANDARD, d, e, n).settings)
    for code, change in settings.items():
        out[code] = replace(out[code], **change)
    return Rules(out)


def ids(vs):
    return {v.rule_id for v in vs}


def test_validator_detects_ping_pong_and_three_night_rest():
    ns = [nurse(1), nurse(2), nurse(3)]
    cells = {1: dict(zip(DAYS, [D, O, E, O])),          # 근무·휴무 교대
             2: dict(zip(DAYS, [D, E, N, O, O])),       # 매일 다른 근무
             3: dict(zip(DAYS, [N, N, N, D]))}          # 야간 3일 다음 날 근무
    by = {(v.rule_id, v.nurse_id) for v in validate(Roster(NOV, ns, cells, rules(0, 0, 1), 0))}
    assert {("PING_PONG", 1), ("PING_PONG", 2), ("NIGHT_REST", 3)} <= by
    # 기존 하드 규칙 NIGHT_REST는 하루를 보며, 추가 회복 기준은 별도의 경고다.
    one_off = {3: dict(zip(DAYS, [N, N, N, O, D, D]))}
    assert "NIGHT_REST" not in ids(validate(Roster(NOV, ns, one_off, rules(0, 0, 1), 0)))
    # 기존 NIGHT_REST 설정을 2일로 바꾸면 이 패턴도 하드 위반이 된다.
    two = {3: dict(zip(DAYS, [N, N, D, D]))}
    assert "NIGHT_REST" not in ids(validate(Roster(NOV, ns, two, rules(0, 0, 1), 0)))
    strict = rules(0, 0, 1, NIGHT_REST={"parameters": {"nights": 2}})
    assert "NIGHT_REST" in ids(validate(Roster(NOV, ns, two, strict, 0)))


@pytest.mark.parametrize("return_duty", [D, E, N, Duty.ED])
def test_warns_after_only_one_rest_day_following_two_nights(return_duty):
    history = {LAST - timedelta(days=1): N, LAST: N}
    fixed = {DAYS[0]: Duty.AL, DAYS[1]: return_duty}
    r = Roster(NOV, [nurse(1)], {1: fixed}, rules(0, 0, 0), 0, before={1: history})
    warnings = [v for v in validate(r) if v.rule_id == "NIGHT_RECOVERY"]
    assert [(v.date, v.severity) for v in warnings] == [(DAYS[1], Severity.SOFT)]


@pytest.mark.parametrize("soften_hard", [False, True])
def test_cp_sat_preserves_two_recovery_days_at_month_boundary(soften_hard):
    n = nurse(1)
    history = {LAST - timedelta(days=1): N, LAST: N}
    r = Roster(NOV, [n], {1: {DAYS[0]: O}}, rules(), 0, before={1: history})
    model = _Model(r, soften_hard)
    model._nurse_hard(n)
    model.m.Add(model.lit(n, DAYS[1], O) == 0)
    assert cp_model.CpSolver().Solve(model.m) == cp_model.INFEASIBLE


def test_existing_fixed_return_keeps_rest_possible_and_warns():
    n = nurse(1)
    history = {LAST - timedelta(days=1): N, LAST: N}
    r = Roster(NOV, [n], {1: {DAYS[1]: Duty.ED}}, rules(), 0, before={1: history})
    model = _Model(r)
    model._nurse_hard(n)
    model.m.Add(model.lit(n, DAYS[0], O) == 1)
    solver = cp_model.CpSolver()
    assert solver.Solve(model.m) == cp_model.OPTIMAL
    out = r.with_cells(model.cells(solver))
    assert out.cell(n.id, DAYS[1]) == Duty.ED
    assert "NIGHT_RECOVERY" in ids(validate(out))


def test_greedy_recovers_after_two_nights_and_respects_future_fixed_education():
    n = nurse(1)
    history = {LAST - timedelta(days=1): N, LAST: N}
    r = Roster(NOV, [n], {1: {DAYS[0]: O}}, rules(1, 0, 0), 0, before={1: history})
    assert greedy.generate(r)[1][DAYS[1]] == O
    upcoming = Roster(NOV, [n], {1: {DAYS[2]: Duty.ED}}, rules(), 0, before={1: {LAST: N}})
    assert not can_assign(upcoming, n, N, DAYS[0])


def test_locked_rest_still_prevents_a_fourth_night_with_a_higher_consecutive_limit():
    n = nurse(1)
    history = {LAST - timedelta(days=i): N for i in range(3)}
    r = Roster(NOV, [n], {}, rules(0, 0, 1, MAX_CONSECUTIVE_NIGHTS={"parameters": {"max": 4}}),
               0, before={1: history})
    assert greedy.generate(r)[1][DAYS[0]] == O
    assert "NIGHT_REST" in ids(validate(r.with_cells({1: {DAYS[0]: N}})))
    model = _Model(r, soften_hard=True)
    model._nurse_hard(n)
    model.m.Add(model.lit(n, DAYS[0], N) == 1)
    assert cp_model.CpSolver().Solve(model.m) == cp_model.INFEASIBLE


def test_night_then_single_rest_day_then_night_is_a_soft_warning():
    """12/1 시연: 'N N N O N N N'처럼 나이트 사이 휴무가 하루뿐이면 NIGHT_GAP. 이틀 이상 쉬면 괜찮다.
    손으로 짠 근무표·엑셀로 가져온 근무표의 확정을 막지 않게 SOFT 경고다"""
    ns = [nurse(1)]

    def gap(cells, **kw):
        return [v for v in validate(Roster(NOV, ns, {1: dict(zip(DAYS, cells))}, rules(0, 0, 1), 0, **kw))
                if v.rule_id == "NIGHT_GAP"]

    short = gap([N, N, N, O, N, N, N])
    assert short and all(v.severity == Severity.SOFT for v in short)
    assert "NIGHT_REST" not in ids(validate(Roster(NOV, ns, {1: dict(zip(DAYS, [N, N, N, O, N, N, N]))}, rules(0, 0, 1), 0)))
    assert gap([O, N, O, N, O])                     # 나이트 하루씩이어도 사이 휴무가 하루면 경고
    assert gap([N, Duty.AL, N])                     # 연차 하루도 휴무로 본다
    assert not gap([N, N, N, O, O, N, N])           # 이틀 쉬면 괜찮다
    assert gap([O, N], before={1: {LAST: N}})       # 지난달 마지막 날 N → 1일 휴무 → 2일 N (월 경계)


def test_generator_keeps_two_rest_days_between_night_blocks():
    ns = [nurse(i) for i in range(1, 11)]
    r = Roster(NOV, ns, {}, rules(2, 2, 2), 10)
    out = r.with_cells(generate(r, max_seconds=8))
    for n in ns:
        row = "".join((out.cell(n.id, d) or Duty.O).value[0] for d in DAYS)
        assert "NON" not in row and "NAN" not in row, (n.id, row)
    assert "NIGHT_GAP" not in ids(validate(out))


def test_greedy_fallback_avoids_night_gap():
    from app.domain import greedy
    ns = [nurse(i) for i in range(1, 11)]
    r = Roster(NOV, ns, {}, rules(2, 2, 2), 10)
    out = r.with_cells(greedy.generate(r))
    assert "NIGHT_GAP" not in ids(validate(out))


@pytest.mark.parametrize("before,fixed,rest", [
    ({LAST - timedelta(days=1): N, LAST: N}, {DAYS[0]: N}, (DAYS[1],)),   # 지난달 N N + 1일 N
    ({LAST: N}, {DAYS[0]: N, DAYS[1]: N}, (DAYS[2],)),                   # 지난달 N + 1·2일 N N
])
def test_three_nights_across_months_get_next_day_off(before, fixed, rest):
    ns = [nurse(i) for i in range(1, 9)]
    r = Roster(NOV, ns, {1: fixed}, rules(), 10, before={1: before})
    out = r.with_cells(generate(r, max_seconds=3))
    assert all(out.cell(1, d) == O for d in rest), [out.cell(1, d) for d in DAYS[:5]]
    assert "NIGHT_REST" not in ids(validate(out))


def test_generator_avoids_ping_pong():
    ns = [nurse(i) for i in range(1, 9)]
    r = Roster(NOV, ns, {}, rules(), 10)
    out = r.with_cells(generate(r, max_seconds=5))
    assert "PING_PONG" not in ids(validate(out))


@pytest.mark.parametrize("pattern, mixed", [("DDEEN", True), ("DDNN", True), ("DN", True),
                                             ("DDOONN", False), ("DDDEE", False), ("EENNN", False)])
def test_day_and_night_in_one_work_run_is_ping_pong(pattern, mixed):
    cells = {1: {DAYS[i]: Duty(x) for i, x in enumerate(pattern)}}
    vs = validate(Roster(NOV, [nurse(1)], cells, rules(0, 0, 0), 0))
    assert any(v.rule_id == "PING_PONG" and "섞임" in v.message for v in vs) == mixed


def test_skill_mix_near_target():
    # 숙련도 1·5 각 6명: 근무마다 평균 3이 되려면 섞어야 한다
    ns = [nurse(i, skill=1) for i in range(6)] + [nurse(i, skill=5) for i in range(6, 12)]
    r = Roster(NOV, ns, {}, rules(2, 2, 2), 10)
    # 적정 인원 균등화·D/N 섞임 금지로 탐색이 늘어 8초로는 부족하다 (20초에서 평균 3.0)
    out = r.with_cells(generate(r, max_seconds=20))
    avgs = [a for d in DAYS for a in skill_mix(out, d).values()]
    # 남는 인력을 D/E/N에 나눠 근무가 3명인 날이 있다. 1·5만 있으면 3명 평균은 2.33/3.67이 최선 (섞지 않으면 1 또는 5)
    assert all(7 / 3 - 0.01 <= a <= 11 / 3 + 0.01 for a in avgs), sorted(avgs)[:3] + sorted(avgs)[-3:]
    low = Roster(NOV, ns, {0: {DAYS[0]: D}, 1: {DAYS[0]: D}}, rules(2, 0, 0), 0)
    assert any(v.rule_id == "SKILL_MIX" and v.date == DAYS[0] and v.severity == Severity.SOFT for v in validate(low))


def test_unused_offs_carry_into_next_month_target():
    ns = [nurse(1), nurse(2), nurse(0, role=Role.HEAD_NURSE)]
    # 1번 O 8일(목표 10 → 2일 남음), 2번 O 11일(초과는 깎지 않음), 수간호사는 평일 D 고정이라 제외
    cells = {1: {d: (O if i < 8 else D) for i, d in enumerate(DAYS)},
             2: {d: (O if i < 11 else D) for i, d in enumerate(DAYS)}}
    prev = Roster(NOV, ns, cells, rules(1, 0, 0), 10)
    assert unused_offs(prev) == {1: 2}
    dec = Roster(date(2026, 12, 1), ns, {}, rules(1, 0, 0), 10, off_carry=unused_offs(prev))
    assert off_target(dec, ns[0]) == 12 and off_target(dec, ns[1]) == 10


def test_generator_gives_carried_offs():
    ns = [nurse(i) for i in range(1, 11)]
    r = Roster(NOV, ns, {}, rules(2, 2, 2), 10, off_carry={1: 2})
    out = r.with_cells(generate(r, max_seconds=5))
    assert sum(out.cell(1, d) == O for d in DAYS) >= 12
    assert all(sum(out.cell(n.id, d) == O for d in DAYS) >= 10 for n in ns[1:])


@pytest.mark.parametrize("code,bad", [("NIGHT_REST", {"nights": 0}), ("SKILL_MIX", {"target": 6}),
                                      ("SKILL_MIX", {"target": "3"})])
def test_rejects_bad_parameters(code, bad):
    with pytest.raises(ValueError):
        parameters(code, bad)


def test_off_target_plus_one_is_female_only():
    r = Roster(NOV, [nurse(1), replace(nurse(2), gender=Gender.MALE)], {}, rules(1, 0, 0), 10)  # 주말 9 + 1
    assert off_target(r, r.nurses[0]) == 10 and off_target(r, r.nurses[1]) == 9


def test_female_charge_gets_one_weekday_off():
    """수간호사·차지: 주말·공휴일은 모두 O, 여성이면 +1을 평일 하루 O로 쓴다 (11/30)"""
    charge = replace(nurse(1), duty_role=DutyRole.CHARGE)
    male = replace(nurse(2), duty_role=DutyRole.CHARGE, gender=Gender.MALE)
    ns = [charge, male] + [nurse(i) for i in range(3, 13)]
    r = Roster(NOV, ns, {}, rules(2, 2, 2), 10)
    weekend = sum(d.weekday() >= 5 for d in DAYS)
    assert off_target(r, charge) == weekend + 1 and off_target(r, male) == weekend
    out = r.with_cells(generate(r, max_seconds=5))
    for n, extra in ((charge, 1), (male, 0)):
        assert all(out.cell(n.id, d) == O for d in DAYS if d.weekday() >= 5)
        assert sum(out.cell(n.id, d) == O for d in DAYS if d.weekday() < 5) == extra
    assert not [v for v in validate(out) if v.rule_id in ("WEEKDAY_DAY_ONLY", "OFF_TARGET") and v.nurse_id in (1, 2)]
    # 평일 O가 목표보다 많으면 위반
    two = {1: {d: (O if d.weekday() >= 5 or d in DAYS[1:3] else D) for d in DAYS}}
    assert "OFF_TARGET" in ids(validate(Roster(NOV, ns, two, rules(2, 2, 2), 10)))


def test_staffing_counts_female_charge_weekday_off():
    """여성 차지가 평일 하루 쉬면 교대 간호사가 그날 D를 하나 더 서야 한다 → 적정 인원 계산에 반영"""
    from app.domain.staffing import recommend
    charge = replace(nurse(1), duty_role=DutyRole.CHARGE)
    ns = [nurse(i) for i in range(2, 12)]
    female = recommend(Roster(NOV, [charge] + ns, {}, rules(2, 2, 2), 10))
    male = recommend(Roster(NOV, [replace(charge, gender=Gender.MALE)] + ns, {}, rules(2, 2, 2), 10))
    assert female["demand"] == male["demand"] + 1


def _night_counts(out, ns):
    return {n.id: sum(out.cell(n.id, d) == N for d in DAYS) for n in ns}


def test_generator_spreads_nights_evenly_including_new_nurses():
    """12/1 시연: 누구는 나이트 10개, 신입 6명은 거의 0. 나이트를 할 수 있는 날에 비례한 몫 ±1로 나눈다"""
    ns = [replace(nurse(i), duty_role=DutyRole.NEW if i % 4 == 0 else DutyRole.GENERAL) for i in range(1, 17)]
    r = Roster(NOV, ns, {}, rules(4, 3, 2), 10)
    counts = _night_counts(r.with_cells(generate(r, max_seconds=15)), ns)
    assert max(counts.values()) - min(counts.values()) <= 2, counts
    assert all(counts[n.id] > 0 for n in ns if n.duty_role == DutyRole.NEW), counts


def test_greedy_gives_new_nurses_nights_too():
    """대체 생성기(그리디)가 신입을 나이트 맨 뒤로 미뤄 신입만 0개가 되던 문제 (12/1 시연)"""
    from app.domain import greedy
    ns = [replace(nurse(i), duty_role=DutyRole.NEW if i % 4 == 0 else DutyRole.GENERAL) for i in range(1, 17)]
    r = Roster(NOV, ns, {}, rules(4, 3, 2), 10)
    counts = _night_counts(r.with_cells(greedy.generate(r)), ns)
    assert all(counts[n.id] > 0 for n in ns if n.duty_role == DutyRole.NEW), counts
    assert max(counts.values()) - min(counts.values()) <= 4, counts


@pytest.mark.parametrize("fixed_support", [False, True])
def test_greedy_preserves_a_night_slot_for_new_nurse(fixed_support):
    from app.domain import greedy

    nurses = [replace(nurse(1), status=NurseStatus.PREGNANT), replace(nurse(2), duty_role=DutyRole.NEW),
              nurse(3), nurse(4)]
    fixed = {3: {DAYS[0]: N}} if fixed_support else {}
    r = Roster(NOV, nurses, fixed, rules(0, 0, 2), 10)
    result = r.with_cells(greedy.generate(r))
    assert result.cell(3, DAYS[0]) == N
    assert result.cell(2, DAYS[0]) == N
