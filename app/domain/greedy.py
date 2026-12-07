"""
GEN-01 대체 생성기 (CP-SAT이 시간 안에 해를 못 찾을 때). 날짜 순 그리디 편성. 입력 셀(연차 AL, GEN-05 고정 셀)은 그대로 두고 빈 칸만 채운다.
월 OFF 목표에서 계산한 개인별 근무 목표를 우선해 OFF가 일부 간호사에게 몰리지 않게 한다.
희망 오프는 후순위, 희망 근무는 해당 듀티에 우선 배정(소프트). 이전 달 말 근무(Roster.before)를 이어서 센다.
휴직(ON_LEAVE) 간호사는 배정하지 않는다(O).
"""
from datetime import date, timedelta

from app.domain import staffing
from app.domain.model import Cells, Duty, DutyRole, NurseInfo, NurseStatus, Roster, StaffType
from app.domain.rule_engine import can_assign
from app.domain.validator import coverage, off_target


def generate(r: Roster) -> Cells:
    goals = staffing.targets(r) if r.rules.enabled("COVERAGE") else {}
    if not any(goals[d][x] > r.required(x, d) for d in goals for x in (Duty.D, Duty.E)):
        return _allocate(r, {})
    planned = r.with_cells(_allocate(r, goals))
    shortages = _minimum_shortfalls(planned)
    if not shortages:
        return planned.cells

    # 추가 배정이 뒷날의 휴식·연속 근무에 영향을 주어 최소 인원을 깎는 경우도 막는다.
    minimum = r.with_cells(_allocate(r, {}))
    baseline = _minimum_shortfalls(minimum)
    if any(count > baseline.get(key, 0) for key, count in shortages.items()):
        _fill_surplus_shifts(r, minimum, goals)
        return minimum.cells
    return planned.cells


def _allocate(r: Roster, goals: dict[date, dict[Duty, int]]) -> Cells:
    cells: Cells = {n.id: dict(r.cells.get(n.id, {})) for n in r.nurses}
    cur = r.with_cells(cells)
    days = r.days()
    worked = {n.id: sum(1 for duty in cells[n.id].values() if duty.is_work) for n in r.nurses}
    nights = {n.id: sum(1 for duty in cells[n.id].values() if duty == Duty.N) for n in r.nurses}
    work_goal = {
        n.id: max(0, sum(n.affiliated(d) for d in days) - off_target(r, n))  # 성별·이월·소속 기간 반영
        for n in r.nurses
    }

    for d in days:
        for n in r.nurses:
            # ponytail: 대체 생성기는 수간호사·차지에게 평일 +1 OFF를 주지 않는다 (OFF 부족 경고로 남음). 필요하면 첫 평일을 O로
            if n.affiliated(d) and n.weekday_only and n.status != NurseStatus.ON_LEAVE and d not in cells[n.id]:
                cells[n.id][d] = Duty.O if d.weekday() >= 5 or d in r.holidays else Duty.D
                worked[n.id] += cells[n.id][d].is_work
        minimum = [(duty, r.required(duty, d)) for duty in (Duty.N, Duty.E, Duty.D)]
        extra = [(duty, target) for duty, target in goals.get(d, {}).items() if target > r.required(duty, d)]
        for duty, target in minimum + extra:
            need = target - coverage(cur, d).get(duty, 0)
            if need <= 0:
                continue
            candidates = [n for n in r.nurses
                          if n.staff_type == StaffType.NURSE and n.affiliated(d)
                          and n.status != NurseStatus.ON_LEAVE and cells[n.id].get(d) is None]
            candidates.sort(key=lambda n: (
                # 나이트는 나이트를 적게 받은 사람부터(2개 단위, 같으면 어제 N을 잇는다) (OFF 목표보다 먼저 본다: 적정 인원까지 채우면 일부가 데이·이브닝만 받는다)
                nights[n.id] // 2 if duty == Duty.N else 0,
                worked[n.id] >= work_goal[n.id],                  # OFF 목표를 이미 채운 사람은 후순위
                # 나이트 순서는 _night_order (12/1 시연: 신입을 맨 뒤로 미루면 신입만 나이트가 거의 없다).
                # 신입 혼자 나이트는 can_assign(NEW_NIGHT_ALONE)이 막는다
                _night_order(cur, n, d, nights[n.id]) if duty == Duty.N else (False, 0),
                r.rules.enabled("WISH_OFF_IGNORED") and d in r.wish_offs.get(n.id, set()),  # 희망 오프 후순위
                r.rules.enabled("WISH_DUTY_IGNORED") and r.wish_duty(n.id, d) != duty,  # 희망 근무 우선
                -(work_goal[n.id] - worked[n.id]),                # 목표 대비 근무 부족이 큰 사람 우선
                worked[n.id],                                     # 근무 적은 사람 우선
            ))
            # 나이트 사이 휴무가 하루뿐인 N·휴무·N(NIGHT_GAP, SOFT)은 먼저 피하고, 그래도 인원이 모자라면 허용한다
            avoid_gap = duty == Duty.N and r.rules.enabled("NIGHT_GAP")
            for allow_gap in ((False, True) if avoid_gap else (True,)):
                ordered = _night_support_first(cur, candidates, d, allow_gap) if duty == Duty.N and need > 0 else candidates
                for n in ordered:
                    if need <= 0:
                        break
                    if cells[n.id].get(d) is not None or not can_assign(cur, n, duty, d):
                        continue
                    if not allow_gap and _night_gap(cur, n, d):
                        continue
                    cells[n.id][d] = duty
                    need -= 1
                    worked[n.id] += 1
                    nights[n.id] += duty == Duty.N
        for n in r.nurses:
            if n.affiliated(d):
                cells[n.id].setdefault(d, Duty.O)
    return cells


def _minimum_shortfalls(r: Roster) -> dict[tuple[date, Duty], int]:
    shortages = {}
    for d in r.days():
        actual = coverage(r, d)
        for duty in (Duty.D, Duty.E, Duty.N):
            if (missing := r.required(duty, d) - actual.get(duty, 0)) > 0:
                shortages[d, duty] = missing
    return shortages


def _fill_surplus_shifts(r: Roster, assigned: Roster, goals: dict[date, dict[Duty, int]]) -> None:
    """한 달 최소 배정을 마친 후 생성된 OFF만 바꿔 적정 인원을 보충한다."""
    days = r.days()
    _, maximum_off_cut = staffing.off_cut(r)
    candidates = [n for n in r.nurses if n.staff_type == StaffType.NURSE and not n.weekday_only
                  and n.status != NurseStatus.ON_LEAVE and n.duty_role != DutyRole.NIGHT_ONLY]
    spare = {n.id: sum(assigned.cell(n.id, d) == Duty.O for d in days if n.affiliated(d))
             - max(0, off_target(r, n) - maximum_off_cut) for n in candidates}
    for d in days:
        actual = coverage(assigned, d)
        if any(actual.get(x, 0) < r.required(x, d) for x in (Duty.D, Duty.E, Duty.N)):
            continue
        for duty in (Duty.E, Duty.D):
            need = goals[d][duty] - actual.get(duty, 0)
            if need <= 0:
                continue
            eligible = [n for n in candidates if spare[n.id] > 0 and n.affiliated(d)
                        and r.cell(n.id, d) is None and assigned.cell(n.id, d) == Duty.O]
            eligible.sort(key=lambda n: (r.rules.enabled("WISH_OFF_IGNORED") and d in r.wish_offs.get(n.id, set()),
                                         r.rules.enabled("WISH_DUTY_IGNORED") and r.wish_duty(n.id, d) != duty,
                                         -spare[n.id]))
            for n in eligible:
                if can_assign(assigned, n, duty, d):
                    assigned.cells[n.id][d] = duty
                    spare[n.id] -= 1
                    need -= 1
                    if need == 0:
                        break


def _night_support_first(r: Roster, candidates: list[NurseInfo], d: date, allow_gap: bool) -> list[NurseInfo]:
    if not r.rules.enabled("NEW_NIGHT_ALONE"):
        return candidates
    existing = sum(n.staff_type == StaffType.NURSE and n.duty_role != DutyRole.NEW and n.affiliated(d)
                   and r.cell(n.id, d) == Duty.N for n in r.nurses)
    needed = r.rules.parameter("NEW_NIGHT_ALONE", "minExperienced") - existing
    if needed <= 0:
        return candidates
    # 실제로 배정할 수 있는 경력자를 먼저 세워야 신입을 건너뛰지 않는다.
    support = []
    for nurse in candidates:
        if (nurse.duty_role != DutyRole.NEW and r.cell(nurse.id, d) is None
                and (allow_gap or not _night_gap(r, nurse, d)) and can_assign(r, nurse, Duty.N, d)):
            support.append(nurse)
            if len(support) == needed:
                break
    return support + [n for n in candidates if n not in support]


def _night_gap(r: Roster, n: NurseInfo, d: date) -> bool:
    """d에 N을 넣으면 앞이나 뒤로 N·휴무 하루·N이 되는지 (NIGHT_GAP)"""
    one = timedelta(days=1)

    def rest(v):
        return v is not None and not v.is_work

    return ((rest(r.cell(n.id, d - one)) and r.cell(n.id, d - 2 * one) == Duty.N)
            or (rest(r.cell(n.id, d + one)) and r.cell(n.id, d + 2 * one) == Duty.N))


def _night_order(r: Roster, n: NurseInfo, d: date, nights: int) -> tuple:
    """나이트 후보 순서: 어제 나이트였던 사람(2~3일 묶음 잇기) → 지금까지 나이트를 적게 받은 사람.
    '어제 쉰 사람'을 더 따지면 데이 연속 근무 사이에 끼는 나이트(PING_PONG)는 조금 줄지만 신입 등 일부가 다시
    나이트를 거의 못 받는다 (12/1 시연). 대체 생성기라 고르게 나누는 쪽을 택했다"""
    return r.cell(n.id, d - timedelta(days=1)) != Duty.N, nights
