# 11/13 백엔드 기능 계약

## 간호사·간호조무사 관리

- 간호사 등록·수정·목록 응답에 `staffType`을 제공한다.
  - `NURSE`: 간호사
  - `NURSING_ASSISTANT`: 간호조무사
- `GET /wards/me/nurses?staffType=NURSING_ASSISTANT`로 직종을 필터링한다.
- 간호조무사는 인력 관리 및 대시보드 직종 집계에 남는다. 근무표 행·셀·생성·공유·엑셀 및 근무표 통계에서는 제외한다.
- 간호조무사의 `dutyRole`은 `GENERAL`만 허용한다.

단건 추가는 최신 프론트 폼에 맞춰 간호사의 `dutyRole`, `isPreceptor`, `preceptorOf`를 받는다.
간호조무사는 이 입력을 생략할 수 있으며 서버가 `GENERAL`, 프리셉터 아님으로 처리한다. 프론트 호환을 위해
`skillLevel`을 받을 수 있지만 신규 등록 숙련도에는 사용하지 않는다. 초기 숙련도는 전체 경력 3개월 이하이면 1,
4~6개월이면 2, 그보다 경력이 길어도 병동 소속 3개월 이내이면 2, 나머지는 3으로 서버가 자동 설정한다.

엑셀 등록 양식은 단건 추가 폼처럼 총 경력을 `년`과 `개월`로 나눠 입력한다. 간호사 행에는 직급과
프리셉터 여부를 입력하고, 간호조무사 행은 두 칸을 비운다. 숙련도·소속 종료일·담당 신입은 받지 않는다.
실제 업로드 테스트 파일은
`docs/samples/nurse-import-test.xlsx`에 있다.

## 근무표

- `PATCH /wards/me/schedules/{scheduleId}/forced-offs`

```json
{
  "baseVersion": 3,
  "reason": "인력 운영 조정",
  "cells": [{"nurseId": "UUID", "date": "2026-12-03"}]
}
```

수간호사만 호출할 수 있고 초안 셀을 `O`로 지정한다. 커버리지 등 발생한 위반은 응답에 그대로 포함하며
감사 로그에 `FORCED_OFF_ASSIGNED`로 기록한다.

확정된 전월에 사용하지 못한 O는 기존 구현대로 다음 달 개인별 `offCarry`와 `offTarget`에 반영한다.

## 공유 링크 검색

`GET /shared/schedules/{token}?q=김간호`는 이름에 검색어가 포함된 인원과 해당 인원의 셀만 반환한다.
검색 결과도 읽기 전용이며 공개 응답에는 민감한 인사 정보가 포함되지 않는다.

## 대시보드

`GET /wards/me/dashboard?yearMonth=2026-12`는 수간호사 전용이다. 그래프에서 바로 사용할 수 있도록 다음을 반환한다.

- 직종별·재직 상태별 인원
- 듀티별 총 배정 수
- 일자·듀티별 필요/실제 인원과 충족 상태
- 전체 OFF 목표·배정·잔여·이월 수
- 개인별 D/E/N/O/AL/ED와 잔여·이월 OFF

해당 월 근무표가 없어도 인력 현황과 빈 통계 구조를 반환한다.

## 진행 상태와 OFF 이월 (11/30 테스트 반영)

- 생성 시작 및 완화안 재실행의 `202` 응답은 `QUEUED` 상태와 작업 ID를 반환한다. `GET /wards/me/generations/{jobId}`에서 `RUNNING`, 경과 시간, 최종 결과를 조회한다. 백엔드는 중간 퍼센트를 추정하지 않는다.
- 근무표 응답의 `status`는 진행 중 `GENERATING`이고 `activeGenerationJobId`로 해당 작업을 다시 찾을 수 있다. 편집·확정·중복 생성은 `409 GENERATION_ALREADY_RUNNING`으로 차단된다. 완료, 실패, 중단 후에는 `DRAFT`로 돌아간다.
- 근무표 및 공유 조회의 `nurseCount`는 해당 월 전체 간호사 행 수(수간호사 포함)다. 공유 조회에서 이름으로 검색해도 전체 인원 수를 반환한다.
- 확정 시 간호사별 미사용 OFF를 기록한다. 다음 달을 미리 만들어 두었더라도 이전 달을 확정하면 다음 조회와 생성부터 반영한다. 확정 취소하면 이전 달 이월분이 빠지고 재확정하면 다시 계산한다.

## 자동 생성 전 인원 부족 차단 (11/23 미팅)

`POST /wards/me/schedules/{scheduleId}/generations`는 지금 인원으로 하루 필요 인원(D/E/N)을 한 달 내내
채울 수 없으면 생성하지 않고 `422 STAFFING_SHORTAGE`를 돌려준다. 필요 인원을 낮추는 대신 모자란 인원을 알린다.

```json
{"error": {"code": "STAFFING_SHORTAGE",
  "message": "지금 인원으로는 하루 필요 인원을 채울 수 없습니다. 간호사 약 2명이 더 필요합니다",
  "details": {"shortDays": 32, "nursesNeeded": 2, "supply": 420, "demand": 452, "surplus": -32,
              "current": {"D": 7, "E": 5, "N": 4}, "recommended": {"D": 5, "E": 5, "N": 3}}}}
```

- `supply`: 교대 간호사(차지·수간호사·간호조무사·휴직자 제외)의 한 달 근무 가능일 합 = 소속 일수 − O 목표 − AL/ED 칸
- `demand`: 하루 필요 인원 × 일수 − 평일 D 고정 인원(차지 등)이 메우는 D
- `shortDays` = `demand − supply`, `nursesNeeded` = `shortDays ÷ (일수 − O 목표)` 올림
- 월 전체 근무일 부족 계산은 `GET /wards/me/schedules/{id}/staffing-recommendation`과 같다.
- 월 야간 수요를 채우기 어려우면 생성 오류의 `details.nightShortage`와 `POST /wards/me/schedules/{id}/generation-preflight`의 `nightShortage`에 `requiredNights`, `availableNights`, `missingNights`가 들어간다. 소속 기간, 고정 근무, 활성화된 월 야간 상한을 반영해 계산한 최대 배정 가능량과 날짜별 최소 인원 합계를 비교한다. 월 전체 근무일이 충분해도 야간만 부족하면 경고할 수 있다.

수간호사가 경고를 보고도 만들겠다고 하면 요청 본문에 `"allowShortage": true`를 넣어 다시 보낸다. 이때는 기존처럼
가장 나은 결과를 만들며, 모자란 날은 하단 인원 행에 미달로 남는다. 규칙 완화 재실행(`/relaxations`)은 확인 없이 진행한다.
골라서 다시 짜기(`fixedCells`)도 같은 API라 인원이 모자란 달에는 `allowShortage`가 필요하다.

### OFF 개수 (기존 규칙 유지)

개인별 OFF 목표가 다른 것은 규칙대로다. 근무표 통계의 `offTarget`, `offCarry`로 이유를 보여 줄 수 있다.

- 일반 간호사: 주말 ∪ 공휴일 날짜 수 + 1 (+ 확정된 지난달에 못 쓴 O `offCarry`)
- 차지·수간호사(평일 D 고정): 주말 ∪ 공휴일 날짜 수 (주5일)
- 중도 소속: 소속 일수에 비례

수간호사의 초안 조회와 셀 변경 응답에는 `excessOffGroups`가 들어간다. 개인별 목표를 넘긴 대상의
`nurseId`, `name`, `excessCount`, `dates`(입력된 OFF 날짜)를 반환한다. 자동 생성 전에도 고정 OFF의 같은 정보를 받을 수 있다.
`convertToAnnualLeave`에는 실제 연차로 확인한 날짜만 보낸다. 간호사별 초과 수보다 많거나 고정 OFF에 없는 날짜, 중복 날짜는 거절한다.
이미 생성된 초안의 선택 날짜는 기존 셀 수정 API로 `AL`을 입력한다.
월 OFF를 넘기는 셀 수정·강제 OFF·자동 생성 입력·초안 확정은 `422 EXCESS_OFF_CONFIRMATION`으로 중단한다.
실제 연차의 날짜를 확인해 다시 저장할 수 있다. 사전 점검의 `offLimitShortfall`은 모든 정원을 채워도 초과가 발생하는 경우의 최소 조정 칸 수다.
월 통계의 `O`는 그 달 소속 기간 안의 일반 OFF 칸만 집계한다. 월간·주간 화면에서 월 사용 OFF에 같은 범위를 적용한다.

`GET .../staffing-recommendation`에서 `surplus`가 양수면 `surplusRecommended`를 함께 제공한다. 한 달 여유 근무일
범위에서 기본 D/E 정원에 넣을 수 있는 값을 제안하며, N과 날짜별 예외를 유지한다. 추천은 자동 저장하거나 자동 생성에 적용하지 않는다.
자동 생성 전에도 `POST .../generation-preflight`에서 `staffingSurplus`로 `estimatedExcessOffs`, 현재 정원, 추천 정원을 받을 수 있다.
고정 휴무·연차를 반영한 월간 추정치이며, 개인별 근무 패턴과 이월에 따라 실제 초과 수는 달라질 수 있다.
정원 추천과 생성 사전 점검은 `surplusAfterRecommendation`에 기본 정원 적용 후 남는 예상 초과 OFF 수,
`dailyStaffingRecommended`에 데이를 한 명 더 배정할 여유가 있는 날짜별 정원 후보를 제공한다.
고정 휴무와 기존 날짜별 정원을 고려하며, 추천 후보는 저장하기 전에는 적용되지 않는다.

고정 OFF 또는 연차가 있는 근무표는 정원과 신입 야간 지원을 먼저 맞춘 뒤 배정 품질을 개선한다.
월 OFF 목표를 전원에게 충족하면 정원이 부족한 경우에도 야간 회복·연속 근무 제약을 적용하고,
사용하지 못한 OFF는 확정 시 기존 규칙에 따라 이월한다.

## 날짜별 D/E/N 정원

병동 D/E/N 설정과 날짜별 예외는 각 교대의 **정원**이다. 자동 생성과 대체 생성 모두 정원을 넘기지 않는다.
연차·교육과 고정 셀을 보존하며, 해당 월의 한도까지 OFF를 배정한다.

- 날짜별 예외를 저장할 때는 기존 요청의 `minimum` 필드에 정원을 보낸다. 생략된 교대는 병동 기본값을 사용한다.
- 고정 근무가 정원을 넘으면 사전 검사에 `fixedStaffingExcess` 배열을 반환한다. 항목은 `date`, `dutyCode`, `assignedCount`, `requiredCount`를 포함한다. 생성은 `422 FIXED_STAFFING_EXCESS`로 멈추며, 초과 셀을 수정하거나 고정을 해제한 뒤 재시도한다.
- 수동으로 배정한 초안의 초과는 필수 위반 `COVERAGE_EXCESS`로 표시하며 확정 전에 해결해야 한다. 인원 미달은 기존 확인 흐름을 사용한다.
- 모든 정원을 충족한 근무표의 추가 OFF는 권장 경고로 표시한다. 개인 OFF 목표 및 다음 달 이월 계산은 기존대로 유지한다.

커버리지 응답(`GET .../coverage`, 셀 수정 응답의 `coverage`)이 바뀌었다.

| 필드 | 뜻 |
| --- | --- |
| `requiredCount` | 그날 교대 정원. 화면 아랫줄 "실제/정원"의 분모 |
| `minimumCount` | 같은 정원. 기존 클라이언트 호환용 필드 |
| `status` | `requiredCount` 기준 UNDER/MET/OVER |

엑셀 내보내기 아랫줄도 `실제/정원`으로 나온다.

## 성별과 월 OFF 목표 (11/30)

- 간호사 등록·수정·목록 응답에 `gender`(`FEMALE` | `MALE`)를 제공한다. 등록 시 빼면 `FEMALE`. 기존 행도 `FEMALE`.
- 일반 간호사 월 O 목표 = 주말 ∪ 공휴일 날짜 수 + 1, **+1은 여성만**. 남성은 주말 ∪ 공휴일 날짜 수.
- 수간호사·차지는 주말·공휴일이 모두 O이고, 여성이면 +1을 평일 하루 O로 쓴다 (평일은 D 또는 O, 평일 O가 목표를 넘으면 OFF_TARGET 위반).
- 간호사 엑셀 양식 마지막 열에 `성별`(여성/남성, 필수)을 추가했다. 예전 9열 양식은 `missingHeaders: ["성별"]`로 거절된다.
- `NIGHT_REST`(나이트 3일 연속 후 다음 날 OFF 1일)는 잠긴 HARD 규칙이다. 끄거나 완화할 수 없고(409 `RULE_CONFLICT`), 예전에 꺼 둔 병동도 켜진 것으로 적용한다. "나이트 3번당 오프 +1" 대신 쓴다.
- 화면에서 월 OFF 목표를 직접 입력하는 칸은 없앴다. `PATCH /wards/me/off-targets/{ym}`은 예전 수동값을 `targetCount: null`로 되돌릴 때만 쓴다.

## 자동 생성의 야간 회복 기준

- `NIGHT_RECOVERY`가 켜진 병동에서는 연속 야간 2일 이상이 끝난 뒤 휴무 두 칸(O 또는 AL)을 확보한다. 교육(ED)은 근무이며, 지난달 말 배정도 함께 본다. 기존 수기·고정 배정은 유지하고 부족한 회복은 기본값인 SOFT 경고로 보고한다.
- 자동 생성의 일반 교대 데이·이브닝은 각각 기본 4연속까지 배정하며, 지난달 말도 이어 센다. 기존 수기·고정 칸의 초과는 기본 SOFT 경고로 보고한다. 수간호사·차지의 평일 D에는 데이 4연속 제한을 적용하지 않는다.
- 일반 교대 간호사의 혼합 5연속과 임의의 연속 7일 중 6일 이상 근무에는 감점을 준다. 이 횟수는 피로도 기준이며 실근로시간은 별도로 확인한다.
- 야간 전담 신규 지정은 종료한다. 기존 야간 전담 기록은 표시와 생성에서 일반 교대로 해석하며, 야간은 소속 기간과 고정 근무를 반영한 배정 가능 일수에 비례해 분배한다.
- 휴무 두 칸은 근무표에서 확인할 수 있는 회복 기준이다. 실제 48시간 회복, 교대 사이 11시간 연속 휴식과 주간 실근로시간은 교대별 시작·종료, 휴게 및 연장근로 기록으로 확인한다. 근로기준법 제59조의 11시간 기준은 근로시간·휴게 특례 적용 시 해당한다. [보건복지부 야간근무 가이드라인](https://www.kha.or.kr/kha_home/notice_list.do?articleNo=41545&attachNo=362527&mode=download) · [근로기준법 제59조](https://www.law.go.kr/법령/근로기준법/제59조)

## 지난달 확정 → 다음 달 생성 (11/30)

- 지난달 근무표가 있고 확정(CONFIRMED/ARCHIVED) 전이면 `POST /wards/me/schedules`와 자동 생성이 409 `PREVIOUS_MONTH_NOT_CONFIRMED` (`details.yearMonth`).
- 이월 O는 지난달을 확정할 때 저장된다(`confirmed_off_carry`). 이 규칙 전에 먼저 만들어 둔 다음 달 초안도 지난달을 확정하면 목표에 이월이 반영되므로, 그 뒤 자동 생성을 다시 돌리면 된다.
