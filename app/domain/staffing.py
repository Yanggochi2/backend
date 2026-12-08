"""
가용 인력에 맞는 듀티별 하루 인원(D/E/N) 추천.
필요 인원이 인력보다 적으면 남는 근무일을 연차로 메우게 되고, 많으면 O를 못 쓴다. 공급(근무 가능 일수)에 맞춘다
- 공급 = 교대 간호사별 (소속 일수 - O 목표 - 연차·교육 칸) 합. 수간호사·차지(평일 D 고정)·간호조무사·휴직자는 뺀다
- 하루 인원 T = 공급 // 일수. 추천은 병동 설정을 검토하는 데 쓰며 자동 생성에는 지정 정원을 적용한다.
- 나누기는 D ≥ E ≥ N. N이 가장 힘든 근무라 가장 적게 두고, 야간 가능 인원·월 야간 상한을 넘지 않게 자른다
"""
from datetime import date
from math import ceil

from app.domain.model import Duty, NurseInfo, NurseStatus, Roster, StaffType
from app.domain.validator import coverage, off_target


def recommend(r: Roster, *, keep_fixed_offs: bool = False) -> dict:
    days = r.days()
    supply = night_cap = 0
    for n in r.nurses:
        if n.staff_type != StaffType.NURSE or n.status == NurseStatus.ON_LEAVE or n.weekday_only:
            continue
        mine = [d for d in days if n.affiliated(d)]
        fixed = sum(r.cell(n.id, d) in (Duty.AL, Duty.ED) for d in mine)
        work = max(0, len(mine) - off_target(r, n) - fixed)
        supply += work
        if n.status != NurseStatus.PREGNANT:
            night_cap += min(work, r.rules.parameter("MAX_MONTHLY_NIGHTS", "max"))
    total = supply // len(days)
    night = min(total // 3, night_cap // len(days))
    evening = (total - night) // 2
    rec = {"D": total - night - evening, "E": evening, "N": night}
    current = {x.value: r.rules.required(x) for x in (Duty.D, Duty.E, Duty.N)}
    # 수요는 교대 간호사 몫만: 커버리지는 평일 D 고정 인원도 D로 세므로 그날 그만큼 D 필요 인원에서 뺀다
    fixed_d = [n for n in r.nurses
               if n.staff_type == StaffType.NURSE and n.status != NurseStatus.ON_LEAVE and n.weekday_only]
    demand = 0
    weekday_staffing = {}
    for d in days:
        weekday_staffing[d] = sum(n.affiliated(d) and r.cell(n.id, d) in (None, Duty.D) for n in fixed_d
                                  if d.weekday() < 5 and d not in r.holidays)
        demand += sum(r.required(x, d) for x in (Duty.D, Duty.E, Duty.N)) - min(r.required(Duty.D, d), weekday_staffing[d])
    # 여성 수간호사·차지는 +1 OFF를 평일 하루에 쓰므로(11/30) 그만큼 평일 D를 덜 선다 → 교대 간호사 몫이 는다
    for n in fixed_d:
        mine = [d for d in days if n.affiliated(d)]
        rest = sum(d.weekday() >= 5 or d in r.holidays for d in mine)
        taken = sum(r.cell(n.id, d) == Duty.O for d in mine if d.weekday() < 5 and d not in r.holidays)
        demand += max(0, off_target(r, n) - rest - taken)
    surplus = supply - demand
    recommended, remaining, daily = current, 0, []
    if surplus > 0:
        headroom = _day_headroom(r, keep_fixed_offs)
        recommended = _surplus_recommendation(r, current, surplus, headroom)
        remaining, daily = _remaining_surplus(r, recommended, surplus, weekday_staffing, headroom)
    return {"recommended": rec, "current": current, "supply": supply, "demand": demand, "nightCapacity": night_cap,
            "surplus": surplus, "surplusRecommended": recommended, "surplusAfterRecommendation": remaining,
            "dailyStaffingRecommended": daily}


def _remaining_surplus(r: Roster, recommended: dict, surplus: int,
                       weekday_staffing: dict[date, int], headroom: dict[date, int]) -> tuple[int, list[dict]]:
    """기본 정원 조정 후 남는 근무일과 추가 D를 검토할 날짜를 계산한다."""
    affected = (Duty.D, Duty.E)
    quotas = {d: {x: r.daily_staffing.get(d, {}).get(x, recommended[x]) for x in affected} for d in r.days()}
    added = sum(quotas[d][Duty.E] - r.required(Duty.E, d)
                + max(0, quotas[d][Duty.D] - weekday_staffing[d])
                - max(0, r.required(Duty.D, d) - weekday_staffing[d]) for d in quotas)
    remaining = max(0, surplus - added)
    possible = []
    for d, quota in quotas.items():
        if Duty.D in r.daily_staffing.get(d, {}) or quota[Duty.D] < weekday_staffing[d]:
            continue
        room = headroom[d] - sum(quota[x] - r.required(x, d) for x in affected)
        if room > 0:
            possible.append((-room, d))
    dates = sorted(d for _, d in sorted(possible)[:remaining])
    return remaining, [{"date": d.isoformat(), "D": quotas[d][Duty.D] + 1} for d in dates]


def _day_headroom(r: Roster, keep_fixed_offs: bool) -> dict[date, int]:
    """하루에 D/E로 더 배정할 수 있는 인원의 상한."""
    blocked = (Duty.AL, Duty.ED, Duty.O) if keep_fixed_offs else (Duty.AL, Duty.ED)
    result = {}
    for d in r.days():
        present = [n for n in r.nurses if n.staff_type == StaffType.NURSE and n.affiliated(d)
                   and n.status != NurseStatus.ON_LEAVE and r.cell(n.id, d) not in blocked
                   and (not n.weekday_only or (d.weekday() < 5 and d not in r.holidays))]
        day_evening = r.required(Duty.D, d) + r.required(Duty.E, d)
        result[d] = len(present) - day_evening - r.required(Duty.N, d)
    return result


def _surplus_recommendation(r: Roster, current: dict, surplus: int, headroom: dict[date, int]) -> dict:
    """D/E 비율에 맞춰 기본 정원을 늘리고 기존 날짜별 정원과 N은 유지한다."""
    recommended = dict(current)
    days_by_shift = {duty: [day for day in headroom if duty not in r.daily_staffing.get(day, {})]
                     for duty in ("D", "E") if current[duty] > 0}
    room = dict(headroom)
    while True:
        adjustable = [duty for duty, days in days_by_shift.items()
                      if days and len(days) <= surplus and all(room[day] > 0 for day in days)]
        if not adjustable:
            return recommended
        duty = min(adjustable, key=lambda x: (recommended[x] + 1) / current[x])
        recommended[duty] += 1
        surplus -= len(days_by_shift[duty])
        for day in days_by_shift[duty]:
            room[day] -= 1


def shortage(r: Roster) -> dict | None:
    """
    지금 인원으로 하루 필요 인원(D/E/N)을 한 달 내내 채울 수 없으면 부족분, 넉넉하면 None.
    nursesNeeded: 모자란 근무일을 교대 간호사 한 명의 한 달 근무일(일수 - O 목표)로 나눠 올림한 추가 인원
    """
    rec = recommend(r)
    if rec["surplus"] >= 0:
        return None
    short = -rec["surplus"]
    return {**rec, "shortDays": short, "nursesNeeded": ceil(short / max(1, len(r.days()) - r.off_target))}


def unavoidable_excess_offs(r: Roster) -> int:
    """정원을 다 채워도 월 O 한도를 지킬 수 없는 근무 슬롯 수의 하한."""
    days = r.days()
    minimum_work = 0
    for nurse in r.nurses:
        if nurse.staff_type != StaffType.NURSE or nurse.status == NurseStatus.ON_LEAVE:
            continue
        affiliated = [day for day in days if nurse.affiliated(day)]
        other_leave = sum(r.cell(nurse.id, day) in (Duty.AL, Duty.ED) for day in affiliated)
        minimum_work += max(0, len(affiliated) - off_target(r, nurse) - other_leave)
    shifts = sum(r.required(duty, day) for day in days for duty in (Duty.D, Duty.E, Duty.N))
    return max(0, minimum_work - shifts)


def night_opportunities(r: Roster, nurse: NurseInfo, days: list[date]) -> int:
    """소속 기간 안에서 고정 근무와 충돌하지 않는 야간 후보 일수."""
    if (nurse.staff_type != StaffType.NURSE or nurse.weekday_only
            or nurse.status in (NurseStatus.ON_LEAVE, NurseStatus.PREGNANT)):
        return 0
    return sum(nurse.affiliated(day) and r.cell(nurse.id, day) in (None, Duty.N) for day in days)


def night_shortage(r: Roster) -> dict | None:
    """고정 근무와 월 상한을 기준으로 야간 배정 가능량의 상한을 구한다."""
    if not r.rules.enabled("COVERAGE"):
        return None
    days = r.days()
    required = sum(r.required(Duty.N, day) for day in days)
    if not required:
        return None
    capped = r.rules.enabled("MAX_MONTHLY_NIGHTS")
    ordinary_limit = r.rules.parameter("MAX_MONTHLY_NIGHTS", "max")
    capacity = 0
    for nurse in r.nurses:
        possible = night_opportunities(r, nurse, days)
        if not possible:
            continue
        # 이미 고정된 N은 상한을 넘었어도 지킬 수밖에 있으므로 그 배정만큼은 포함한다.
        fixed = sum(nurse.affiliated(day) and r.cell(nurse.id, day) == Duty.N for day in days)
        capacity += min(possible, max(ordinary_limit, fixed)) if capped else possible
    if capacity < required:
        return {"requiredNights": required, "availableNights": capacity, "missingNights": required - capacity}
    return None


def fixed_excess(r: Roster) -> list[dict]:
    """생성 입력에 남은 고정 근무만으로 날짜별 정원을 넘는 칸을 찾는다."""
    excess = []
    for day in r.days():
        actual = coverage(r, day)
        for duty in (Duty.D, Duty.E, Duty.N):
            count, required = actual.get(duty, 0), r.required(duty, day)
            if count > required:
                excess.append({"date": day.isoformat(), "dutyCode": duty, "assignedCount": count,
                               "requiredCount": required})
    return excess


if __name__ == "__main__":
    from datetime import date

    from app.domain.model import NurseInfo, Preset, Rules

    def roster(k, d=4, e=4, n=4, status=NurseStatus.ACTIVE):
        nurses = [NurseInfo(i, f"n{i}", DutyRole.GENERAL, status, date(2025, 1, 1)) for i in range(k)]
        return Roster(date(2026, 11, 1), nurses, {}, Rules.preset(Preset.STANDARD, d, e, n), 10)

    # 22명 × (30 - 10) = 440일 → 하루 14명: N 4, E 5, D 5
    out = recommend(roster(22))
    assert out["recommended"] == {"D": 5, "E": 5, "N": 4} and out["surplus"] == 440 - 12 * 30, out
    # 연차 칸은 공급에서 빠진다
    r = roster(22)
    r = r.with_cells({0: {date(2026, 11, d): Duty.AL for d in range(1, 21)}})
    assert recommend(r)["supply"] == 420
    # 여성 차지는 2026-11 평일 21일 중 추가 OFF 1일을 제외한 20일에 D를 선다.
    r = roster(22)
    r = Roster(r.month, r.nurses + [NurseInfo(99, "c", DutyRole.CHARGE, NurseStatus.ACTIVE, date(2025, 1, 1))],
               {}, r.rules, 10)
    out = recommend(r)
    assert out["supply"] == 440 and out["demand"] == 12 * 30 - 20, out
    # 임신 간호사만 있으면 N 0
    assert recommend(roster(6, status=NurseStatus.PREGNANT))["recommended"]["N"] == 0
    # 수요 12×30=360일. 18명×20일=360이면 딱 맞아 통과, 17명은 340일이라 20일 부족 → 1명 더 필요
    assert shortage(roster(22)) is None and shortage(roster(18)) is None
    out = shortage(roster(17))
    assert out["shortDays"] == 20 and out["nursesNeeded"] == 1, out
    print("ok")
