"""SCH-06. 프레임워크에 의존하지 않는 순수 규칙 검증."""
from collections import Counter
from dataclasses import replace
from datetime import date, timedelta

from app.domain.model import (NIGHT_ONLY_MAX_NIGHTS, SENIOR_ROLES, Duty, DutyRole, Gender, NurseStatus, Roster, Severity,
                              StaffType, Violation)
from app.domain.rule_engine import assignment_violations

HARD, SOFT = Severity.HARD, Severity.SOFT


def validate(r: Roster) -> list[Violation]:
    out: list[Violation] = []
    off_notes: list[Violation] = []  # 이월되는 OFF 부족 또는 정원을 지키며 발생한 추가 OFF
    days = r.days()
    rules = r.rules
    counts = {d: coverage(r, d) for d in days}
    exact = coverage_matches(r, counts)

    for n in r.nurses:
        offs = 0
        wish = r.wish_offs.get(n.id, set())
        for d in days:
            x = r.cell(n.id, d)
            out.extend(assignment_violations(r, n, d))
            out.extend(_patterns(r, n, d, x))

            if x == Duty.O and n.affiliated(d):
                offs += 1
            if d in wish and x not in (Duty.O, Duty.AL):
                out.append(Violation(SOFT, "WISH_OFF_IGNORED", n.id, d, x, "희망 오프 미반영"))
            wish_duty = r.wish_duty(n.id, d)
            if wish_duty is not None and x != wish_duty and x != Duty.AL:
                out.append(Violation(SOFT, "WISH_DUTY_IGNORED", n.id, d, x, f"희망 근무 {wish_duty} 미반영"))
            for p in n.preceptees:
                other = r.cell(p, d)
                if x and x.is_work and other and other.is_work and x != other:
                    out.append(Violation(SOFT, "PRECEPTOR_MISMATCH", n.id, d, x, "담당 신입과 듀티 불일치"))

        tolerance = rules.parameter("OFF_TARGET", "maxDeviation")
        target = off_target(r, n)
        if n.status != NurseStatus.ON_LEAVE and abs(offs - target) > tolerance:
            v = Violation(SOFT, "OFF_TARGET", n.id, None, None,
                          f"OFF {'과다' if offs > target else '부족'}: {offs}일 / 목표 {target}일 (허용 편차 ±{tolerance}일)")
            # 정원이 모두 맞는 근무표의 추가 O는 정원에 맞춰 생긴 휴무로 안내한다.
            (out if offs > target and not exact else off_notes).append(v)
        nights = sum(1 for d in days if r.cell(n.id, d) == Duty.N)
        limit = NIGHT_ONLY_MAX_NIGHTS if n.duty_role == DutyRole.NIGHT_ONLY else rules.parameter("MAX_MONTHLY_NIGHTS", "max")
        if nights > limit:
            out.append(Violation(SOFT, "MAX_MONTHLY_NIGHTS", n.id, None, None, f"월 야간 {nights}회 (최대 {limit})"))
        out.extend(_weekly_rest(r, n, days))

    goal = rules.parameter("SKILL_MIX", "target")
    for d in days:
        for duty, avg in skill_mix(r, d).items():
            if abs(avg - goal) > SKILL_TOLERANCE:
                out.append(Violation(SOFT, "SKILL_MIX", None, d, duty, f"{duty} 평균 숙련도 {avg:.1f} (목표 {goal})"))
        for duty in (Duty.D, Duty.E, Duty.N):
            need, have = r.required(duty, d), counts[d].get(duty, 0)
            if have != need:
                code, direction = ("COVERAGE", "미달") if have < need else ("COVERAGE_EXCESS", "초과")
                out.append(Violation(
                    HARD, code, None, d, duty,
                    f"{duty} 인원 {direction}: 정원 {need}명 / 배정 {have}명",
                ))
        for code, roles, label in (("CHARGE_EVERY_SHIFT", {DutyRole.CHARGE}, "차지"),
                                   ("SENIOR_EVERY_SHIFT", SENIOR_ROLES, "고연차(차지·프리셉터)")):
            if not has_role(r, roles):
                continue
            for duty in (Duty.D, Duty.E, Duty.N):
                if r.required(duty, d) > 0 and not any(
                        n.staff_type == StaffType.NURSE and n.duty_role in roles and n.affiliated(d)
                        and r.cell(n.id, d) == duty for n in r.nurses):
                    out.append(Violation(HARD, code, None, d, duty, f"{duty} 근무에 {label} 없음"))
    return ([replace(v, severity=rules.severity_for(v.rule_id)) for v in out if rules.enabled(v.rule_id)]
            + [v for v in off_notes if rules.enabled(v.rule_id)])


OFFISH = (Duty.O, Duty.AL)


def off_target(r: Roster, n) -> int:
    """O만 센다. 연차·교육은 별도. 차지는 주5일, 중도 소속은 월 목표 비례."""
    days = [d for d in r.days() if n.affiliated(d)]
    if n.status == NurseStatus.ON_LEAVE:
        return len(days)
    if n.weekday_only:
        # 주말·공휴일은 모두 O. 여성이면 +1을 평일 하루 O로 쓴다 (11/30)
        rest = sum(d.weekday() >= 5 or d in r.holidays for d in days)
        return rest + (n.gender == Gender.FEMALE and r.off_target > 0 and rest < len(days))
    # 월 목표(주말∪공휴일 + 1)의 +1은 여성만 받는다
    base = r.off_target - (n.gender == Gender.MALE and r.off_target > 0)
    target = (base * len(days) + len(r.days()) // 2) // len(r.days())
    # 확정된 지난달에 다 못 쓴 O는 이번 달 목표에 더한다 (소속 일수를 넘지 않게)
    target = min(len(days), target + r.off_carry.get(n.id, 0))
    if n.duty_role == DutyRole.NIGHT_ONLY and r.off_target > 0:
        target = max(target, len(days) - NIGHT_ONLY_MAX_NIGHTS)
    return target


def excess_off_groups(r: Roster) -> list[dict]:
    """OFF를 목표보다 많이 사용한 간호사와 연차로 확인할 수 있는 OFF 날짜."""
    groups = []
    tolerance = r.rules.parameter("OFF_TARGET", "maxDeviation")
    for nurse in r.nurses:
        if nurse.staff_type != StaffType.NURSE or nurse.status == NurseStatus.ON_LEAVE:
            continue
        offs = sorted((day for day, duty in r.cells.get(nurse.id, {}).items()
                       if duty == Duty.O and nurse.affiliated(day) and day.replace(day=1) == r.month),
                      key=lambda day: (nurse.weekday_only and day.weekday() < 5 and day not in r.holidays, day))
        excess = len(offs) - off_target(r, nurse)
        if excess > tolerance:
            groups.append({"nurseId": nurse.id, "name": nurse.name, "excessCount": excess,
                           "dates": [day.isoformat() for day in offs]})
    return groups


def unused_offs(r: Roster) -> dict:
    """
    그 달에 O 목표보다 덜 쉰 만큼 (다음 달로 이월). 교대 근무 간호사만, 초과 사용은 깎지 않는다.
    비어 있는(미배정) 날은 쉬었는지 일했는지 모르므로 쉰 날로 본다. 그래야 근무를 넣지 않은 채 확정된 사람의
    O 목표 전체가 다음 달로 넘어가지 않는다 (#98)
    """
    out = {}
    for n in r.nurses:
        if n.weekday_only or n.status == NurseStatus.ON_LEAVE or r.off_target <= 0:
            continue
        days = [d for d in r.days() if n.affiliated(d)]
        left = off_target(r, n) - sum(1 for d in days if r.cell(n.id, d) in (Duty.O, None))
        if left > 0:
            out[n.id] = left
    return out


SKILL_TOLERANCE = 0.5  # 근무별 평균 숙련도가 목표에서 이만큼 넘게 벗어나면 SKILL_MIX 위반


def skill_mix(r: Roster, d: date) -> dict[Duty, float]:
    """듀티별 평균 숙련도. 평일 D 고정(수간호사·차지)은 교대 구성이 아니라 뺀다"""
    by: dict[Duty, list[int]] = {}
    for n in r.nurses:
        x = r.cell(n.id, d)
        if (n.staff_type == StaffType.NURSE and x is not None and x.is_work and n.affiliated(d)
                and not n.weekday_only):
            by.setdefault(x, []).append(n.skill_level)
    return {x: sum(v) / len(v) for x, v in by.items()}


def has_role(r: Roster, roles) -> bool:
    """근무마다 차지·고연차 규칙은 병동에 그 역할이 한 명이라도 있을 때만 적용한다"""
    return any(n.staff_type == StaffType.NURSE and n.duty_role in roles and n.status != NurseStatus.ON_LEAVE
               for n in r.nurses)


def _patterns(r: Roster, n, d: date, x: Duty | None) -> list[Violation]:
    """앞뒤 근무를 보는 소프트 규칙. 앞뒤가 미배정이면 판단하지 않는다"""
    out = []
    one = timedelta(days=1)
    p1, p2, nxt = r.cell(n.id, d - one), r.cell(n.id, d - 2 * one), r.cell(n.id, d + one)
    work = x is not None and x.is_work
    if x == Duty.D and p1 in OFFISH and p2 == Duty.N:
        out.append(Violation(SOFT, "NIGHT_OFF_DAY", n.id, d, x, "나이트-오프-데이 (휴식 부족)"))
    if x is not None and p1 is not None and nxt is not None:
        if work and not p1.is_work and not nxt.is_work:
            out.append(Violation(SOFT, "ISOLATED_SHIFT", n.id, d, x, "하루짜리 근무 (앞뒤가 휴무)"))
        elif not work and p1.is_work and nxt.is_work:
            out.append(Violation(SOFT, "ISOLATED_SHIFT", n.id, d, x, "하루짜리 휴무 (앞뒤가 근무)"))
        elif work and p1 != x and nxt != x and (p1.is_work or nxt.is_work):
            out.append(Violation(SOFT, "SHIFT_BLOCK", n.id, d, x, f"{x} 근무가 하루만 (같은 근무 2일 이상 권장)"))
    return out


def _weekly_rest(r: Roster, n, days: list[date]) -> list[Violation]:
    """월~일 한 주 안에 연속 휴무 2일. 그 달 안의 온전한 주, 7일이 모두 정해진 경우만 본다"""
    out = []
    for monday in (d for d in days if d.weekday() == 0 and d + timedelta(days=6) <= days[-1]):
        week = [monday + timedelta(days=i) for i in range(7)]
        xs = [r.cell(n.id, d) for d in week]
        if not all(n.affiliated(d) for d in week) or any(x is None for x in xs):
            continue
        if not any(a in OFFISH and b in OFFISH for a, b in zip(xs, xs[1:])):
            out.append(Violation(SOFT, "WEEKLY_REST", n.id, monday, None, f"{monday:%m/%d} 주 연속 휴무 2일 없음"))
    return out


def coverage(r: Roster, d: date) -> dict[Duty, int]:
    """SCH-05. 간호사 필요 인원에는 간호조무사를 포함하지 않는다."""
    c: Counter[Duty] = Counter()
    for n in r.nurses:
        x = r.cell(n.id, d)
        if n.staff_type == StaffType.NURSE and x is not None and n.affiliated(d):
            c[x] += 1
    return dict(c)


def coverage_matches(r: Roster, counts: dict[date, dict[Duty, int]]) -> bool:
    return all(by_shift.get(duty, 0) == r.required(duty, day)
               for day, by_shift in counts.items() for duty in (Duty.D, Duty.E, Duty.N))


def has_hard(vs: list[Violation]) -> bool:
    return any(v.severity == HARD for v in vs)
