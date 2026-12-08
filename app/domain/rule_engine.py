"""생성 후보와 저장된 근무표가 공유하는 배정 규칙."""
from datetime import date, timedelta

from app.domain.model import Duty, DutyRole, NurseInfo, NurseStatus, Roster, StaffType, Violation


REVERSE = ((Duty.E, Duty.D), (Duty.N, Duty.D), (Duty.N, Duty.E))
SHIFT_STREAK_LIMITS = {"MAX_CONSECUTIVE_DAYS": Duty.D, "MAX_CONSECUTIVE_EVENINGS": Duty.E,
                       "MAX_CONSECUTIVE_NIGHTS": Duty.N}


def assignment_violations(r: Roster, n: NurseInfo, d: date, *, for_generation: bool = False) -> list[Violation]:
    rules, x, out = r.rules, r.cell(n.id, d), []

    def add(code, message):
        if rules.enabled(code):
            out.append(Violation(rules.severity_for(code), code, n.id, d, x, message))

    if (n.weekday_only and n.status != NurseStatus.ON_LEAVE and n.affiliated(d)
            and x is not None and x not in (Duty.AL, Duty.ED)):
        # 평일은 D 또는 O(여성의 +1 OFF). 평일 O 개수는 OFF_TARGET이 본다
        allowed = (Duty.O,) if d.weekday() >= 5 or d in r.holidays else (Duty.D, Duty.O)
        if x not in allowed:
            add("WEEKDAY_DAY_ONLY", "수간호사·차지는 평일 D, 주말·공휴일 O 근무입니다")
    if x is not None and not n.affiliated(d):
        add("OUT_OF_AFFILIATION", f"{n.name} 소속 기간 밖 배정")
    if n.duty_role == DutyRole.CHARGE and x and x.is_work and x not in rules.parameter("CHARGE_DAY_ONLY", "allowedDuties"):
        add("CHARGE_DAY_ONLY", "차지 허용 근무 위반")
    if n.status == NurseStatus.PREGNANT and x == Duty.N:
        add("PREGNANT_NIGHT", "임신 상태 N 배정 불가")
    for code, duty in (*SHIFT_STREAK_LIMITS.items(), ("MAX_CONSECUTIVE_WORK", None)):
        if x is None or not x.is_work or (duty is not None and x != duty):
            continue
        if duty == Duty.D and n.weekday_only:
            continue
        count, previous = 1, d - timedelta(days=1)
        # 최대 파라미터는 31. 위반 판정에 필요한 직전 31일까지 확인한다.
        while count <= 31 and (prior := r.cell(n.id, previous)) is not None and prior.is_work and (duty is None or prior == duty):
            count += 1
            previous -= timedelta(days=1)
        limit = rules.parameter(code, "max")
        if count > limit:
            label = {Duty.D: "데이", Duty.E: "이브닝", Duty.N: "야간"}.get(duty, "근무")
            add(code, f"연속 {label} {count}일 (최대 {limit})")
    one = timedelta(days=1)
    k = rules.parameter("NIGHT_REST", "nights")
    p = [r.cell(n.id, d - i * one) for i in range(1, max(k, 3) + 2)]  # p[0] = 전날
    p1, p2, p3 = p[0], p[1], p[2]
    if (p1, Duty.D if x == Duty.ED else x) in REVERSE:
        add("NIGHT_TO_DAY", f"역순환 {p1}→{x} (교대 간 휴식 확인 필요)")
    # 야간 k일(기본 3) 연속 후 다음 날은 OFF (11/30: 2일 → 1일). 지난달 말 나이트와 이어서 센다
    if x is not None and x.is_work and all(v == Duty.N for v in p[:k]):
        add("NIGHT_REST", f"야간 {k}일 연속 후 다음 날 OFF 필요")
    if x is not None and x.is_work:
        after_block = x != Duty.N and p1 == p2 == Duty.N
        # 생성 중 미래 고정 근무 앞의 빈 칸 하나만으로는 회복 휴무를 확보할 수 없다.
        rest_or_blank = p1 in (Duty.O, Duty.AL) or (for_generation and p1 is None)
        after_one_rest = rest_or_blank and p2 == p3 == Duty.N
        if after_block or after_one_rest:
            add("NIGHT_RECOVERY", "야간을 이틀 이상 연속한 뒤 휴무 이틀이 필요합니다")
    # 나이트 사이 휴무가 하루뿐 (12/1 시연: N N N O N N N). 이틀 이상 쉬고 다시 나이트
    if x == Duty.N and rest_or_blank and p2 == Duty.N:
        add("NIGHT_GAP", "나이트 사이 휴무가 하루뿐 (이틀 이상 쉬고 다시 나이트)")
    # 퐁당퐁당: 매일 다른 근무(D E N) 또는 근무·휴무 4일 교대(W O W O)
    if x is not None and p1 is not None and p2 is not None:
        if x.is_work and p1.is_work and p2.is_work and p2 != p1 != x:
            add("PING_PONG", f"매일 다른 근무 {p2}→{p1}→{x}")
        if p3 is not None and p3.is_work != p2.is_work != p1.is_work != x.is_work:
            add("PING_PONG", f"근무·휴무 교대 {p3} {p2} {p1} {x}")
    if x == Duty.N:
        # 한 번의 연속 근무 안에 D와 N이 함께 있으면 위반 (DDEEN, DDNN 등)
        run, previous = [], d - one
        while len(run) < 31 and (v := r.cell(n.id, previous)) is not None and v.is_work:
            run.append(v)
            previous -= one
        if Duty.D in run:
            add("PING_PONG", f"연속 근무 안에 D와 N이 섞임 ({''.join(reversed(run))}{x})")
    if n.duty_role == DutyRole.NEW and x == Duty.N:
        support = sum(other.staff_type == StaffType.NURSE and other.duty_role != DutyRole.NEW
                      and other.affiliated(d) and r.cell(other.id, d) == Duty.N
                      for other in r.nurses)
        if support < rules.parameter("NEW_NIGHT_ALONE", "minExperienced"):
            add("NEW_NIGHT_ALONE", "신입 N 지원 인원 부족")
    return out


def can_assign(r: Roster, n: NurseInfo, duty: Duty, d: date) -> bool:
    """고정된 미래 셀·월 경계를 포함해 새 하드 위반과 회복 부족을 막는다."""
    candidate = r.with_cells({**r.cells, n.id: {**r.cells.get(n.id, {}), d: duty}})
    # 역순환·야간 휴식은 뒤 3일까지 영향을 준다. 연속 규칙은 최대 31일
    days = [day for day in r.days() if d <= day <= d + timedelta(days=31)]

    def protects(code):
        # 기존 수동·고정 배정에는 회복 권고를 보여 주고, 새 자동 배정은 실제로 피한다.
        return code in {"NIGHT_RECOVERY", "MAX_CONSECUTIVE_DAYS", "MAX_CONSECUTIVE_EVENINGS", "NIGHT_GAP"} or r.rules.enforced(code)

    existing = {(v.rule_id, v.date) for day in days for v in assignment_violations(r, n, day, for_generation=True)
                if protects(v.rule_id)}
    return not any(protects(v.rule_id) and (v.rule_id, v.date) not in existing
                   for day in days for v in assignment_violations(candidate, n, day, for_generation=True))
