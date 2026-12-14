"""
GEN-01. OR-Tools CP-SAT으로 근무표를 편성한다. 규칙 기준: docs/client-1026-plan.md
- 입력 셀(연차 AL, GEN-05 고정 셀)은 그대로 두고 빈 칸만 채운다. 휴직자는 O, 소속 기간 밖은 칸이 없다
- HARD로 켜진 규칙은 제약으로, SOFT 규칙과 SOFT로 낮춘 하드 규칙은 감점으로 최적화한다
- 인원 충족(COVERAGE)·신입 단독 야간 금지는 아주 큰 감점으로 둔다. 인원이 부족한 달에도 결과를 내고,
  남은 하드 위반은 검증기가 잡아 해 없음(GEN-04) 흐름으로 간다
- 고정 칸끼리만으로 이미 어긋나는 구간(지난달 말과 이어지는 구간 등)은 제약에서 뺀다. 그 위반은 검증기가 보고한다
"""
import os
import time
from datetime import date, timedelta

from ortools.sat.python import cp_model

from app.domain import greedy, staffing
from app.domain.model import (NIGHT_ONLY_MAX_NIGHTS, SENIOR_ROLES, Cells, Duty, DutyRole, NurseStatus, Roster,
                              Severity, StaffType)
from app.domain.rule_engine import REVERSE
from app.domain.validator import SKILL_TOLERANCE, has_role, off_target

SHIFTS = (Duty.D, Duty.E, Duty.N, Duty.O)
COVERAGE_WEIGHT = 10_000
SHORT_PRIORITY = {Duty.D: 1, Duty.E: 2, Duty.N: 3}  # 인원 부족 감점 배수. 모자라면 D부터 비운다
NEW_ALONE_WEIGHT = 40_000  # 신입 혼자 야간보다 인원 부족(최대 COVERAGE_WEIGHT×3)으로 남기는 편이 낫다
SOFTENED_WEIGHT = 500      # SOFT로 낮춘 하드 규칙
# OFF 개수는 간호사 사이 가장 중요한 공정성 기준이라 하드 규칙 수준(1단계)으로 맞춘다
WEIGHTS = {"NIGHT_GAP": SOFTENED_WEIGHT, "WISH_OFF_IGNORED": 40, "MAX_MONTHLY_NIGHTS": 50, "OFF_TARGET": SOFTENED_WEIGHT, "NIGHT_OFF_DAY": 20,
           "WISH_DUTY_IGNORED": 20, "WEEKLY_REST": 15, "ISOLATED_SHIFT": 10, "SHIFT_BLOCK": 5,
           "PRECEPTOR_MISMATCH": 5, "SKILL_MIX": 5}
SKILL_OUT_WEIGHT = 100  # 근무 평균 숙련도가 허용 범위를 벗어난 정도
FAIRNESS_WEIGHT = 10
NIGHT_FAIRNESS_WEIGHT = 200
SHIFT_SHARE_WEIGHT = {Duty.E: 600, Duty.N: 800}
OFF_EXACT_WEIGHT = 30  # 허용 편차 안에서도 목표에 가깝게
# "되도록 그대로 둘" 칸(prefer)을 바꿀 때 칸당 감점. 소프트 규칙보다 크고 인원 부족(COVERAGE_WEIGHT)보다 작다
KEEP_WEIGHT = 2_000
COMFORT_WEIGHT = 8  # 연속 근무 권장 상한(MAX_CONSECUTIVE_WORK - 1)을 넘을 때 감점 (2단계 소프트)
# 하드 규칙끼리(또는 고정 칸과) 부딪쳐 해가 없을 때, 하드 규칙을 이 감점으로 바꿔 다시 푼다.
# 인원 부족(최대 COVERAGE_WEIGHT×3)·신입 단독 야간(NEW_ALONE_WEIGHT)보다 커서 여전히 하드 규칙을 먼저 지킨다
HARD_PENALTY = 100_000
PROTECTED_RULES = {"NIGHT_TO_DAY", "NIGHT_REST", "PREGNANT_NIGHT", "MAX_CONSECUTIVE_NIGHTS", "MAX_CONSECUTIVE_WORK"}
LOOKBACK_DAYS = 7  # 지난달 말 근무를 이어서 볼 일수 (연속 근무 최대 5일 + 여유)
WORK, REST = "WORK", "REST"
SKIP = object()  # 꺼진 규칙
# 탐색 시간 기본값(초). 테스트는 짧게 둔다
DEFAULT_SECONDS = float(os.getenv("GENERATION_DEFAULT_SECONDS", "30"))


FOUND = (cp_model.OPTIMAL, cp_model.FEASIBLE)


def generate(r: Roster, max_seconds: float | None = None, prefer: Cells | None = None) -> Cells:
    """
    두 단계로 푼다. 1단계(시간의 30%)는 큰 감점을 먼저 줄여 위반과 극단적인 편중이 적은 해를 찾고,
    2단계는 그 해를 시작점으로 소프트 규칙까지 최적화한다. 한 번에 풀면 소프트 감점에 묻혀 하드 위반이 늦게 사라진다.
    하드 규칙끼리(또는 고정 칸과) 부딪쳐 해가 없다고 나오면, 하드 규칙을 HARD_PENALTY 감점으로 바꿔 다시 푼다.
    그래야 부딪친 사람·날만 어긋나고 나머지 간호사의 OFF 개수 등은 그대로 맞는다.
    (예전에는 바로 그리디로 넘어가 한 사람의 충돌로 모든 간호사의 OFF가 11~21개로 벌어졌다)
    """
    total = max_seconds or DEFAULT_SECONDS
    deadline = None
    for soften_hard in (False, True):
        model = _Model(r, soften_hard)
        model.build()
        start = _start(r, model, prefer)
        if deadline is None:
            # 예전과 같이 첫 모델을 만든 뒤부터 시간을 잰다. 다시 푸는 모델은 남은 시간 안에서 푼다
            deadline = time.monotonic() + total
        found = _solve(model, start, deadline, total)
        if found is not None:
            return found
    # 시간 안에 어떤 해도 못 찾으면 그리디 결과를 쓴다
    return greedy.generate(r)


def _start(r: Roster, model: "_Model", prefer: Cells | None) -> Cells:
    """시작점: 달력과 O 목표를 반영한 힌트.
    prefer: 못 박지는 않지만 되도록 그대로 둘 칸. 바꾸면 칸마다 KEEP_WEIGHT 감점하고, 시작점도 그 값으로 둔다.
    prefer가 없으면 모델·시작점은 예전과 똑같다"""
    start = _rotation_hint(r, model.surplus_off)
    if prefer:
        for (nurse_id, d), vs in model.free.items():
            x = prefer.get(nurse_id, {}).get(d)
            if x in vs:
                model.cost.append((KEEP_WEIGHT, vs[x].Not()))
                start.setdefault(nurse_id, {})[d] = x
    return start


def _solve(model: "_Model", start: Cells, deadline: float, total: float) -> Cells | None:
    """두 단계로 풀어 찾은 해. 해가 없다고 증명되거나 시간 안에 못 찾으면 None"""
    model.hint(start)
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 8
    solver.parameters.random_seed = 0
    best = None
    # 고정 휴무가 많으면 정원과 신입 지원 인원을 먼저 맞춘 해를 확보한다.
    # 이때 OFF·교대별 편중을 같이 최적화하면 정원이 모자란 해에서 탐색 시간이 끝날 수 있다.
    first_minimum = COVERAGE_WEIGHT if model.has_fixed_absence else SOFTENED_WEIGHT
    first_share = 0.45 if model.has_fixed_absence else 0.3
    for minimum, limit in ((first_minimum, total * first_share), (0, None)):
        priority_cost = sum(w * e for w, e in model.cost if w >= minimum)
        # 교대에 한 숙련도만 몰린 초기 해는 나중에 바꾸기 어려워, 허용 범위를 벗어나는 팀은 먼저 줄인다.
        skill_cost = SKILL_OUT_WEIGHT * sum(model.skill_outliers) if minimum < COVERAGE_WEIGHT else 0
        model.m.Minimize(priority_cost + skill_cost)
        # 1단계가 일찍 끝나면 남은 시간을 모두 2단계에 쓴다
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        solver.parameters.max_time_in_seconds = min(limit or remaining, remaining)
        status = solver.Solve(model.m)
        if status == cp_model.INFEASIBLE:
            # 2단계도 같은 제약이라 해가 없다. 남은 시간은 하드 규칙을 감점으로 바꾼 모델에 쓴다
            return None
        if status in FOUND:
            best = model.cells(solver)
            model.hint(best)
            if minimum:
                # 2단계가 1단계 결과(하드 규칙과 정원 미달)를 되돌리지 않게 묶는다
                model.m.Add(priority_cost <= solver.Value(priority_cost))
    return best


def _rotation_hint(r: Roster, surplus_off: dict | None = None) -> Cells:
    """기존 셀·주5일제와 O 목표(인력이 남는 달은 남는 OFF 몫 포함)를 반영한 시작점. 최종 편성은 솔버가 결정한다."""
    out: Cells = {}
    for k, n in enumerate(r.nurses):
        row = {}
        eligible = [d for d in r.days() if n.affiliated(d)]
        target = off_target(r, n) + (surplus_off or {}).get(n.id, (0, 0))[0]
        for i, d in enumerate(eligible):
            if r.cell(n.id, d) is not None:
                row[d] = r.cell(n.id, d)
            elif n.status == NurseStatus.ON_LEAVE:
                row[d] = Duty.O
            elif n.weekday_only:
                row[d] = Duty.O if d.weekday() >= 5 or d in r.holidays else Duty.D
            elif (i + k * 3) % len(eligible) < target:
                row[d] = Duty.O
            else:
                row[d] = (Duty.D, Duty.E, Duty.N)[(i // 3 + k) % 3]
        out[n.id] = row
    return out


def _neg(lit):
    return (not lit) if isinstance(lit, bool) else lit.Not()


class _Model:
    def __init__(self, r: Roster, soften_hard: bool = False):
        self.r, self.rules, self.m = r, r.rules, cp_model.CpModel()
        self.soften_hard = soften_hard  # True면 하드 규칙을 제약 대신 HARD_PENALTY 감점으로 둔다 (해가 없을 때)
        self.days = r.days()
        staffing_rec = staffing.recommend(r)
        self.staffing_balance = staffing_rec["surplus"]
        self.surplus_off = self._surplus_off_shares(staffing_rec)
        self.has_fixed_absence = any(duty in (Duty.O, Duty.AL) for row in r.cells.values() for duty in row.values())
        self.weekday_quota_tight = any(
            sum(n.staff_type == StaffType.NURSE and n.affiliated(d)
                and (r.cell(n.id, d) == Duty.D or (n.weekday_only and n.status != NurseStatus.ON_LEAVE
                                                   and r.cell(n.id, d) is None)) for n in r.nurses) > r.required(Duty.D, d)
            for d in self.days if d.weekday() < 5 and d not in r.holidays
        )
        lookback = max(LOOKBACK_DAYS, *(r.rules.parameter(code, key) for code, key in (
            ("MAX_CONSECUTIVE_WORK", "max"), ("MAX_CONSECUTIVE_NIGHTS", "max"), ("NIGHT_REST", "nights"))))
        self.timeline = [self.days[0] - timedelta(days=k) for k in range(lookback, 0, -1)] + self.days
        self.cost: list = []  # (가중치, 선형식)
        self.skill_outliers: list = []
        self.free: dict = {}  # (간호사 id, 날짜) -> {Duty: BoolVar}
        for n in r.nurses:
            for d in self.days:
                if n.affiliated(d) and r.cell(n.id, d) is None and n.status != NurseStatus.ON_LEAVE:
                    vs = {s: self.m.NewBoolVar(f"{n.id}_{d}_{s}") for s in SHIFTS}
                    self.m.AddExactlyOne(vs.values())
                    self.free[n.id, d] = vs

    def _surplus_off_shares(self, rec: dict) -> dict:
        """인력이 남는 달에 교대 간호사마다 목표보다 더 쉬게 될 OFF 몫 (내림, 올림).
        정원을 넘겨 배정하지 않으므로 남는 근무일(surplus)만큼은 누군가 더 쉬어야 한다.
        staffing.recommend의 공급(supply)과 같은 기준으로, 각자 근무 가능 일수에 비례해 나눈다."""
        r, surplus, supply = self.r, rec["surplus"], rec["supply"]
        if surplus <= 0 or supply <= 0:
            return {}
        shares = {}
        for n in r.nurses:
            if n.staff_type != StaffType.NURSE or n.status == NurseStatus.ON_LEAVE or n.weekday_only:
                continue
            mine = [d for d in self.days if n.affiliated(d)]
            fixed = sum(r.cell(n.id, d) in (Duty.AL, Duty.ED) for d in mine)
            work = max(0, len(mine) - off_target(r, n) - fixed)
            low, remainder = divmod(work * surplus, supply)
            shares[n.id] = (low, low + bool(remainder))
        return shares

    # --- 칸 읽기 ---
    def const(self, n, d: date) -> Duty | None:
        """고정된 칸의 값. 휴직자의 빈 칸은 O, 소속 기간 밖·미배정은 None"""
        x = self.r.cell(n.id, d)
        if x is None and d >= self.days[0] and n.affiliated(d) and n.status == NurseStatus.ON_LEAVE:
            return Duty.O
        return x

    def known(self, n, d: date) -> bool:
        return (n.id, d) in self.free or self.const(n, d) is not None

    def lit(self, n, d: date, kind):
        """칸이 kind(D·E·N·O, WORK, REST)인지: 빈 칸이면 BoolVar, 고정 칸이면 bool"""
        vs = self.free.get((n.id, d))
        if vs is not None:
            return vs[Duty.O].Not() if kind == WORK else vs[Duty.O] if kind == REST else vs.get(kind, False)
        x = self.const(n, d)
        work = x is not None and x.is_work
        return work if kind == WORK else not work if kind == REST else x == kind

    def count(self, n, days, kind):
        """days 중 kind인 칸 수 (선형식)"""
        return sum(self.lit(n, d, kind) * 1 for d in days)

    # --- 제약 도구 ---
    def weight(self, code: str, hard_weight=None):
        """꺼짐이면 SKIP, HARD면 hard_weight(None이면 제약), SOFT로 낮춘 하드 규칙은 SOFTENED_WEIGHT.
        soften_hard면 제약(None) 대신 HARD_PENALTY 감점"""
        if not self.rules.enabled(code):
            return SKIP
        mode = self.rules.severity_for(code)
        if code in WEIGHTS:
            w = None if mode == Severity.HARD else WEIGHTS[code]
        else:
            w = hard_weight if mode == Severity.HARD else SOFTENED_WEIGHT
        return HARD_PENALTY if w is None and self.soften_hard and code not in PROTECTED_RULES else w

    def forbid(self, lits, weight):
        """lits가 모두 참인 상황을 막는다(weight None) 또는 감점한다. 고정 칸만으로 정해진 경우는 건너뛴다"""
        if weight is SKIP or any(x is False for x in lits):
            return
        rest = [x for x in lits if x is not True]
        if not rest:
            return
        clause = [x.Not() for x in rest]
        if weight is None:
            self.m.AddBoolOr(clause)
        else:
            p = self.m.NewBoolVar("")
            self.m.AddBoolOr(clause + [p])
            self.cost.append((weight, p))

    def at_least(self, expr, need: int, weight):
        """expr >= need. 모자란 만큼 weight로 감점"""
        if weight is SKIP or need <= 0:
            return
        if weight is None:
            self.m.Add(expr >= need)
            return
        short = self.m.NewIntVar(0, need, "")
        self.m.Add(expr + short >= need)
        self.cost.append((weight, short))

    def at_most(self, expr, limit: int, weight, upper: int):
        if weight is SKIP:
            return
        if weight is None:
            self.m.Add(expr <= limit)
            return
        over = self.m.NewIntVar(0, upper, "")
        self.m.Add(expr - over <= limit)
        self.cost.append((weight, over))

    # --- 모델 ---
    def build(self):
        for n in self.r.nurses:
            self._nurse_hard(n)
            self._nurse_soft(n)
        self._coverage()
        self._fairness()

    def _nurse_hard(self, n):
        rules, t = self.rules, self.timeline
        w = self.weight("NIGHT_TO_DAY")
        if w is not SKIP:
            for a, b in zip(t, t[1:]):
                for x, y in REVERSE:
                    self.forbid([self.lit(n, a, x), self.lit(n, b, y)], w)
        for d in self.days:
            if self.r.cell(n.id, d) == Duty.ED:
                for x in (Duty.E, Duty.N):
                    self.forbid([self.lit(n, d - timedelta(days=1), x)], self.weight("NIGHT_TO_DAY"))
        w = self.weight("MAX_CONSECUTIVE_NIGHTS")
        k = rules.parameter("MAX_CONSECUTIVE_NIGHTS", "max")
        for i in range(len(t) - k):
            self.forbid([self.lit(n, d, Duty.N) for d in t[i:i + k + 1]], w)
        w = self.weight("MAX_CONSECUTIVE_WORK")
        k = rules.parameter("MAX_CONSECUTIVE_WORK", "max")
        for i in range(len(t) - k):
            self.forbid([self.lit(n, d, WORK) for d in t[i:i + k + 1]], w)
        w = self.weight("NIGHT_REST")
        k = rules.parameter("NIGHT_REST", "nights")
        for i in range(k - 1, len(t) - 1):
            nn = [self.lit(n, d, Duty.N) for d in t[i - k + 1:i + 1]]
            self.forbid(nn + [self.lit(n, t[i + 1], WORK)], w)
        if rules.enabled("NIGHT_RECOVERY"):
            for i, (a, b, c) in enumerate(zip(t, t[1:], t[2:])):
                nights = [self.lit(n, a, Duty.N), self.lit(n, b, Duty.N)]
                self.forbid(nights + [self.lit(n, c, WORK), _neg(self.lit(n, c, Duty.N))], None)
                if i + 3 < len(t):
                    next_work = self.lit(n, t[i + 3], WORK)
                    # 야간과 복귀일이 모두 고정이면 중간 휴무 배정을 막지 않는다. 회복 부족은 검증에서 경고한다.
                    if not (all(x is True for x in nights) and next_work is True):
                        self.forbid(nights + [self.lit(n, c, REST), next_work], None)
        # 나이트 사이 휴무가 하루뿐인 N·휴무·N (12/1 시연: N N N O N N N). 검증기는 SOFT 경고지만
        # 자동 생성은 1단계에서 하드 규칙과 함께 맞춘다 (WEIGHTS: SOFTENED_WEIGHT). 병동이 HARD로 바꾸면 제약이 된다
        w = self.weight("NIGHT_GAP")
        for a, b, c in zip(t, t[1:], t[2:]):
            self.forbid([self.lit(n, a, Duty.N), self.lit(n, b, REST), self.lit(n, c, Duty.N)], w)
        w = self.weight("PING_PONG")
        if w is not SKIP:
            # 한 번의 연속 근무 안에 D와 N이 함께 있으면 안 된다 (DDEEN, DDNN 등). 휴무 없이 D 다음 N까지의 구간을 막는다
            for i, a in enumerate(t):
                for j in range(i + 1, min(i + LOOKBACK_DAYS, len(t))):
                    self.forbid([self.lit(n, a, Duty.D)] + [self.lit(n, d, WORK) for d in t[i + 1:j]]
                                + [self.lit(n, t[j], Duty.N)], w)
            for i in range(2, len(t)):
                if not all(self.known(n, d) for d in t[i - 2:i + 1]):
                    continue
                # 매일 다른 근무 (D E N 등)
                work = (Duty.D, Duty.E, Duty.N, Duty.ED)  # 검증기와 같이 ED도 근무로 본다
                for a in work:
                    for b in work:
                        for c in work:
                            if a != b != c:
                                self.forbid([self.lit(n, t[i - 2], a), self.lit(n, t[i - 1], b),
                                             self.lit(n, t[i], c)], w)
                # 근무·휴무 4일 교대 (W R W R, R W R W)
                if i >= 3 and self.known(n, t[i - 3]):
                    for kinds in ((WORK, REST, WORK, REST), (REST, WORK, REST, WORK)):
                        self.forbid([self.lit(n, d, x) for d, x in zip(t[i - 3:i + 1], kinds)], w)
        for d in self.days:
            if n.weekday_only and n.status != NurseStatus.ON_LEAVE and (n.id, d) in self.free:
                if d.weekday() >= 5 or d in self.r.holidays:
                    self.forbid([_neg(self.lit(n, d, Duty.O))], self.weight("WEEKDAY_DAY_ONLY"))
                else:  # 평일은 D 또는 O(여성의 +1 OFF). O 개수는 아래에서 목표로 묶는다
                    for x in (Duty.E, Duty.N):
                        self.forbid([self.lit(n, d, x)], self.weight("WEEKDAY_DAY_ONLY"))
            if n.status == NurseStatus.PREGNANT:
                self.forbid([self.lit(n, d, Duty.N)], self.weight("PREGNANT_NIGHT"))
            if n.duty_role == DutyRole.CHARGE and self.weight("CHARGE_DAY_ONLY") is not SKIP:
                allowed = rules.parameter("CHARGE_DAY_ONLY", "allowedDuties")
                for x in (Duty.D, Duty.E, Duty.N):
                    if x not in allowed:
                        self.forbid([self.lit(n, d, x)], self.weight("CHARGE_DAY_ONLY"))
            if n.duty_role == DutyRole.NIGHT_ONLY:
                for x in (Duty.D, Duty.E):
                    self.forbid([self.lit(n, d, x)], self.weight("NIGHT_ONLY_SHIFT"))

    def _nurse_soft(self, n):
        r, days = self.r, self.days
        one = timedelta(days=1)
        w = self.weight("WISH_OFF_IGNORED")
        for d in r.wish_offs.get(n.id, set()):
            if (n.id, d) in self.free:
                self.forbid([self.lit(n, d, WORK)], w)
        w = self.weight("WISH_DUTY_IGNORED")
        for d, x in r.wish_duties.get(n.id, {}).items():
            if (n.id, d) in self.free:
                self.forbid([_neg(self.lit(n, d, x))], w)
        if n.duty_role == DutyRole.NIGHT_ONLY:
            fixed_nights = sum(r.cell(n.id, d) == Duty.N for d in days)
            self.at_most(self.count(n, days, Duty.N), max(NIGHT_ONLY_MAX_NIGHTS, fixed_nights), None, len(days))
        elif (w := self.weight("MAX_MONTHLY_NIGHTS")) is not SKIP:
            self.at_most(self.count(n, days, Duty.N), self.rules.parameter("MAX_MONTHLY_NIGHTS", "max"), w, len(days))
        if n.weekday_only and n.status != NurseStatus.ON_LEAVE:
            # 수간호사·차지: 평일 D를 우선하되 D 정원을 넘는 인원은 OFF가 된다.
            rest = self.count(n, [d for d in days if n.affiliated(d)], Duty.O)
            target = off_target(r, n)
            weekday_weight = HARD_PENALTY if self.weekday_quota_tight else self.weight("WEEKDAY_DAY_ONLY")
            self.at_most(rest, target, weekday_weight, len(days))
            if (w := self.weight("OFF_TARGET")) is not SKIP:
                self.at_least(rest, target, w)
        elif n.status != NurseStatus.ON_LEAVE:
            # O는 기본 HARD·편차 0. 명시적으로 SOFT로 낮춘 경우에만 감점한다.
            affiliated = [d for d in days if n.affiliated(d)]
            rest = self.count(n, affiliated, Duty.O)
            w = self.weight("OFF_TARGET")
            if w is not SKIP:
                target, dev = off_target(r, n), self.rules.parameter("OFF_TARGET", "maxDeviation")
                # 목표만큼 O를 모두 쓰면 정원을 채울 수 없는 달은 미사용분을 이월한다.
                # 연속 근무·야간 회복 제약은 그대로 두고 월 O 목표의 하한만 감점으로 둔다.
                can_carry_off = self.has_fixed_absence and self.staffing_balance < 0
                lower_weight = SOFTENED_WEIGHT if w is None and can_carry_off else w
                self.at_least(rest, target - dev, lower_weight)
                # 고정 OFF가 상한을 이미 넘으면 이 사람의 상한만 감점으로 바꿔 휴식 규칙과 다른 사람의 상한을 지킨다.
                fixed_off = sum(r.cell(n.id, d) == Duty.O for d in affiliated)
                limit = target + dev
                off_weight = w
                if w is None and self.staffing_balance > 0:
                    off_weight = SOFTENED_WEIGHT
                elif w is None and fixed_off > limit:
                    off_weight = HARD_PENALTY
                # 인력이 남는 달: 남는 OFF를 사람마다 근무 가능 일수에 비례한 몫까지만 허용해 한 사람에게 몰리지 않게 한다.
                # (몫 없이 목표 초과분을 하루당 똑같이 감점하면 누가 받든 감점이 같아 OFF가 13~18일로 벌어졌다)
                low_extra, high_extra = self.surplus_off.get(n.id, (0, 0))
                self.at_most(rest, limit + high_extra, off_weight, len(days))
                self.at_least(rest, target + low_extra, OFF_EXACT_WEIGHT)
                self.at_most(rest, target + high_extra, OFF_EXACT_WEIGHT, len(days))
        w_nod, w_iso, w_blk = self.weight("NIGHT_OFF_DAY"), self.weight("ISOLATED_SHIFT"), self.weight("SHIFT_BLOCK")
        for d in days:
            if self.known(n, d - one) and self.known(n, d - 2 * one):
                self.forbid([self.lit(n, d - 2 * one, Duty.N), self.lit(n, d - one, REST),
                             self.lit(n, d, Duty.D)], w_nod)
            if self.known(n, d - one) and self.known(n, d + one) and self.known(n, d):
                self.forbid([self.lit(n, d - one, REST), self.lit(n, d, WORK), self.lit(n, d + one, REST)], w_iso)
                self.forbid([self.lit(n, d - one, WORK), self.lit(n, d, REST), self.lit(n, d + one, WORK)], w_iso)
                # 하루짜리 시프트: 앞이나 뒤가 다른 근무 (앞뒤 모두 휴무면 고립 배치에서 감점)
                for x in (Duty.D, Duty.E, Duty.N):
                    alone = [self.lit(n, d, x), _neg(self.lit(n, d - one, x)), _neg(self.lit(n, d + one, x))]
                    self.forbid(alone + [self.lit(n, d - one, WORK)], w_blk)
                    self.forbid(alone + [self.lit(n, d + one, WORK)], w_blk)
        self._weekly_rest(n)
        # 인간미: 연속 근무 상한까지 꽉 채우지 말고 하루 덜 일한 뒤 쉬게 한다.
        # 평일 D 고정(수간호사·차지)은 월~금 5일이 정상이라 뺀다. 상한 규칙을 끄면 권장 상한도 없다
        # E→N 감점은 E 횟수 공정성(28인 테스트)을 흔들어 뺐다. N을 줄이는 건 인원 추천(staffing)에서 한다
        if not n.weekday_only and self.rules.enabled("MAX_CONSECUTIVE_WORK"):
            t, k = self.timeline, self.rules.parameter("MAX_CONSECUTIVE_WORK", "max") - 1
            for i in range(len(t) - k if k > 0 else 0):
                self.forbid([self.lit(n, d, WORK) for d in t[i:i + k + 1]], COMFORT_WEIGHT)
        w = self.weight("PRECEPTOR_MISMATCH")
        for c in n.preceptees:
            child = next((o for o in r.nurses if o.id == c), None)
            if child is None:
                continue
            for d in days:
                for x in (Duty.D, Duty.E, Duty.N):
                    self.forbid([self.lit(n, d, x), self.lit(child, d, WORK), _neg(self.lit(child, d, x))], w)

    def _weekly_rest(self, n):
        w = self.weight("WEEKLY_REST")
        if w is SKIP:
            return
        for monday in (d for d in self.days if d.weekday() == 0 and d + timedelta(days=6) <= self.days[-1]):
            week = [monday + timedelta(days=i) for i in range(7)]
            if not all(n.affiliated(d) and self.known(n, d) for d in week):
                continue
            pairs = []
            for a, b in zip(week, week[1:]):
                la, lb = self.lit(n, a, REST), self.lit(n, b, REST)
                if la is True and lb is True:
                    pairs = None  # 이미 고정 칸으로 연속 휴무가 있다
                    break
                if la is False or lb is False:
                    continue
                p = self.m.NewBoolVar("")
                for x in (la, lb):
                    if x is not True:
                        self.m.AddImplication(p, x)
                pairs.append(p)
            if pairs:
                self.at_least(sum(pairs), 1, w)

    def _coverage(self):
        r = self.r
        w = self.weight("COVERAGE", COVERAGE_WEIGHT)
        w_new = self.weight("NEW_NIGHT_ALONE", NEW_ALONE_WEIGHT)
        needs = {"CHARGE_EVERY_SHIFT": has_role(r, {DutyRole.CHARGE}), "SENIOR_EVERY_SHIFT": has_role(r, SENIOR_ROLES)}
        w_skill = self.weight("SKILL_MIX")
        for d in self.days:
            on = [n for n in r.nurses if n.affiliated(d) and n.staff_type == StaffType.NURSE]
            for x in (Duty.D, Duty.E, Duty.N):
                assigned = sum(self.lit(n, d, x) * 1 for n in on)
                need = r.required(x, d)
                # 인력이 모자라면 D부터 비우고 E, N 순서로 지킨다
                self.at_least(assigned, need, w if w is SKIP else w * SHORT_PRIORITY[x])
                # API는 정원을 넘는 고정 근무를 미리 거절한다. 직접 입력된 고정 칸도 생성기가 덮어쓰지 않는다.
                fixed = sum(r.cell(n.id, d) == x for n in on)
                self.at_most(assigned, max(need, fixed), None, len(on))
                if w_skill is not SKIP and need > 0:
                    # 평균 숙련도를 목표에 가깝게: |Σ(숙련도 - 목표)| 감점, 허용 범위(±SKILL_TOLERANCE)를 벗어나면 크게
                    goal = r.rules.parameter("SKILL_MIX", "target")
                    shift = [n for n in on if not n.weekday_only]  # 검증기와 같이 평일 D 고정은 뺀다
                    gap = sum(self.lit(n, d, x) * (n.skill_level - goal) for n in shift)
                    dev = self.m.NewIntVar(0, 5 * len(on), "")
                    self.m.Add(dev >= gap)
                    self.m.Add(dev >= -gap)
                    self.cost.append((w_skill, dev))
                    out = self.m.NewIntVar(0, 50 * len(on), "")
                    self.m.Add(out >= 10 * dev - int(10 * SKILL_TOLERANCE) * sum(self.lit(n, d, x) * 1 for n in shift))
                    self.skill_outliers.append(out)
            for code, roles in (("CHARGE_EVERY_SHIFT", {DutyRole.CHARGE}), ("SENIOR_EVERY_SHIFT", SENIOR_ROLES)):
                if not needs[code]:
                    continue
                for x in (Duty.D, Duty.E, Duty.N):
                    if r.required(x, d) > 0:
                        self.at_least(sum(self.lit(n, d, x) * 1 for n in on if n.duty_role in roles), 1,
                                      self.weight(code, COVERAGE_WEIGHT))
            if w_new is SKIP:
                continue
            veterans = sum(self.lit(n, d, Duty.N) * 1 for n in on if n.duty_role != DutyRole.NEW)
            k = r.rules.parameter("NEW_NIGHT_ALONE", "minExperienced")
            for n in on:
                if n.duty_role == DutyRole.NEW and self.lit(n, d, Duty.N) is not False:
                    # 신입이 N이면 신입 아닌 N이 k명 이상
                    slack = self.m.NewIntVar(0, k, "")
                    self.m.Add(veterans + slack >= k * self.lit(n, d, Duty.N))
                    self.cost.append((w_new, slack))

    def _fairness(self):
        """그 달 내내 소속이고 근무 가능한 간호사끼리 야간·주말 근무·총 근무 횟수 차이를 줄인다"""
        days = self.days
        full = [n for n in self.r.nurses if n.affiliated(days[0]) and n.affiliated(days[-1])
                and n.status != NurseStatus.ON_LEAVE and not n.weekday_only]
        shift = [n for n in full if n.duty_role != DutyRole.NIGHT_ONLY]
        weekend = [d for d in days if d.weekday() >= 5]
        night_ok = [n for n in shift if n.status != NurseStatus.PREGNANT and n.duty_role != DutyRole.CHARGE]
        # 나이트 전담·차지는 일반 교대 간호사의 횟수 비교에서 제외한다.
        for group, ds, kind in ((night_ok, days, Duty.N), (shift, days, Duty.E), (shift, weekend, WORK), (shift, days, WORK)):
            if len(group) < 2:
                continue
            hi, lo = self.m.NewIntVar(0, len(ds), ""), self.m.NewIntVar(0, len(ds), "")
            for n in group:
                c = self.count(n, ds, kind)
                if kind == WORK and ds == days:
                    c += sum(self.r.cell(n.id, d) == Duty.AL for d in ds)
                self.m.Add(hi >= c)
                self.m.Add(lo <= c)
            # 인원·휴식 제약의 1차 배치를 찾은 뒤 야간 불균형을 우선 줄인다.
            weight = NIGHT_FAIRNESS_WEIGHT if kind == Duty.N else 100 if kind == Duty.E else FAIRNESS_WEIGHT
            self.cost.append((weight, hi - lo))
        self._night_share()
        self._add_shift_share(Duty.E, sum(self.r.required(Duty.E, d) for d in days))

    def _night_share(self):
        """야간 전담이 맡을 수 있는 몫을 먼저 빼고 교대 인력의 목표를 구한다."""
        r, days = self.r, self.days
        reserved = sum(min(staffing.night_opportunities(r, n, days), NIGHT_ONLY_MAX_NIGHTS,
                           max(0, sum(n.affiliated(d) for d in days) - off_target(r, n)))
                       for n in r.nurses if n.duty_role == DutyRole.NIGHT_ONLY)
        self._add_shift_share(Duty.N, max(0, sum(r.required(Duty.N, d) for d in days) - reserved))

    def _add_shift_share(self, duty: Duty, total: int):
        """필요 근무 수를 소속 기간과 고정 근무를 고려한 배정 가능 일수에 비례해 나눈다."""
        r, days = self.r, self.days
        if not total:
            return
        able = [n for n in r.nurses if n.staff_type == StaffType.NURSE and not n.weekday_only
                and n.status != NurseStatus.ON_LEAVE and n.duty_role not in (DutyRole.NIGHT_ONLY, DutyRole.CHARGE)]
        room = {n.id: staffing.night_opportunities(r, n, days) if duty == Duty.N else
                sum(n.affiliated(d) and r.cell(n.id, d) in (None, duty) for d in days) for n in able}
        whole = sum(room.values())
        if not whole:
            return
        for n in able:
            low, remainder = divmod(total * room[n.id], whole)
            count = self.count(n, days, duty)
            self.at_least(count, low, SHIFT_SHARE_WEIGHT[duty])
            self.at_most(count, low + bool(remainder), SHIFT_SHARE_WEIGHT[duty], len(days))

    def hint(self, cells: Cells):
        self.m.ClearHints()
        for (nurse_id, d), vs in self.free.items():
            x = cells.get(nurse_id, {}).get(d, Duty.O)
            for s, v in vs.items():
                self.m.AddHint(v, s == (x if x in SHIFTS else Duty.O))

    def cells(self, solver) -> Cells:
        out: Cells = {n.id: dict(self.r.cells.get(n.id, {})) for n in self.r.nurses}
        for n in self.r.nurses:
            for d in self.days:
                vs = self.free.get((n.id, d))
                if vs is not None:
                    out[n.id][d] = next(s for s, v in vs.items() if solver.Value(v))
                elif d not in out[n.id] and (x := self.const(n, d)) is not None:
                    out[n.id][d] = x
        return out
