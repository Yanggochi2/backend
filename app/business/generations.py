"""GEN-01·02·04 자동 생성 작업."""
import json
import logging
import uuid
from collections import Counter
from datetime import date, timedelta
from itertools import combinations

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.business import audit, members, rules, schedules
from app.business.common import bad_request, conflict, iso, not_found, parse_month, unprocessable
from app.domain import generator, staffing, validator
from app.domain.model import Cells, Duty, DutyRole, GenerationStatus, NurseStatus, Roster, ScheduleStatus, Severity, Violation
from app.persistence.db import SessionLocal, now
from app.persistence.models import GenerationJob, Schedule

MAX_SECONDS = 60  # 서버 설정 상한
RUNNING = (GenerationStatus.QUEUED, GenerationStatus.RUNNING)
log = logging.getLogger(__name__)
SHIFTS = (Duty.D, Duty.E, Duty.N)


def _generation_inputs(r: Roster, fixed: list[tuple[uuid.UUID, date]]) -> Roster:
    rows = {n.id: n for n in r.nurses}
    if not rows:
        raise unprocessable("PRECONDITION_FAILED", "소속 간호사가 없습니다")
    for nurse_id, day in fixed:
        if nurse_id not in rows or day.replace(day=1) != r.month or not rows[nurse_id].affiliated(day):
            raise unprocessable("PRECONDITION_FAILED", f"이 근무표에서 고정할 수 없는 셀입니다: {nurse_id} {day}")
    keep = set(fixed)
    return r.with_cells({nurse_id: {day: duty for day, duty in row.items()
                                   if duty in (Duty.AL, Duty.ED) or (nurse_id, day) in keep}
                         for nurse_id, row in r.cells.items()})


def _off_review(r: Roster) -> list[dict]:
    return validator.excess_off_groups(r)


def _valid_conversion(r: Roster, selected: list[tuple[uuid.UUID, date]]) -> bool:
    groups = {group["nurseId"]: group for group in _off_review(r)}
    counts = Counter(nurse_id for nurse_id, _ in selected)
    return (len(selected) == len(set(selected))
            and all(nurse_id in groups and count <= groups[nurse_id]["excessCount"] for nurse_id, count in counts.items())
            and all(day.isoformat() in groups[nurse_id]["dates"] for nurse_id, day in selected))


def _daily_shortages(r: Roster) -> list[dict]:
    if not r.rules.enabled("COVERAGE"):
        return []
    shortages = []
    for day in r.days():
        candidates = {duty: set() for duty in SHIFTS}
        newcomers = set()
        for n in r.nurses:
            if not n.affiliated(day) or n.status == NurseStatus.ON_LEAVE:
                continue
            cell = r.cell(n.id, day)
            if n.weekday_only:
                allowed = (Duty.D,) if day.weekday() < 5 and day not in r.holidays else ()
            else:
                allowed = SHIFTS if n.status != NurseStatus.PREGNANT else (Duty.D, Duty.E)
            for duty in allowed:
                if cell is None or cell == duty:
                    candidates[duty].add(n.id)
                    if duty == Duty.N and n.duty_role == DutyRole.NEW:
                        newcomers.add(n.id)
        if r.rules.enabled("NEW_NIGHT_ALONE") and len(candidates[Duty.N] - newcomers) < r.rules.parameter(
                "NEW_NIGHT_ALONE", "minExperienced"):
            candidates[Duty.N] -= newcomers
        # 같은 간호사를 여러 듀티에 중복 집계해 부족을 놓치지 않는다.
        shifts = [duty for duty in SHIFTS if r.required(duty, day)]
        for size in range(1, len(shifts) + 1):
            for duties in combinations(shifts, size):
                required = sum(r.required(duty, day) for duty in duties)
                available = len(set().union(*(candidates[duty] for duty in duties)))
                if available < required:
                    shortages.append({"date": day.isoformat(), "duties": duties, "available": available, "minimum": required})
    return shortages


def preflight(db: Session, user_id: uuid.UUID, schedule_id: uuid.UUID,
              fixed: list[tuple[uuid.UUID, date]]) -> dict:
    m = members.require_head(db, user_id)
    s = schedules.find(db, m, schedule_id)
    r = _generation_inputs(schedules.roster(db, s), fixed)
    return _preflight(r, s.version)


def _preflight(r: Roster, version: int) -> dict:
    groups = _off_review(r)
    recommendation = staffing.recommend(r, keep_fixed_offs=True)
    surplus = {"estimatedExcessOffs": recommendation["surplus"], "current": recommendation["current"],
               "recommended": recommendation["surplusRecommended"],
               "surplusAfterRecommendation": recommendation["surplusAfterRecommendation"],
               "dailyStaffingRecommended": recommendation["dailyStaffingRecommended"]} if recommendation["surplus"] > 0 else None
    legacy = [{"nurseId": g["nurseId"], "name": g["name"], "date": day}
              for g in groups for day in g["dates"][-g["excessCount"]:]]
    return {"baseVersion": version, "excessOffGroups": groups, "excessOffs": legacy, "dailyShortages": _daily_shortages(r),
            "nightShortage": staffing.night_shortage(r), "fixedStaffingExcess": staffing.fixed_excess(r),
            "staffingSurplus": surplus, "offLimitShortfall": staffing.unavoidable_excess_offs(r)}


def start(db: Session, user_id: uuid.UUID, schedule_id: uuid.UUID, fixed: list[tuple[uuid.UUID, date]],
          max_seconds: int | None, lock_token: str | None, allow_shortage: bool = False, *,
          base_version: int | None = None, convert: list[tuple[uuid.UUID, date]] | None = None) -> dict:
    """allow_shortage: 인원이 모자란 줄 알고도 만든다 (수간호사가 STAFFING_SHORTAGE 경고를 보고 고른 경우)"""
    m = members.require_head(db, user_id)
    s = schedules.find(db, m, schedule_id)
    schedules.editable(db, s, m, lock_token, base_version)
    schedules.require_previous_confirmed(db, m.ward_id, parse_month(s.year_month))
    if max_seconds is not None and not 1 <= max_seconds <= MAX_SECONDS:
        raise bad_request("VALIDATION_ERROR", f"maxSeconds는 1~{MAX_SECONDS}", "maxSeconds")
    r = _generation_inputs(schedules.roster(db, s), fixed)
    original, original_version = r, s.version
    if excess := staffing.fixed_excess(r):
        first = excess[0]
        raise unprocessable(
            "FIXED_STAFFING_EXCESS",
            f"{first['date']} {first['dutyCode']} 고정 근무 {first['assignedCount']}명이 정원 "
            f"{first['requiredCount']}명을 넘습니다. 초과 근무를 OFF로 바꾸거나 해당 칸의 고정을 해제해 주세요.",
            {"fixedStaffingExcess": excess},
        )
    if convert:
        if base_version is None or not _valid_conversion(r, convert):
            raise unprocessable("OFF_CONVERSION_CHANGED", "연차로 전환할 OFF가 바뀌었습니다. 다시 확인해 주세요")
        schedules.apply_changes(db, s, [(n, d, Duty.AL) for n, d in convert])
        audit.log(db, m.ward_id, user_id, "EXCESS_OFF_CONVERTED", "SCHEDULE", s.id, None, f"{len(convert)} cells")
        r = _generation_inputs(schedules.roster(db, s), fixed)
    if _off_review(r) or staffing.unavoidable_excess_offs(r):
        raise unprocessable("EXCESS_OFF_CONFIRMATION",
                            "월 OFF 한도를 지킬 수 없습니다. 실제 연차 날짜나 병동 정원을 확인해 주세요.",
                            _preflight(original, original_version))
    if not allow_shortage and r.rules.enabled("COVERAGE"):
        short, daily, night = staffing.shortage(r), _daily_shortages(r), staffing.night_shortage(r)
        # 목표 OFF보다 덜 쉬는 것은 이월 가능하다. 실제 날짜별 후보나 야간 정원이 모자랄 때만 확인을 받는다.
        if daily or night:
            message = "현재 인원과 고정 근무로 최소 인원을 채울 수 없는 날이 있습니다"
            if night and not daily:
                message = "현재 야간 배정 가능량이 한 달 최소 필요량보다 적습니다"
            raise unprocessable("STAFFING_SHORTAGE", message,
                                {**((short or {}) if daily else {}), "dailyShortages": daily, "nightShortage": night})
    # PostgreSQL의 행 잠금과 함께 SQLite에서도 한 요청만 상태를 전환할 수 있게 한다.
    updated = db.execute(update(Schedule).where(Schedule.id == s.id, Schedule.status == ScheduleStatus.DRAFT,
                                               Schedule.version == s.version).values(status=ScheduleStatus.GENERATING))
    if not updated.rowcount:
        raise conflict("GENERATION_ALREADY_RUNNING", "이미 자동 생성이 진행 중이거나 근무표가 변경되었습니다")
    job = GenerationJob(ward_id=m.ward_id, schedule_id=s.id, created_by=user_id, base_version=s.version,
                        max_seconds=max_seconds or min(MAX_SECONDS, max(1, int(generator.DEFAULT_SECONDS))),
                        fixed_cells=[[str(n), d.isoformat()] for n, d in fixed],
                        status=GenerationStatus.QUEUED, stage="QUEUED")
    db.add(job)
    db.flush()
    return view(job)


def run(job_id: uuid.UUID) -> None:
    """응답이 커밋된 뒤 시작하고, 계산 중에는 DB 트랜잭션을 열어 두지 않는다."""
    try:
        with SessionLocal.begin() as db:
            job, s = _locked_job(db, job_id)
            if job.status != GenerationStatus.QUEUED or s.status != ScheduleStatus.GENERATING:
                return
            job.status, job.stage, job.started_at = GenerationStatus.RUNNING, "OPTIMIZING", now()
            r = schedules.roster(db, s)

        cells, vs, changed = _generate(r, _fixed(job), job.max_seconds)
        with SessionLocal.begin() as db:
            current_job, s = _locked_job(db, job_id)
            if current_job.status != GenerationStatus.RUNNING or s.status != ScheduleStatus.GENERATING:
                return  # 중단되거나 만료된 작업은 새 근무표를 덮어쓸 수 없다.
            if s.version != current_job.base_version or schedules.roster(db, s) != r:
                _failed(s, current_job, "자동 생성 중 인력·규칙·근무표가 변경되었습니다. 다시 시도해 주세요")
                return
            _finish(db, s, current_job, cells, vs, changed, r)
    except Exception:
        log.exception("자동 생성 실패 job=%s", job_id)
        with SessionLocal.begin() as db:
            job, s = _locked_job(db, job_id)
            if job.status in RUNNING:
                _failed(s, job, "자동 생성 중 오류가 발생했습니다. 다시 시도해 주세요")


def _generate(r: Roster, fixed: list[tuple[uuid.UUID, date]], max_seconds: int) -> tuple[Cells, list[Violation], int]:
    cells = generator.generate(_generation_inputs(r, fixed), max_seconds)
    return cells, validator.validate(r.with_cells(cells)), 0


def _finish(db: Session, s: Schedule, job: GenerationJob, cells: Cells, vs: list[Violation],
            changed: int, r: Roster) -> None:
    hard = [v for v in vs if v.severity == Severity.HARD]
    after = r.with_cells(cells)
    wishes = [(nurse_id, d) for nurse_id, ds in r.wish_offs.items() for d in ds]
    granted = sum(1 for nurse_id, d in wishes if after.cell(nurse_id, d) in (Duty.O, Duty.AL))
    job.hard_violation_count = len(hard)
    job.metrics = {"wishOffRate": granted / len(wishes) if wishes else 1.0,
                   "softViolationCount": len(vs) - len(hard), "changedKeptCells": changed}
    if hard:
        # GEN-04: 해 없음. 충돌 원인(남은 하드 위반)·완화안·부분 해를 남기고 근무표는 바꾸지 않는다
        ids = {code: x.id for code, x in rules.rows(db, job.ward_id).items()}
        job.status = GenerationStatus.NO_SOLUTION
        job.conflicts = _plain([schedules.violation_json(v, uuid.uuid5(s.id, v.key), ids) for v in hard])
        job.relaxations = [{"id": f"SOFTEN_{code}", "ruleCode": code, "ruleId": str(ids[code]),
                            "description": f"'{rules.CATALOG[code].name}' 규칙을 SOFT로 완화"}
                           for code in sorted({v.rule_id for v in hard}) if rules.relaxable(db, job.ward_id, code)]
        job.partial_cells = [[str(n), d.isoformat(), x] for n, row in cells.items() for d, x in row.items()]
    else:
        job.status = GenerationStatus.SUCCEEDED
        schedules.replace_cells(db, s, cells)
    _complete(s, job)
    audit.log(db, job.ward_id, job.created_by, "SCHEDULE_GENERATED", "SCHEDULE", s.id, None,
              f"job:{job.id} {job.status} hard={len(hard)}")


def get(db: Session, user_id: uuid.UUID, job_id: uuid.UUID) -> dict:
    job = _job(db, members.require_head(db, user_id), job_id)
    if job.status in RUNNING and _expired(job):
        active_job(db, db.get(Schedule, job.schedule_id))
        db.flush()
        db.refresh(job)
    return view(job)


def stop(db: Session, user_id: uuid.UUID, job_id: uuid.UUID) -> dict:
    job = _job(db, members.require_head(db, user_id), job_id)
    job, s = _locked_job(db, job.id)
    if job.status not in RUNNING:
        raise conflict("JOB_ALREADY_FINISHED", f"이미 끝난 작업입니다: {job.status}")
    job.status = GenerationStatus.STOPPED
    _complete(s, job)
    return view(job)


def relax(db: Session, user_id: uuid.UUID, job_id: uuid.UUID, relaxation_ids: list[str],
          lock_token: str | None) -> dict:
    """GEN-04 완화안 적용 후 재실행: 선택한 HARD 규칙을 SOFT로 낮추고(감사 로그) 같은 조건으로 새 작업을 만든다"""
    m = members.require_head(db, user_id)
    job = _job(db, m, job_id)
    offered = {x["id"]: x["ruleCode"] for x in job.relaxations}
    if job.status != GenerationStatus.NO_SOLUTION or not relaxation_ids or any(i not in offered for i in relaxation_ids):
        raise unprocessable("RELAXATION_NOT_ALLOWED", "이 작업에서 제안된 완화안이 아닙니다")
    for i in relaxation_ids:
        rules.soften(db, m, offered[i], f"자동 생성 완화안 (job:{job.id})")
    return start(db, user_id, job.schedule_id, _fixed(job), job.max_seconds, lock_token, allow_shortage=True)


def apply_partial(db: Session, user_id: uuid.UUID, job_id: uuid.UUID, base_version: int,
                  lock_token: str | None) -> dict:
    """GEN-04 부분 해 반영. 생성 이후 근무표가 바뀌었으면 409"""
    m = members.require_head(db, user_id)
    job = _job(db, m, job_id)
    if job.partial_cells is None:
        raise not_found("PARTIAL_RESULT_NOT_FOUND")
    s = schedules.find(db, m, job.schedule_id)
    schedules.editable(db, s, m, lock_token, base_version)
    if job.base_version != s.version:
        raise conflict("VERSION_CONFLICT", "생성 이후 근무표가 바뀌었습니다. 다시 생성하세요", {"currentVersion": s.version})
    cells: Cells = {}
    for n, d, x in job.partial_cells:
        cells.setdefault(uuid.UUID(n), {})[date.fromisoformat(d)] = Duty(x)
    r = schedules.roster(db, s).with_cells(cells)
    if staffing.fixed_excess(r):
        raise conflict("VERSION_CONFLICT", "생성 결과가 현재 정원을 초과합니다. 최신 정원으로 다시 생성해 주세요.")
    if excess := validator.excess_off_groups(r):
        raise unprocessable("EXCESS_OFF_CONFIRMATION", "월 OFF 한도를 넘은 결과는 반영할 수 없습니다.",
                            {"excessOffGroups": excess})
    schedules.replace_cells(db, s, cells)
    job.partial_cells = None  # 한 번만 반영
    audit.log(db, m.ward_id, user_id, "GENERATION_PARTIAL_APPLIED", "SCHEDULE", s.id, None, f"job:{job.id}")
    return {"schedule": schedules.view(db, s, m), "violations": schedules.check(db, s)}


def view(j: GenerationJob) -> dict:
    return {"id": j.id, "scheduleId": j.schedule_id, "status": j.status, "stage": j.stage,
            "elapsedSeconds": _elapsed(j),
            "progress": 100 if j.status not in RUNNING else 0, "hardViolationCount": j.hard_violation_count,
            "metrics": j.metrics, "conflicts": j.conflicts, "relaxations": j.relaxations,
            "partialResultAvailable": j.partial_cells is not None, "startedAt": iso(j.started_at),
            "finishedAt": iso(j.finished_at)}


def active_job(db: Session, s: Schedule, *, locked: bool = False) -> GenerationJob | None:
    if s.status != ScheduleStatus.GENERATING:
        return None
    query = (select(GenerationJob).where(GenerationJob.schedule_id == s.id, GenerationJob.status.in_(RUNNING))
             .order_by(GenerationJob.started_at.desc()).limit(1).execution_options(populate_existing=True))
    job = db.scalar(query)
    if job is not None and not _expired(job):
        return job
    # 워커가 재시작되어 작업을 마치지 못한 경우에도 초안을 다시 편집할 수 있게 한다.
    if not locked:
        schedules.lock_row(db, s)
        if s.status != ScheduleStatus.GENERATING:
            return None
        job = db.scalar(query)
    if job is None:
        s.status = ScheduleStatus.DRAFT
        return None
    if _expired(job):
        _failed(s, job, "자동 생성 시간이 초과되었습니다. 다시 시도해 주세요")
        return None
    return job


def _locked_job(db: Session, job_id: uuid.UUID) -> tuple[GenerationJob, Schedule]:
    job = db.get(GenerationJob, job_id)
    s = db.get(Schedule, job.schedule_id)
    schedules.lock_row(db, s)
    db.refresh(job)
    return job, s


def _fixed(job: GenerationJob) -> list[tuple[uuid.UUID, date]]:
    return [(uuid.UUID(n), date.fromisoformat(d)) for n, d in job.fixed_cells]


def _elapsed(job: GenerationJob) -> float:
    if job.finished_at and "elapsedSeconds" in (job.metrics or {}):  # 기존 작업의 기록도 유지
        return job.metrics["elapsedSeconds"]
    return round(max(0, ((job.finished_at or now()) - job.started_at).total_seconds()), 3)


def _expired(job: GenerationJob) -> bool:
    # 충돌이 있으면 한 번 더 풀 수 있고 모델 구성과 커밋 시간도 필요하다.
    return job.started_at + timedelta(seconds=2 * job.max_seconds + MAX_SECONDS) < now()


def _complete(s: Schedule, job: GenerationJob) -> None:
    s.status = ScheduleStatus.DRAFT
    job.stage, job.finished_at = "COMPLETED", now()
    job.metrics = {**job.metrics, "elapsedSeconds": _elapsed(job)}


def _failed(s: Schedule, job: GenerationJob, message: str) -> None:
    job.status = GenerationStatus.FAILED
    job.conflicts = [{"message": message}]
    _complete(s, job)


def _job(db: Session, m: members.Member, job_id: uuid.UUID) -> GenerationJob:
    j = db.get(GenerationJob, job_id)
    if j is None or j.ward_id != m.ward_id:
        raise not_found("JOB_NOT_FOUND")
    return j


def _plain(x):
    """JSON 컬럼 저장용: UUID·enum을 문자열로"""
    return json.loads(json.dumps(x, default=str))


