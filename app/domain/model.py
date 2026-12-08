"""근무표 도메인 모델. 프레임워크(FastAPI·DB)에 의존하지 않는다 (CLAUDE.md 아키텍처 원칙)."""
import calendar
from dataclasses import dataclass, field, replace
from datetime import date
from enum import StrEnum


class Duty(StrEnum):
    """COM-03. 셀의 None은 미배정이며 O와 구분한다."""
    D = "D"
    E = "E"
    N = "N"
    O = "O"
    AL = "AL"
    ED = "ED"

    @property
    def is_work(self) -> bool:
        return self in (Duty.D, Duty.E, Duty.N, Duty.ED)


class Role(StrEnum):
    """COM-01 권한 역할. 계정이 아니라 병동 소속의 속성이다."""
    HEAD_NURSE = "HEAD_NURSE"
    NURSE = "NURSE"


class Gender(StrEnum):
    """월 O 목표의 +1(보건휴가)은 여성만 받는다"""
    FEMALE = "FEMALE"
    MALE = "MALE"


class StaffType(StrEnum):
    """직종. 권한(Role)·배정 역할(DutyRole)과 분리한다."""
    NURSE = "NURSE"
    NURSING_ASSISTANT = "NURSING_ASSISTANT"


class DutyRole(StrEnum):
    """NUR-05 배정 규칙용 속성. 권한(Role)과 별개."""
    CHARGE = "CHARGE"
    PRECEPTOR = "PRECEPTOR"
    NEW = "NEW"
    GENERAL = "GENERAL"
    NIGHT_ONLY = "NIGHT_ONLY"  # 기존 저장 데이터용. 배정과 표시에서는 GENERAL로 처리한다.

    @property
    def rotation_role(self) -> "DutyRole":
        return DutyRole.GENERAL if self in (DutyRole.PRECEPTOR, DutyRole.NIGHT_ONLY) else self


class NurseStatus(StrEnum):
    ACTIVE = "ACTIVE"
    PREGNANT = "PREGNANT"
    ON_LEAVE = "ON_LEAVE"
    RETIRED = "RETIRED"


class ScheduleStatus(StrEnum):
    """COM-04"""
    DRAFT = "DRAFT"
    GENERATING = "GENERATING"
    CONFIRMED = "CONFIRMED"
    ARCHIVED = "ARCHIVED"


class RequestType(StrEnum):
    """REQ: 연차 / 희망 오프 / 희망 근무를 하나의 리소스로 통합"""
    ANNUAL_LEAVE = "ANNUAL_LEAVE"
    PREFERRED_OFF = "PREFERRED_OFF"
    PREFERRED_SHIFT = "PREFERRED_SHIFT"


class RequestStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


class AccountStatus(StrEnum):
    ACTIVE = "ACTIVE"
    DISABLED = "DISABLED"
    WITHDRAWN = "WITHDRAWN"  # 계정 탈퇴. 개인정보는 지우고 행만 남김


class GenerationStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    STOPPED = "STOPPED"
    NO_SOLUTION = "NO_SOLUTION"
    FAILED = "FAILED"


class Severity(StrEnum):
    HARD = "HARD"
    SOFT = "SOFT"


class NotificationType(StrEnum):
    """REQ-06"""
    SCHEDULE_CONFIRMED = "SCHEDULE_CONFIRMED"
    SCHEDULE_CANCELLED = "SCHEDULE_CANCELLED"
    REQUEST_RESULT = "REQUEST_RESULT"
    MEMBERSHIP_APPROVED = "MEMBERSHIP_APPROVED"
    MEMBERSHIP_REJECTED = "MEMBERSHIP_REJECTED"
    DUTY_REMINDER = "DUTY_REMINDER"
    LOCK_TAKEN_OVER = "LOCK_TAKEN_OVER"
    MEMBER_LEFT = "MEMBER_LEFT"
    MEMBER_JOINED = "MEMBER_JOINED"  # 초대 코드로 승인 없이 가입 → 수간호사에게 알림
    MEMBER_UNLINKED = "MEMBER_UNLINKED"  # 수간호사가 계정 연결을 해제 → 그 계정에게 알림


class Preset(StrEnum):
    """RULE-05"""
    STANDARD = "STANDARD"
    MINIMAL = "MINIMAL"


@dataclass(frozen=True)
class RuleSetting:
    enabled: bool
    severity: Severity
    parameters: dict = field(default_factory=dict)


SENIOR_ROLES = frozenset({DutyRole.CHARGE})  # 프리셉터는 직급이 아니다. 기존 선택 규칙 호환용


@dataclass(frozen=True)
class Rules:
    """규칙 코드별 설정. 생성기와 검증기가 같은 파라미터와 심각도를 사용한다."""
    settings: dict[str, RuleSetting]

    def setting(self, code: str) -> RuleSetting:
        """나중에 카탈로그에 추가된 규칙은 저장된 설정이 없을 수 있다 → 카탈로그 기본값"""
        if code in self.settings:
            return self.settings[code]
        from app.domain.rule_catalog import CATALOG
        d = CATALOG[code]
        return RuleSetting(d.enabled, Severity(d.severity), dict(d.params))

    def enabled(self, code: str) -> bool:
        return self.setting(code).enabled

    def enforced(self, code: str) -> bool:
        return self.enabled(code) and self.setting(code).severity == Severity.HARD

    def parameter(self, code: str, key: str):
        return self.setting(code).parameters[key]

    def severity_for(self, code: str) -> Severity:
        return self.setting(code).severity

    @staticmethod
    def preset(p: Preset, d: int, e: int, n: int) -> "Rules":
        from copy import deepcopy
        from app.domain.rule_catalog import CATALOG, MINIMAL_OFF
        return Rules({code: RuleSetting(definition.enabled and not (p == Preset.MINIMAL and code in MINIMAL_OFF),
                                        Severity(definition.severity),
                                        {"D": d, "E": e, "N": n} if code == "COVERAGE" else deepcopy(definition.params))
                      for code, definition in CATALOG.items()})

    def required(self, duty: Duty) -> int:
        return self.settings["COVERAGE"].parameters.get(duty, 0)


@dataclass(frozen=True)
class Violation:
    """SCH-06 위반 단위. nurse_id가 None이면 병동 단위(커버리지) 위반."""
    severity: Severity
    rule_id: str
    nurse_id: object | None
    date: date | None
    current: Duty | None
    message: str

    @property
    def key(self) -> str:
        """확정 시 소프트 위반 확인(acknowledge)에 쓰는 안정적인 식별 문자열"""
        return f"{self.rule_id}|{self.nurse_id}|{self.date}|{self.current}"


@dataclass(frozen=True)
class NurseInfo:
    """규칙 검증·생성에 필요한 간호사 정보만 담은 순수 모델"""
    id: object  # UUID (테스트에서는 int)
    name: str
    duty_role: DutyRole
    status: NurseStatus
    affiliation_start: date
    affiliation_end: date | None = None
    preceptees: frozenset = frozenset()
    role: Role = Role.NURSE
    career_months: int = 0
    is_preceptor: bool = False
    skill_level: int = 3  # 숙련도 1~5 (SKILL_MIX)
    staff_type: StaffType = StaffType.NURSE
    gender: Gender = Gender.FEMALE

    def __post_init__(self):
        if self.duty_role == DutyRole.NIGHT_ONLY:
            object.__setattr__(self, "duty_role", DutyRole.GENERAL)

    @property
    def weekday_only(self) -> bool:
        return self.role == Role.HEAD_NURSE or self.duty_role == DutyRole.CHARGE

    def affiliated(self, d: date) -> bool:
        return self.affiliation_start <= d and (self.affiliation_end is None or d <= self.affiliation_end)


Cells = dict[object, dict[date, Duty]]


@dataclass(frozen=True)
class Roster:
    """
    한 달 근무표의 검증·생성 입력.
    cells: 간호사 id -> 날짜 -> 듀티 (없으면 미배정)
    wish_offs / wish_duties: 승인된 희망 오프 / 희망 근무
    before: 이전 달 근무 (읽기 전용). 연속 야간·연속 근무·N→D를 월 경계 너머로 이어 세기 위함
    """
    month: date  # 그 달 1일
    nurses: list[NurseInfo]
    cells: Cells
    rules: Rules
    off_target: int
    wish_offs: dict[object, set[date]] = field(default_factory=dict)
    wish_duties: Cells = field(default_factory=dict)
    before: Cells = field(default_factory=dict)
    holidays: frozenset[date] = frozenset()
    off_carry: dict[object, int] = field(default_factory=dict)  # 간호사 id -> 확정된 지난달에 못 쓰고 이월된 O 수
    daily_staffing: dict[date, dict[str, int]] = field(default_factory=dict)

    def required(self, duty: Duty, day: date) -> int:
        return self.daily_staffing.get(day, {}).get(duty, self.rules.required(duty))

    def days(self) -> list[date]:
        n = calendar.monthrange(self.month.year, self.month.month)[1]
        return [self.month.replace(day=i) for i in range(1, n + 1)]

    def cell(self, nurse_id: int, d: date) -> Duty | None:
        src = self.before if d < self.month else self.cells
        return src.get(nurse_id, {}).get(d)

    def wish_duty(self, nurse_id: int, d: date) -> Duty | None:
        return self.wish_duties.get(nurse_id, {}).get(d)

    def with_cells(self, cells: Cells) -> "Roster":
        return replace(self, cells=cells)
