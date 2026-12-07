"""
GEN-01 대체 생성기 (CP-SAT이 시간 안에 해를 못 찾을 때). 날짜 순 그리디 편성. 입력 셀(연차 AL, GEN-05 고정 셀)은 그대로 두고 빈 칸만 채운다.
월 OFF 목표에서 계산한 개인별 근무 목표를 우선해 OFF가 일부 간호사에게 몰리지 않게 한다.
희망 오프는 후순위, 희망 근무는 해당 듀티에 우선 배정(소프트). 이전 달 말 근무(Roster.before)를 이어서 센다.
휴직(ON_LEAVE) 간호사는 배정하지 않는다(O).
"""
from datetime import date, timedelta

from app.domain.model import NIGHT_ONLY_MAX_NIGHTS, Cells, Duty, DutyRole, NurseInfo, NurseStatus, Roster, StaffType
from app.domain.rule_engine import can_assign
from app.domain.validator import coverage, off_target


def generate(r: Roster) -> Cells:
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
        if d.weekday() < 5 and d not in r.holidays:
            remaining_day = r.required(Duty.D, d) - coverage(cur, d).get(Duty.D, 0)
            weekday = sorted((n for n in r.nurses if n.staff_type == StaffType.NURSE and n.affiliated(d)
                              and n.weekday_only and n.status != NurseStatus.ON_LEAVE and d not in cells[n.id]),
                             key=lambda n: worked[n.id] - work_goal[n.id])
            for n in weekday:
                if remaining_day <= 0:
                    break
                if not can_assign(cur, n, Duty.D, d):
                    continue
                cells[n.id][d] = Duty.D
                worked[n.id] += 1
                remaining_day -= 1
        for duty in (Duty.N, Duty.E, Duty.D):
            need = r.required(duty, d) - coverage(cur, d).get(duty, 0)
            if need <= 0:
                continue
            candidates = [n for n in r.nurses
                          if n.staff_type == StaffType.NURSE and n.affiliated(d)
                          and not n.weekday_only and n.status != NurseStatus.ON_LEAVE and cells[n.id].get(d) is None
                          and (duty != Duty.N or n.duty_role != DutyRole.NIGHT_ONLY or nights[n.id] < NIGHT_ONLY_MAX_NIGHTS)]
            candidates.sort(key=lambda n: (
                # 야간 기회를 고르게 배분하려고 누적 야간 횟수(2회 단위)를 먼저 비교한다.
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
