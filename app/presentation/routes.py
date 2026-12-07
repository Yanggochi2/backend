"""
API 라우트 (/api/v1). 병동 리소스는 /wards/me 아래에 두고 로그인한 수간호사의 병동이 대상이다.
컨트롤러는 요청·응답 변환만 하고 로직은 business 계층에 둔다. 단일 리소스는 {data}, 목록은 {data, meta}
"""
import uuid
from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Header, Query, Request, Response, UploadFile

from app.business import (access, audit, auth, dashboard, excel, generations, nurse_excel, nurses, rules, sharing,
                          schedules, wards)
from app.business.common import ApiException, parse_month
from app.domain.model import DutyRole, NurseStatus, Role, Severity, StaffType
from app.presentation import schemas as s
from app.presentation.deps import (ACCESS, COOKIE_SECURE, REFRESH, AccountId, DB, PREFIX, Page, TxRoute, UserId,
                                   clear_auth_cookies, set_auth_cookies)

api = APIRouter(prefix=PREFIX, route_class=TxRoute)
MAX_UPLOAD = 10 * 1024 * 1024  # 🔶 권장 10MB
LockToken = Annotated[str | None, Header(alias="X-Schedule-Lock-Token")]


def _d(x) -> dict:
    return {"data": x}


def _upload(file: UploadFile) -> bytes:
    data = file.file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise ApiException(413, "FILE_TOO_LARGE", "파일이 너무 큽니다 (최대 10MB)")
    return data


def _utc(dt: datetime | None) -> datetime | None:
    return dt.astimezone(UTC).replace(tzinfo=None) if dt and dt.tzinfo else dt


# --- 수간호사 계정 인증
@api.post("/auth/signup", status_code=201)
def signup(body: s.Signup, db: DB, request: Request, response: Response):
    user, tokens = auth.signup(db, body.name, body.email, body.password, request.client.host if request.client else "")
    set_auth_cookies(response, tokens)
    return _d(user)


@api.post("/auth/login")
def login(body: s.Login, db: DB, response: Response):
    user, tokens = auth.login(db, body.email, body.password)
    set_auth_cookies(response, tokens)
    return _d(user)


@api.post("/auth/refresh")
def refresh(request: Request, db: DB, response: Response):
    user, tokens = auth.refresh(db, request.cookies.get(REFRESH))
    set_auth_cookies(response, tokens)
    return _d(user)


@api.post("/auth/logout", status_code=204)
def logout(db: DB, request: Request, response: Response):
    auth.logout(db, request.cookies.get(ACCESS), request.cookies.get(REFRESH))
    clear_auth_cookies(response)


@api.get("/me")
def me(account_id: AccountId, db: DB):
    return _d(auth.me(db, account_id))


@api.delete("/me", status_code=204)
def withdraw(body: s.Withdraw, account_id: AccountId, db: DB, response: Response):
    auth.withdraw(db, account_id, body.password)
    clear_auth_cookies(response)


# --- 병동


@api.get("/wards/me")
def my_ward(user_id: UserId, db: DB):
    return _d(wards.get(db, user_id))


# --- 간호사 (NUR)
@api.post("/wards/me/nurses", status_code=201)
def create_nurse(body: s.NurseCreate, user_id: UserId, db: DB):
    return _d(nurses.create(db, user_id, body.model_dump()))


@api.get("/wards/me/nurses")
def list_nurses(user_id: UserId, db: DB, p: Page, q: str | None = None, role: Role | None = None,
                dutyRole: DutyRole | None = None, status: NurseStatus | None = None,  # noqa: N803
                staffType: StaffType | None = None,  # noqa: N803
                includeRetired: bool = False, sort: str | None = None):  # noqa: N803
    return nurses.list_(db, user_id, q, role, dutyRole, staffType, status, includeRetired, sort, p.page, p.size)


@api.get("/wards/me/nurses/import-template.xlsx")
def nurse_import_template(user_id: UserId, db: DB):
    data = nurse_excel.template(db, user_id)
    return Response(data, media_type=nurse_excel.XLSX,
                    headers={"Content-Disposition": 'attachment; filename="nurse-import-template.xlsx"'})


@api.post("/wards/me/nurses/import.xlsx", status_code=201)
def import_nurses(file: UploadFile, user_id: UserId, db: DB):
    return _d(nurse_excel.import_nurses(db, user_id, _upload(file)))


@api.get("/wards/me/nurses/export.xlsx")
def export_nurse_roster(user_id: UserId, db: DB, includeRetired: bool = False):  # noqa: N803
    data = nurse_excel.export_roster(db, user_id, includeRetired)
    return Response(data, media_type=nurse_excel.XLSX,
                    headers={"Content-Disposition": 'attachment; filename="nurse-roster.xlsx"'})


@api.get("/wards/me/nurses/{nurse_id}")
def get_nurse(nurse_id: uuid.UUID, user_id: UserId, db: DB):
    return _d(nurses.get(db, user_id, nurse_id))


@api.patch("/wards/me/nurses/{nurse_id}")
def patch_nurse(nurse_id: uuid.UUID, body: s.NursePatch, user_id: UserId, db: DB):
    return _d(nurses.patch(db, user_id, nurse_id, body.model_dump(exclude_unset=True, exclude={"version"}),
                           body.version))


@api.delete("/wards/me/nurses/{nurse_id}", status_code=204)
def delete_nurse(nurse_id: uuid.UUID, user_id: UserId, db: DB):
    nurses.remove(db, user_id, nurse_id)


@api.post("/wards/me/nurses/{nurse_id}/retire")
def retire_nurse(nurse_id: uuid.UUID, body: s.Retire, user_id: UserId, db: DB):
    return _d(nurses.retire(db, user_id, nurse_id, body.affiliation_end))


# --- 근무 규칙 (RULE)
@api.get("/wards/me/rules")
def list_rules(user_id: UserId, db: DB):
    return _d(rules.list_(db, user_id))


@api.patch("/wards/me/rules/{rule_id}")
def patch_rule(rule_id: uuid.UUID, body: s.RulePatch, user_id: UserId, db: DB):
    changes = body.model_dump(exclude_unset=True, include={"enabled", "severity", "parameters"})
    return _d(rules.patch(db, user_id, rule_id, changes, body.reason, body.version))


@api.post("/wards/me/rule-presets/{preset_id}/apply")
def apply_preset(preset_id: str, user_id: UserId, db: DB):
    return _d(rules.apply_preset(db, user_id, preset_id))


@api.get("/wards/me/holidays")
def holidays(yearMonth: str, user_id: UserId, db: DB):  # noqa: N803
    return _d(rules.holidays(db, user_id, parse_month(yearMonth)))


@api.put("/wards/me/holidays/{day}")
def put_holiday(day: date, body: s.HolidayPut, user_id: UserId, db: DB):
    return _d(rules.put_holiday(db, user_id, day, body.is_holiday, body.name, body.reason))


@api.get("/wards/me/off-targets/{year_month}")
def get_off_target(year_month: str, user_id: UserId, db: DB):
    return _d(schedules.get_off_target(db, user_id, year_month))


@api.patch("/wards/me/off-targets/{year_month}")
def patch_off_target(year_month: str, body: s.OffTargetPatch, user_id: UserId, db: DB):
    return _d(schedules.patch_off_target(db, user_id, year_month, body.target_count, body.reason))


# --- 근무표 (SCH)
@api.post("/wards/me/schedules", status_code=201)
def create_schedule(body: s.ScheduleCreate, user_id: UserId, db: DB):
    return _d(schedules.create(db, user_id, body.year_month))


@api.get("/wards/me/schedules")
def schedule_by_month(yearMonth: str, user_id: UserId, db: DB, sort: str | None = None):  # noqa: N803
    return _d(schedules.get_by_month(db, user_id, yearMonth, sort))


@api.get("/wards/me/schedules/{schedule_id}")
def get_schedule(schedule_id: uuid.UUID, user_id: UserId, db: DB, sort: str | None = None):
    return _d(schedules.get(db, user_id, schedule_id, sort))


@api.patch("/wards/me/schedules/{schedule_id}/cells")
def edit_cells(schedule_id: uuid.UUID, body: s.CellBulkPatch, user_id: UserId, db: DB, lock: LockToken = None):
    changes = [(c.nurse_id, c.date, c.duty_code) for c in body.changes]
    return _d(schedules.edit_cells(db, user_id, schedule_id, body.base_version, changes, lock))


@api.patch("/wards/me/schedules/{schedule_id}/forced-offs")
def force_offs(schedule_id: uuid.UUID, body: s.ForceOffPatch, user_id: UserId, db: DB,
               lock: LockToken = None):
    cells = [(cell.nurse_id, cell.date) for cell in body.cells]
    return _d(schedules.force_offs(db, user_id, schedule_id, body.base_version, cells, body.reason, lock))


@api.get("/wards/me/schedules/{schedule_id}/coverage")
def coverage(schedule_id: uuid.UUID, user_id: UserId, db: DB):
    return _d(schedules.coverage(db, user_id, schedule_id))


@api.get("/wards/me/schedules/{schedule_id}/staffing-recommendation")
def staffing_recommendation(schedule_id: uuid.UUID, user_id: UserId, db: DB):
    return _d(schedules.staffing_recommendation(db, user_id, schedule_id))


@api.put("/wards/me/schedules/{schedule_id}/daily-staffing/{day}")
def set_daily_staffing(schedule_id: uuid.UUID, day: date, body: s.DailyStaffing, user_id: UserId, db: DB,
                       lock: LockToken = None):
    return _d(schedules.set_daily_staffing(db, user_id, schedule_id, day, body.base_version, body.minimum, lock))


@api.get("/wards/me/schedules/{schedule_id}/violations")
def violations(schedule_id: uuid.UUID, user_id: UserId, db: DB, p: Page, severity: Severity | None = None,
               nurseId: uuid.UUID | None = None, ruleId: uuid.UUID | None = None):  # noqa: N803
    return schedules.violations(db, user_id, schedule_id, severity, nurseId, ruleId, p.page, p.size)


@api.post("/wards/me/schedules/{schedule_id}/confirm")
def confirm(schedule_id: uuid.UUID, user_id: UserId, db: DB, body: s.Confirm | None = None):
    body = body or s.Confirm()
    return _d(schedules.confirm(db, user_id, schedule_id, set(body.acknowledged_soft_violation_ids),
                                body.base_version, set(body.acknowledged_staffing_violation_ids)))


@api.post("/wards/me/schedules/{schedule_id}/confirmation-cancellations")
def cancel_confirmation(schedule_id: uuid.UUID, user_id: UserId, db: DB, body: s.Reason | None = None):
    return _d(schedules.cancel_confirmation(db, user_id, schedule_id, body.reason if body else None))


@api.get("/wards/me/schedules/{schedule_id}/export.xlsx")
def export_schedule(schedule_id: uuid.UUID, user_id: UserId, db: DB):
    data, filename = excel.export_schedule(db, user_id, schedule_id)
    return Response(data, media_type=excel.XLSX, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@api.post("/wards/me/schedules/{schedule_id}/import-previews", status_code=202)
def import_preview(schedule_id: uuid.UUID, file: UploadFile, user_id: UserId, db: DB):
    return _d(excel.create_preview(db, user_id, schedule_id, _upload(file)))


@api.patch("/wards/me/schedules/{schedule_id}/import-previews/{preview_id}")
def patch_import_preview(schedule_id: uuid.UUID, preview_id: uuid.UUID, body: s.ImportMappingPatch, user_id: UserId,
                         db: DB):
    nm = [(x.row_number, x.nurse_id) for x in body.nurse_mappings or []]
    dm = [(x.raw, x.duty_code) for x in body.duty_mappings or []]
    return _d(excel.update_preview(db, user_id, schedule_id, preview_id, nm, dm))


@api.post("/wards/me/schedules/{schedule_id}/import-previews/{preview_id}/apply")
def apply_import(schedule_id: uuid.UUID, preview_id: uuid.UUID, body: s.BaseVersion, user_id: UserId, db: DB,
                 lock: LockToken = None):
    return _d(excel.apply_preview(db, user_id, schedule_id, preview_id, body.base_version, lock))


@api.post("/wards/me/schedules/{schedule_id}/lock", status_code=201)
def acquire_lock(schedule_id: uuid.UUID, user_id: UserId, db: DB):
    return _d(schedules.acquire_lock(db, user_id, schedule_id))


@api.delete("/wards/me/schedules/{schedule_id}/lock", status_code=204)
def release_lock(schedule_id: uuid.UUID, user_id: UserId, db: DB, lock: LockToken = None):
    schedules.release_lock(db, user_id, schedule_id, lock)


@api.post("/wards/me/schedules/{schedule_id}/lock/takeover")
def take_over_lock(schedule_id: uuid.UUID, user_id: UserId, db: DB, body: s.Reason | None = None):
    return _d(schedules.take_over_lock(db, user_id, schedule_id, body.reason if body else None))


# --- 자동 생성 (GEN)
@api.post("/wards/me/schedules/{schedule_id}/generation-preflight")
def generation_preflight(schedule_id: uuid.UUID, user_id: UserId, db: DB, body: s.GenerationStart):
    return _d(generations.preflight(db, user_id, schedule_id, [(c.nurse_id, c.date) for c in body.fixed_cells]))


@api.post("/wards/me/schedules/{schedule_id}/generations", status_code=202)
def start_generation(schedule_id: uuid.UUID, user_id: UserId, db: DB, tasks: BackgroundTasks,
                     body: s.GenerationStart | None = None,
                     lock: LockToken = None):
    body = body or s.GenerationStart()
    fixed = [(c.nurse_id, c.date) for c in body.fixed_cells]
    convert = [(c.nurse_id, c.date) for c in body.convert_to_annual_leave]
    job = generations.start(db, user_id, schedule_id, fixed, body.max_seconds, lock, body.allow_shortage,
                            base_version=body.base_version, convert=convert)
    tasks.add_task(generations.run, job["id"])
    return _d(job)


@api.get("/wards/me/generations/{job_id}")
def get_generation(job_id: uuid.UUID, user_id: UserId, db: DB):
    return _d(generations.get(db, user_id, job_id))


@api.post("/wards/me/generations/{job_id}/stop")
def stop_generation(job_id: uuid.UUID, user_id: UserId, db: DB, body: s.Stop | None = None):  # noqa: ARG001
    return _d(generations.stop(db, user_id, job_id))


@api.post("/wards/me/generations/{job_id}/relaxations", status_code=202)
def relax_generation(job_id: uuid.UUID, body: s.Relaxations, user_id: UserId, db: DB, tasks: BackgroundTasks,
                     lock: LockToken = None):
    job = generations.relax(db, user_id, job_id, body.relaxation_ids, lock)
    tasks.add_task(generations.run, job["id"])
    return _d(job)


@api.post("/wards/me/generations/{job_id}/partial-result/apply")
def apply_partial(job_id: uuid.UUID, body: s.BaseVersion, user_id: UserId, db: DB, lock: LockToken = None):
    return _d(generations.apply_partial(db, user_id, job_id, body.base_version, lock))


@api.get("/wards/me/charges")
def list_charges(user_id: UserId, db: DB):
    return _d(nurses.charges(db, user_id))


@api.put("/wards/me/nurses/{nurse_id}/charge")
def set_charge(nurse_id: uuid.UUID, body: s.ChargePut, user_id: UserId, db: DB):
    return _d(nurses.set_charge(db, user_id, nurse_id, body.is_charge, body.version))


@api.get("/wards/me/rule-catalog")
def rule_catalog(user_id: UserId, db: DB):
    return _d(rules.catalog(db, user_id))


@api.delete("/wards/me/holidays/{day}", status_code=204)
def reset_holiday(day: date, user_id: UserId, db: DB):
    rules.delete_holiday(db, user_id, day)


# --- 감사 로그 (SEC-03)
@api.get("/wards/me/audit-logs")
def audit_logs(user_id: UserId, db: DB, p: Page, frm: datetime | None = Query(None, alias="from"),
               to: datetime | None = None, actorId: uuid.UUID | None = None,  # noqa: N803
               actionType: str | None = None):  # noqa: N803
    return audit.search(db, user_id, _utc(frm), _utc(to), actorId, actionType, p.page, p.size)


@api.post("/workspaces", status_code=201)
def create_workspace(body: s.WorkspaceCreate, account_id: AccountId, db: DB):
    return _d(access.create(db, account_id, body.model_dump()))


@api.post("/wards/me/schedules/{schedule_id}/share-link", status_code=201)
def issue_share(schedule_id: uuid.UUID, user_id: UserId, db: DB):
    return _d(sharing.issue(db, user_id, schedule_id))


@api.delete("/wards/me/schedules/{schedule_id}/share-link", status_code=204)
def revoke_share(schedule_id: uuid.UUID, user_id: UserId, db: DB):
    sharing.revoke(db, user_id, schedule_id)


@api.get("/shared/schedules/{token}")
def shared_schedule(token: str, db: DB, request: Request, response: Response, sort: str | None = None,
                    q: str | None = Query(None, max_length=100)):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    access = request.cookies.get(sharing.access_cookie_name(token))
    return _d(sharing.get(db, token, sort, q, access))


@api.post("/shared/schedules/{token}/access", status_code=204)
def unlock_shared(token: str, body: s.ShareCode, db: DB, response: Response):
    """공유 코드 확인. 맞으면 이 링크용 접근 쿠키를 준다 (메신저에서 링크를 열어도 보내지도록 SameSite=Lax)"""
    value = sharing.unlock(db, token, body.code)
    if value is not None:
        response.set_cookie(sharing.access_cookie_name(token), value, httponly=True, secure=COOKIE_SECURE,
                            samesite="lax", path="/", max_age=int(sharing.ACCESS_TTL.total_seconds()))
    response.status_code = 204


@api.put("/wards/me/share-code")
def set_share_code(body: s.ShareCode, user_id: UserId, db: DB):
    return _d(sharing.set_code(db, user_id, body.code))


@api.delete("/wards/me/share-code", status_code=204)
def clear_share_code(user_id: UserId, db: DB):
    sharing.clear_code(db, user_id)


@api.get("/wards/me/dashboard")
def ward_dashboard(yearMonth: str, user_id: UserId, db: DB):  # noqa: N803
    return _d(dashboard.get(db, user_id, yearMonth))
