"""GEN-01 CP-SAT 생성기: 하드 규칙을 지키는지, 30명 병동에서 품질이 나오는지"""
from dataclasses import replace
from datetime import date, timedelta

from ortools.sat.python import cp_model

from app.domain import greedy, staffing
from app.domain.generator import _Model, generate
from app.domain.model import Duty, DutyRole, NurseInfo, NurseStatus, Preset, Roster, Rules, RuleSetting, Severity
from app.domain.validator import unused_offs, validate

NOV = date(2026, 11, 1)
DAYS = [NOV + timedelta(days=i) for i in range(30)]
REVERSE = {(Duty.E, Duty.D), (Duty.N, Duty.D), (Duty.N, Duty.E)}


def rules(d, e, n, **settings):
    """STANDARD 프리셋에 규칙별 설정을 덮어쓴다. 값이 None이면 그 규칙을 끈다"""
    base = Rules.preset(Preset.STANDARD, d, e, n)
    out = dict(base.settings)
    for code, change in settings.items():
        out[code] = replace(out[code], enabled=False) if change is None else replace(out[code], **change)
    return Rules(out)


def nurse(i, role=DutyRole.GENERAL, status=NurseStatus.ACTIVE):
    return NurseInfo(i, f"n{i}", role, status, date(2025, 1, 1))


def run(r: Roster, seconds=1):
    out = r.with_cells(generate(r, max_seconds=seconds))
    return out, validate(out)


def hard(vs):
    return [v for v in vs if v.severity == Severity.HARD]


def seq(out, nurse_id):
    return [out.cell(nurse_id, d) for d in DAYS]


def test_night_fairness_weights_midmonth_and_fixed_leave_by_opportunities():
    ns = [nurse(1), replace(nurse(2), affiliation_start=DAYS[15]), nurse(3)]
    fixed = {3: {day: Duty.AL for day in DAYS[:15]}}
    daily = {day: {"N": 0} for day in DAYS[12:]}
    r = Roster(NOV, ns, fixed, rules(0, 0, 1), 0, daily_staffing=daily)
    model = _Model(r)
    model._night_share()
    regular = [model.count(n, DAYS, Duty.N) for n in ns[:3]]
    model.m.Add(sum(regular) == 12)
    model.m.Minimize(sum(weight * cost for weight, cost in model.cost))
    solver = cp_model.CpSolver()
    assert solver.Solve(model.m) == cp_model.OPTIMAL
    assert [solver.Value(count) for count in regular] == [6, 3, 3]


def test_evening_fairness_weights_midmonth_and_fixed_leave_by_opportunities():
    ns = [nurse(1), replace(nurse(2), affiliation_start=DAYS[15]), nurse(3)]
    r = Roster(NOV, ns, {3: {d: Duty.AL for d in DAYS[:15]}}, rules(0, 1, 0), 0)
    model = _Model(r)
    model._add_shift_share(Duty.E, 12)
    counts = [model.count(n, DAYS, Duty.E) for n in ns]
    model.m.Add(sum(counts) == 12)
    model.m.Minimize(sum(weight * cost for weight, cost in model.cost))
    solver = cp_model.CpSolver()
    assert solver.Solve(model.m) == cp_model.OPTIMAL
    assert [solver.Value(count) for count in counts] == [6, 3, 3]


def test_legacy_night_only_role_is_treated_as_general():
    n = nurse(1, DutyRole.NIGHT_ONLY)
    assert n.duty_role == DutyRole.GENERAL
    r = Roster(NOV, [n], {}, rules(1, 0, 0), 10)
    assert greedy.generate(r)[n.id][NOV] == Duty.D


def test_pregnancy_protection_remains_hard_in_cpsat_fallback():
    n = nurse(1, status=NurseStatus.PREGNANT)
    r = Roster(NOV, [n], {}, rules(0, 0, 1), 0)
    model = _Model(r, soften_hard=True)
    model._nurse_hard(n)
    model.m.Add(model.lit(n, DAYS[0], Duty.N) == 1)
    assert cp_model.CpSolver().Solve(model.m) == cp_model.INFEASIBLE


def test_locked_leave_can_use_existing_off_carry_to_fill_staffing():
    ns = [nurse(1), nurse(2)]
    fixed = {1: {**dict.fromkeys([*DAYS[:3], DAYS[10], DAYS[11]], Duty.AL), DAYS[15]: Duty.O},
             2: {DAYS[9]: Duty.O}}
    r = Roster(NOV, ns, fixed, rules(1, 0, 0), 15)
    assert staffing.recommend(r)["surplus"] == -5
    result, violations = run(r, seconds=4)
    assert hard(violations) == []
    assert sum(unused_offs(result).values()) == 5
    assert all(result.cell(n, day) == duty for n, row in fixed.items() for day, duty in row.items())


def test_evening_run_is_capped_across_the_month_boundary():
    n = nurse(1)
    before = {n.id: {NOV - timedelta(days=i): Duty.E for i in range(1, 5)}}
    r = Roster(NOV, [n], {}, rules(0, 1, 0), 0, before=before)
    model = _Model(r, soften_hard=True)
    model._nurse_hard(n)
    model.m.Add(model.lit(n, NOV, Duty.E) == 1)
    assert cp_model.CpSolver().Solve(model.m) == cp_model.INFEASIBLE
    assert greedy.generate(r)[n.id][NOV] == Duty.O
    fixed = r.with_cells({n.id: {NOV: Duty.E}})
    assert any(v.rule_id == "MAX_CONSECUTIVE_EVENINGS" and v.severity == Severity.SOFT for v in validate(fixed))


def test_regular_day_streak_is_capped_but_charge_and_head_keep_weekday_rota():
    from app.domain.model import Role

    monday = DAYS[1]
    weekdays = DAYS[1:6]
    ns = [nurse(1), nurse(2, DutyRole.CHARGE), replace(nurse(3), role=Role.HEAD_NURSE)]
    for n in ns:
        r = Roster(NOV, [n], {n.id: dict.fromkeys(weekdays[:-1], Duty.D)}, rules(1, 0, 0), 10)
        model = _Model(r)
        model._nurse_hard(n)
        model.m.Add(model.lit(n, monday + timedelta(days=4), Duty.D) == 1)
        status = cp_model.CpSolver().Solve(model.m)
        assert status == (cp_model.OPTIMAL if n.weekday_only else cp_model.INFEASIBLE)


def test_recommendation_explains_remainder_without_overwriting_dates():
    ns = [nurse(i) for i in range(1, 7)]
    locked = DAYS[8]
    r = Roster(NOV, ns, {1: {DAYS[5]: Duty.AL}}, rules(2, 1, 0), 9,
               daily_staffing={locked: {"D": 1, "E": 0}})
    hint = staffing.recommend(r)
    quotas = hint["surplusRecommended"]
    base = replace(r, rules=rules(quotas["D"], quotas["E"], quotas["N"]))
    assert hint["surplusAfterRecommendation"] == staffing.recommend(base)["surplus"] > 0
    suggestions = {date.fromisoformat(row["date"]): {"D": row["D"]} for row in hint["dailyStaffingRecommended"]}
    assert suggestions and locked not in suggestions
    adjusted = replace(base, daily_staffing={**r.daily_staffing, **suggestions})
    assert staffing.recommend(adjusted)["surplus"] == max(0, hint["surplusAfterRecommendation"] - len(suggestions))


def test_recommendation_accounts_for_fixed_off_before_raising_monthly_quotas():
    ns = [nurse(i) for i in range(1, 9)]
    busy_day = DAYS[12]
    r = Roster(NOV, ns, {i: {busy_day: Duty.O} for i in range(1, 6)}, rules(2, 1, 0), 10)
    hint = staffing.recommend(r, keep_fixed_offs=True)
    assert hint["surplus"] > len(DAYS)
    assert hint["surplusRecommended"] == hint["current"]
    assert all(row["date"] != busy_day.isoformat() for row in hint["dailyStaffingRecommended"])


def test_small_ward_keeps_every_hard_rule():
    ns = [nurse(1, DutyRole.CHARGE), nurse(2, status=NurseStatus.PREGNANT), nurse(3, DutyRole.NEW)]
    ns += [nurse(i) for i in range(4, 16)]
    fixed = {5: {DAYS[9]: Duty.AL, DAYS[10]: Duty.AL}, 6: {DAYS[3]: Duty.N}}
    # 차지 1명이라 근무마다 차지는 불가능 → '차지는 D만' 규칙으로 검사
    rules_ = rules(2, 2, 2, CHARGE_DAY_ONLY={"parameters": {"allowedDuties": ["D"]}},
                   CHARGE_EVERY_SHIFT=None, SENIOR_EVERY_SHIFT=None, OFF_TARGET=None)
    out, vs = run(Roster(NOV, ns, fixed, rules_, 8), seconds=8)
    assert hard(vs) == []
    assert out.cell(5, DAYS[9]) == Duty.AL and out.cell(6, DAYS[3]) == Duty.N, "연차·고정 칸 유지"
    for n in ns:
        xs = seq(out, n.id)
        assert all((a, b) not in REVERSE for a, b in zip(xs, xs[1:])), f"{n.id} 역순환"
        for i in range(2, len(xs) - 1):
            if xs[i - 2] == xs[i - 1] == xs[i] == Duty.N:
                assert not xs[i + 1].is_work, f"{n.id} 야간 3일 다음 날 OFF"
    assert all(x == Duty.D for x in seq(out, 1) if x.is_work), "차지는 D만"
    assert Duty.N not in seq(out, 2), "임신 중 야간 없음"


def test_continues_last_month_nights():
    ns = [nurse(i) for i in range(1, 13)]
    # 지난달 말 N N N → 연속 야간 3일을 채웠으므로 1일은 OFF (야간 후 휴식)
    before = {1: {NOV - timedelta(days=k): Duty.N for k in (1, 2, 3)}}
    out, vs = run(Roster(NOV, ns, {}, rules(2, 2, 2, OFF_TARGET=None), 8, before=before), seconds=5)
    assert hard(vs) == [] and out.cell(1, DAYS[0]) == Duty.O


def test_on_leave_nurse_is_off_and_shortage_still_returns_cells():
    ns = [nurse(1), nurse(2, status=NurseStatus.ON_LEAVE)]
    out, vs = run(Roster(NOV, ns, {}, rules(1, 1, 1), 8))
    assert set(seq(out, 2)) == {Duty.O}
    assert "COVERAGE" in {v.rule_id for v in hard(vs)}, "인원 부족은 하드 위반으로 남는다"
    assert all(x is not None for x in seq(out, 1))


def test_shortage_empties_day_shift_first():
    # 12명 × 20일 = 240칸 < 필요 (4+3+3)×30 = 300칸. 모자라는 60칸은 D에서 비우고 E·N은 채운다
    ns = [nurse(i) for i in range(1, 13)]
    out, vs = run(Roster(NOV, ns, {}, rules(4, 3, 3, COVERAGE={"severity": Severity.SOFT}), 10), seconds=10)
    count = {x: [sum(out.cell(n.id, d) == x for n in ns) for d in DAYS] for x in (Duty.D, Duty.E, Duty.N)}
    assert min(count[Duty.E]) == 3 and min(count[Duty.N]) == 3, count
    assert sum(count[Duty.D]) >= 240 - 180 and max(count[Duty.N]) == 3


def test_one_conflicting_nurse_keeps_fixed_off_without_exceeding_quota():
    """고정 OFF가 월 목표를 넘겨도 누구의 휴무를 덮어쓰거나 교대 정원을 올리지 않는다."""
    ns = [nurse(i) for i in range(1, 16)]
    # 1번에게 O 12개를 미리 넣어 OFF 목표(8)와 부딪치게 한다
    fixed = {1: {DAYS[i]: Duty.O for i in range(12)}}
    rules_ = rules(2, 2, 2, CHARGE_EVERY_SHIFT=None, SENIOR_EVERY_SHIFT=None)
    out, vs = run(Roster(NOV, ns, fixed, rules_, 8), seconds=10)
    assert all(out.cell(1, d) == Duty.O for d in DAYS[:12])
    assert all(out.cell(n.id, d) is not None for n in ns for d in DAYS)
    assert not any(v.rule_id == "COVERAGE_EXCESS" for v in vs)


def test_greedy_uses_off_for_staff_above_date_specific_quota():
    from app.domain import greedy
    from app.domain.validator import coverage

    ns = [nurse(i) for i in range(1, 13)]
    r = Roster(NOV, ns, {}, rules(2, 2, 1), 9, daily_staffing={DAYS[0]: {"D": 1, "E": 0}})
    out = r.with_cells(greedy.generate(r))
    for day in DAYS:
        counts = coverage(out, day)
        assert all(counts.get(duty, 0) == r.required(duty, day) for duty in (Duty.D, Duty.E, Duty.N))
        assert counts[Duty.O] == len(ns) - sum(r.required(duty, day) for duty in (Duty.D, Duty.E, Duty.N))


def test_day_quota_caps_weekday_only_staff_too():
    from app.domain import greedy
    from app.domain.validator import coverage

    ns = [nurse(1, DutyRole.CHARGE), nurse(2, DutyRole.CHARGE)] + [nurse(i) for i in range(3, 9)]
    zero_day = DAYS[1]
    r = Roster(NOV, ns, {}, rules(1, 0, 0), 8, daily_staffing={zero_day: {"D": 0}})
    for cells in (generate(r, max_seconds=4), greedy.generate(r)):
        out = r.with_cells(cells)
        assert all(coverage(out, day).get(Duty.D, 0) == r.required(Duty.D, day) for day in DAYS)
        assert all(out.cell(n.id, zero_day) == Duty.O for n in ns)


def test_greedy_fills_both_shift_minimums_before_surplus():
    from app.domain import greedy
    from app.domain.validator import coverage

    ns = [nurse(i) if i < 3 else replace(nurse(i), affiliation_start=DAYS[1]) for i in range(1, 9)]
    r = Roster(NOV, ns, {}, rules(1, 1, 0), 8)
    out = r.with_cells(greedy.generate(r))
    assert coverage(out, DAYS[0]) == {Duty.D: 1, Duty.E: 1}


def test_greedy_surplus_does_not_remove_following_day_minimum():
    from app.domain import greedy
    from app.domain.validator import coverage

    ns = [nurse(i) if i < 4 else replace(nurse(i), affiliation_start=DAYS[2]) for i in range(1, 9)]
    fixed = {i: {DAYS[1]: Duty.AL} for i in (1, 2)}
    settings = rules(1, 1, 0, MAX_CONSECUTIVE_WORK={"parameters": {"max": 1}})
    r = Roster(NOV, ns, fixed, settings, 8, daily_staffing={DAYS[1]: {"E": 0}})
    out = r.with_cells(greedy.generate(r))
    assert out.cell(3, DAYS[0]) == Duty.O
    assert coverage(out, DAYS[1])[Duty.D] == 1
    assert all(out.cell(i, DAYS[1]) == Duty.AL for i in (1, 2))


def test_fixed_excess_off_does_not_relax_other_nurses_off_limits():
    affected, other = nurse(1), nurse(2)
    fixed = {affected.id: {day: Duty.O for idx, day in enumerate(DAYS) if idx % 5 in (3, 4)}}
    r = Roster(NOV, [affected, other], fixed, rules(1, 1, 1), 8)
    model = _Model(r)
    model.build()
    model.m.Add(model.count(affected, DAYS, Duty.O) == 12)
    solver = cp_model.CpSolver()
    assert solver.Solve(model.m) == cp_model.OPTIMAL
    assert solver.Value(model.count(other, DAYS, Duty.O)) <= 8
    model.m.Add(model.count(other, DAYS, Duty.O) >= 9)
    assert solver.Solve(model.m) == cp_model.INFEASIBLE
