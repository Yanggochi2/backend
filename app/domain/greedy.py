"""
GEN-01 대체 생성기 (CP-SAT이 시간 안에 해를 못 찾을 때). 날짜 순 그리디 편성. 입력 셀(연차 AL, GEN-05 고정 셀)은 그대로 두고 빈 칸만 채운다.
월 OFF 목표에서 계산한 개인별 근무 목표를 우선해 OFF가 일부 간호사에게 몰리지 않게 한다.
희망 오프는 후순위, 희망 근무는 해당 듀티에 우선 배정(소프트). 이전 달 말 근무(Roster.before)를 이어서 센다.
휴직(ON_LEAVE) 간호사는 배정하지 않는다(O).
"""
from datetime import date, timedelta

from app.domain.model import Cells, Duty, DutyRole, NurseInfo, NurseStatus, Roster, StaffType
from app.domain.rule_engine import can_assign
from app.domain.validator import coverage, off_target


def generate(r: Roster) -> Cells:
    cells: Cells = {n.id: dict(r.cells.get(n.id, {})) for n in r.nurses}
    cur = r.with_cells(cells)
    days = r.days()
    worked = {n.id: sum(1 for duty in cells[n.id].values() if duty.is_work) for n in r.nurses}
    work_goal = {
        n.id: max(0, sum(n.affiliated(d) for d in days) - off_target(r, n))  # 성별·이월·소속 기간 반영
        for n in r.nurses
    }

    for d in r.days():
        for n in r.nurses:
            # ponytail: 대체 생성기는 수간호사·차지에게 평일 +1 OFF를 주지 않는다 (OFF 부족 경고로 남음). 필요하면 첫 평일을 O로
            if n.affiliated(d) and n.weekday_only and n.status != NurseStatus.ON_LEAVE and d not in cells[n.id]:
                cells[n.id][d] = Duty.O if d.weekday() >= 5 or d in r.holidays else Duty.D
                worked[n.id] += cells[n.id][d].is_work
        for duty in (Duty.N, Duty.E, Duty.D):
            need = r.rules.required(duty) - coverage(cur, d).get(duty, 0)
            candidates = [n for n in r.nurses
                          if n.staff_type == StaffType.NURSE and n.affiliated(d)
                          and n.status != NurseStatus.ON_LEAVE and cells[n.id].get(d) is None]
            candidates.sort(key=lambda n: (
                duty == Duty.N and n.duty_role == DutyRole.NEW,   # 신입은 N에 마지막
                worked[n.id] >= work_goal[n.id],                  # OFF 목표를 이미 채운 사람은 후순위
                r.rules.enabled("WISH_OFF_IGNORED") and d in r.wish_offs.get(n.id, set()),  # 희망 오프 후순위
                r.rules.enabled("WISH_DUTY_IGNORED") and r.wish_duty(n.id, d) != duty,  # 희망 근무 우선
                -(work_goal[n.id] - worked[n.id]),                # 목표 대비 근무 부족이 큰 사람 우선
                worked[n.id],                                     # 근무 적은 사람 우선
            ))
            # 나이트 사이 휴무가 하루뿐인 N·휴무·N(NIGHT_GAP, SOFT)은 먼저 피하고, 그래도 인원이 모자라면 허용한다
            avoid_gap = duty == Duty.N and r.rules.enabled("NIGHT_GAP")
            for allow_gap in ((False, True) if avoid_gap else (True,)):
                for n in candidates:
                    if need <= 0:
                        break
                    if cells[n.id].get(d) is not None or not can_assign(cur, n, duty, d):
                        continue
                    if not allow_gap and _night_gap(cur, n, d):
                        continue
                    cells[n.id][d] = duty
                    need -= 1
                    worked[n.id] += 1
        for n in r.nurses:
            if n.affiliated(d):
                cells[n.id].setdefault(d, Duty.O)
    return cells


def _night_gap(r: Roster, n: NurseInfo, d: date) -> bool:
    """d에 N을 넣으면 앞이나 뒤로 N·휴무 하루·N이 되는지 (NIGHT_GAP)"""
    one = timedelta(days=1)

    def rest(v):
        return v is not None and not v.is_work

    return ((rest(r.cell(n.id, d - one)) and r.cell(n.id, d - 2 * one) == Duty.N)
            or (rest(r.cell(n.id, d + one)) and r.cell(n.id, d + 2 * one) == Duty.N))
