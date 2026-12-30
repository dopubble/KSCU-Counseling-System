from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
from typing import Any, Optional

from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db import transaction
from django.db.models import Count, DateTimeField, Exists, F, OuterRef, Q, QuerySet, Subquery, Window
from django.db.models.functions import Coalesce, RowNumber
from django.utils import timezone

from apps.accounts.models import ClientProfile, CounselorProfile, User, UserRole, UserStatus
from apps.documents.models import SessionMaterial
from apps.scheduling.constants import IN_PERSON_CAMPUS_GURO, IN_PERSON_CAMPUS_JONGNO
from apps.scheduling.models import Appointment, AppointmentStatus
from apps.scheduling.services import create_appointment_request
from apps.sessions_app.models import CounselingJournal, InitialCounselingRecord, TerminationCounselingRecord

from .cancellation_policy import (
    AppointmentOperationError,
    CANCELLATION_LOCK_HOURS,
    EARLY_CLOSE_DAY_CANCEL_THRESHOLD,
    cancel_triggers_session_penalty,
    client_cancel_blocked,
    client_change_blocked,
    is_appointment_in_past,
    is_same_day_as_appointment,
)
from .constants import (
    APPLICATION_COUNSELING_METHOD_BOTH,
    APPLICATION_COUNSELING_METHOD_CHOICES,
    REMOTE_CLIENT_NAMES,
    normalize_weekly_availability,
)
from .models import (
    ApplicationStatus,
    Case,
    CaseStatus,
    CaseTerminationType,
    CounselingApplication,
    CounselingMethod,
    SessionCampusException,
    SessionScheduleChangeRequest,
)

RECORDS_LOCKED_MESSAGE = "최종 제출된 사례입니다. 더 이상 수정할 수 없습니다."


def case_records_are_locked(case) -> bool:
    """기록 최종 제출 여부 — 생성·수정·삭제 잠금 기준."""
    return case is not None and getattr(case, "records_submitted_at", None) is not None


def records_lock_case_for_obj(obj):
    """Admin·관련 객체에서 잠금 대상 Case를 찾습니다."""
    if obj is None:
        return None
    if isinstance(obj, Case):
        return obj
    case = _related_or_none(obj, "case")
    if case is not None:
        return case
    appointment = _related_or_none(obj, "appointment")
    if appointment is not None:
        return _related_or_none(appointment, "case")
    application = _related_or_none(obj, "application")
    if application is not None:
        return _related_or_none(application, "case")
    return None


def _related_or_none(obj, attr):
    try:
        return getattr(obj, attr, None)
    except Exception:
        return None


def assert_case_records_unlocked(case) -> None:
    if case_records_are_locked(case):
        raise PermissionDenied(RECORDS_LOCKED_MESSAGE)


def assert_appointment_case_unlocked(appointment) -> None:
    case = getattr(appointment, "case", None)
    if case is None and getattr(appointment, "case_id", None):
        case = (
            Case.objects.filter(pk=appointment.case_id)
            .only("records_submitted_at")
            .first()
        )
    if case_records_are_locked(case):
        raise AppointmentOperationError("records_locked", RECORDS_LOCKED_MESSAGE)


def annotate_application_sequence(queryset: QuerySet) -> QuerySet:
    """신청일(오래된 순) 기준 연번 1부터 부여."""
    return queryset.annotate(
        application_no=Window(
            expression=RowNumber(),
            order_by=F("created_at").asc(),
        )
    )


def annotate_application_confirmed_at(queryset: QuerySet) -> QuerySet:
    """사례별 최신 확정 예약의 확정 일시(없으면 updated_at)를 주입."""
    confirmed_subq = (
        Appointment.objects.filter(
            case__application_id=OuterRef("pk"),
            status=AppointmentStatus.CONFIRMED,
        )
        .order_by("-confirmed_at", "-updated_at")
        .annotate(
            effective_at=Coalesce(
                F("confirmed_at"),
                F("updated_at"),
                output_field=DateTimeField(),
            )
        )
    )
    return queryset.annotate(
        consultation_confirmed_at=Subquery(confirmed_subq.values("effective_at")[:1])
    )


def annotate_application_has_confirmed(queryset: QuerySet) -> QuerySet:
    """확정(CONFIRMED) 예약 존재 여부."""
    confirmed = Appointment.objects.filter(
        case__application_id=OuterRef("pk"),
        status=AppointmentStatus.CONFIRMED,
    )
    return queryset.annotate(has_confirmed_appointment=Exists(confirmed))


def annotate_application_cancel_flags(queryset: QuerySet) -> QuerySet:
    """취소 대기(CANCEL_PENDING) 예약 존재 여부."""
    cancel_pending = Appointment.objects.filter(
        case__application_id=OuterRef("pk"),
        status=AppointmentStatus.CANCEL_PENDING,
    )
    return queryset.annotate(has_cancel_pending=Exists(cancel_pending))


def get_confirmed_appointment_for_application(
    application: CounselingApplication,
) -> Appointment | None:
    try:
        case = application.case
    except Case.DoesNotExist:
        return None
    return (
        case.appointments.filter(status=AppointmentStatus.CONFIRMED)
        .order_by("-confirmed_at", "-updated_at")
        .first()
    )


def confirmed_appointment_blocks_client_change(
    application: CounselingApplication,
) -> bool:
    """확정 예약 기준 24시간 이내 변경(신청 수정 등) 불가 여부."""
    appointment = get_confirmed_appointment_for_application(application)
    if not appointment:
        return False
    return client_change_blocked(appointment)


@transaction.atomic
def apply_cancel_request_operating_rules(
    case: Case,
    appointment: Appointment,
) -> list[str]:
    """
    취소 요청 접수 시 운영 규칙 적용.
    - 24시간 이내: remaining_sessions 1회 차감
    - 예약 당일: day_of_cancel_count 증가, 3회 이상 조기 종결
    """
    from .emailing import send_early_termination_counselor_notification

    messages: list[str] = []
    case = Case.objects.select_for_update().get(pk=case.pk)

    if cancel_triggers_session_penalty(appointment):
        before = case.remaining_sessions
        consume_counseling_session(case)
        case.refresh_from_db()
        if before != case.remaining_sessions:
            messages.append(
                "상담 예정 24시간 이내 취소로 남은 상담 회기 1회가 차감되었습니다. "
                f"(남은 회기: {case.remaining_sessions} / {case.total_sessions})"
            )

    if is_same_day_as_appointment(appointment):
        case.day_of_cancel_count += 1
        case.save(update_fields=["day_of_cancel_count"])
        messages.append(
            f"예약 당일 취소가 누적되었습니다. (당일 취소 {case.day_of_cancel_count}회)"
        )
        if (
            case.day_of_cancel_count >= EARLY_CLOSE_DAY_CANCEL_THRESHOLD
            and case.status == CaseStatus.ACTIVE
        ):
            close_case_for_early_termination(case)
            send_early_termination_counselor_notification(case)
            messages.append(
                f"당일 취소가 {EARLY_CLOSE_DAY_CANCEL_THRESHOLD}회 이상 누적되어 "
                "상담이 조기 종결되었습니다. 담당 상담사에게 안내 메일을 발송했습니다."
            )

    return messages


@transaction.atomic
def close_case_for_early_termination(case: Case) -> None:
    """당일 취소 누적 등으로 사례·신청을 조기 종결(CLOSED)."""
    now = timezone.now()
    case.status = CaseStatus.CLOSED
    case.closed_at = case.closed_at or now
    case.save(update_fields=["status", "closed_at"])

    application = case.application
    if application.status not in (
        ApplicationStatus.CANCELLED,
        ApplicationStatus.CLOSED,
    ):
        application.status = ApplicationStatus.CLOSED
        application.save(update_fields=["status", "updated_at"])


@transaction.atomic
def request_appointment_cancel(appointment: Appointment, *, cancel_reason: str) -> Appointment:
    """확정 예약에 대한 내담자 취소 요청."""
    assert_appointment_case_unlocked(appointment)
    if appointment.status != AppointmentStatus.CONFIRMED:
        raise ValueError("not_confirmed")

    if client_cancel_blocked(appointment):
        raise AppointmentOperationError(
            "past_appointment",
            "이미 지난 상담 예약은 취소할 수 없습니다.",
        )

    case = Case.objects.select_related("application").get(pk=appointment.case_id)
    rule_messages = apply_cancel_request_operating_rules(case, appointment)
    appointment._cancel_rule_messages = rule_messages  # type: ignore[attr-defined]

    now = timezone.now()
    appointment.status = AppointmentStatus.CANCEL_PENDING
    appointment.cancel_reason = cancel_reason.strip()
    appointment.cancel_requested_at = now
    appointment.save(
        update_fields=["status", "cancel_reason", "cancel_requested_at", "updated_at"]
    )
    return appointment


@transaction.atomic
def withdraw_pending_session_appointment(appointment: Appointment) -> None:
    """내담자 PENDING 예약 요청 철회 — 회기를 예약 전 상태로 되돌림."""
    assert_appointment_case_unlocked(appointment)
    if appointment.status != AppointmentStatus.PENDING:
        raise ValueError("not_pending")

    session_number = appointment.session_number
    case_id = appointment.case_id
    appointment.delete()

    if session_number:
        SessionScheduleChangeRequest.objects.filter(
            case_id=case_id,
            session_number=session_number,
        ).delete()


def _restore_cancel_request_effects(case: Case, appointment: Appointment) -> None:
    """취소 요청 철회·반려 시 요청 접수 때 적용된 회기 차감·당일 취소 카운트 복원."""
    cancel_requested_at = appointment.cancel_requested_at
    scheduled_at = appointment.scheduled_at

    if cancel_requested_at and scheduled_at:
        delta = scheduled_at - cancel_requested_at
        had_session_penalty = (
            timedelta(0) < delta < timedelta(hours=CANCELLATION_LOCK_HOURS)
        )
        if had_session_penalty and case.remaining_sessions < case.total_sessions:
            case.remaining_sessions += 1
            case.save(update_fields=["remaining_sessions"])

        req_local = timezone.localtime(cancel_requested_at)
        sched_local = timezone.localtime(scheduled_at)
        if req_local.date() == sched_local.date() and case.day_of_cancel_count > 0:
            case.day_of_cancel_count -= 1
            case.save(update_fields=["day_of_cancel_count"])


def _ensure_in_person_restore_capacity(appointment: Appointment) -> None:
    """취소 대기를 확정으로 되돌리기 전에 대면 정원을 다시 검사한다."""
    from apps.scheduling.in_person_room_capacity import ensure_in_person_room_capacity
    from apps.scheduling.services import AppointmentServiceError

    try:
        ensure_in_person_room_capacity(appointment)
    except AppointmentServiceError as exc:
        raise AppointmentOperationError("room_full", str(exc)) from exc


@transaction.atomic
def withdraw_appointment_cancel_request(appointment: Appointment) -> Appointment:
    """내담자 취소 요청(CANCEL_PENDING) 철회 — 예약 확정으로 복원."""
    assert_appointment_case_unlocked(appointment)
    if appointment.status != AppointmentStatus.CANCEL_PENDING:
        raise ValueError("not_cancel_pending")

    _ensure_in_person_restore_capacity(appointment)
    case = Case.objects.select_for_update().get(pk=appointment.case_id)
    _restore_cancel_request_effects(case, appointment)

    appointment.status = AppointmentStatus.CONFIRMED
    appointment.cancel_reason = ""
    appointment.cancel_requested_at = None
    appointment.save(
        update_fields=[
            "status",
            "cancel_reason",
            "cancel_requested_at",
            "updated_at",
        ]
    )
    return appointment


@transaction.atomic
def approve_appointment_cancel_request(appointment: Appointment) -> Appointment:
    """상담사: 내담자 취소 요청 승인 — 예약 취소 확정."""
    assert_appointment_case_unlocked(appointment)
    if appointment.status != AppointmentStatus.CANCEL_PENDING:
        raise ValueError("not_cancel_pending")

    now = timezone.now()
    appointment.status = AppointmentStatus.CANCELLED
    appointment.cancelled_at = now
    appointment.save(update_fields=["status", "cancelled_at", "updated_at"])
    return appointment


@transaction.atomic
def cancel_confirmed_appointment_by_counselor(
    appointment: Appointment,
    *,
    cancel_reason: str,
) -> Appointment:
    """상담사: 확정 예약 직접 취소 (내담자 회기 차감·당일 취소 누적 미적용)."""
    assert_appointment_case_unlocked(appointment)
    if appointment.status != AppointmentStatus.CONFIRMED:
        raise AppointmentOperationError(
            "not_confirmed",
            "확정된 예약만 취소할 수 있습니다.",
        )

    reason = (cancel_reason or "").strip()
    if len(reason) < 5:
        raise AppointmentOperationError(
            "cancel_reason_required",
            "취소 사유를 5자 이상 입력해 주세요.",
        )

    if appointment.session_number:
        SessionScheduleChangeRequest.objects.filter(
            case_id=appointment.case_id,
            session_number=appointment.session_number,
        ).delete()

    now = timezone.now()
    appointment.status = AppointmentStatus.CANCELLED
    appointment.cancel_reason = reason
    appointment.cancelled_at = now
    appointment.cancel_requested_at = None
    appointment.save(
        update_fields=[
            "status",
            "cancel_reason",
            "cancelled_at",
            "cancel_requested_at",
            "updated_at",
        ]
    )
    return appointment


@transaction.atomic
def reject_appointment_cancel_request(appointment: Appointment, *, reason: str) -> Appointment:
    """상담사: 내담자 취소 요청 반려 — 예약 확정 유지."""
    assert_appointment_case_unlocked(appointment)
    if appointment.status != AppointmentStatus.CANCEL_PENDING:
        raise ValueError("not_cancel_pending")

    reason = (reason or "").strip()
    if not reason:
        raise AppointmentOperationError("reject_reason_required", "반려 사유를 입력해 주세요.")

    _ensure_in_person_restore_capacity(appointment)
    case = Case.objects.select_for_update().get(pk=appointment.case_id)
    _restore_cancel_request_effects(case, appointment)

    appointment.status = AppointmentStatus.CONFIRMED
    appointment.cancel_reason = ""
    appointment.cancel_requested_at = None
    appointment.save(
        update_fields=[
            "status",
            "cancel_reason",
            "cancel_requested_at",
            "updated_at",
        ]
    )
    appointment._cancel_reject_reason = reason  # type: ignore[attr-defined]
    return appointment


@transaction.atomic
def approve_session_schedule_change_request(
    schedule_request: SessionScheduleChangeRequest,
) -> tuple[Appointment, datetime, str | None]:
    """상담사: 확정 회기 일정 변경 요청 승인."""
    from apps.scheduling.services import (
        AppointmentServiceError,
        reschedule_confirmed_appointment,
    )

    assert_case_records_unlocked(schedule_request.case)

    appointment = schedule_request.appointment
    if appointment is None or appointment.status != AppointmentStatus.CONFIRMED:
        raise AppointmentOperationError(
            "invalid_schedule_change",
            "확정된 예약에 대한 변경 요청만 승인할 수 있습니다.",
        )

    preferred = schedule_request.preferred_datetime
    if not preferred:
        raise AppointmentOperationError(
            "missing_preferred_datetime",
            "변경 희망 일시가 없습니다.",
        )

    old_scheduled_at = appointment.scheduled_at
    try:
        appointment, zoom_warning = reschedule_confirmed_appointment(
            appointment,
            new_scheduled_at=preferred,
        )
    except AppointmentServiceError as exc:
        raise AppointmentOperationError("reschedule_failed", str(exc)) from exc

    SessionScheduleChangeRequest.objects.filter(pk=schedule_request.pk).delete()
    return appointment, old_scheduled_at, zoom_warning


@transaction.atomic
def reject_session_schedule_change_request(
    schedule_request: SessionScheduleChangeRequest,
    *,
    reason: str,
) -> tuple[Appointment, datetime | None]:
    """상담사: 확정 회기 일정 변경 요청 반려 — 기존 일정 유지."""
    assert_case_records_unlocked(schedule_request.case)
    appointment = schedule_request.appointment
    if appointment is None or appointment.status != AppointmentStatus.CONFIRMED:
        raise AppointmentOperationError(
            "invalid_schedule_change",
            "확정된 예약에 대한 변경 요청만 반려할 수 있습니다.",
        )

    reason = (reason or "").strip()
    if not reason:
        raise AppointmentOperationError(
            "reject_reason_required",
            "반려 사유를 입력해 주세요.",
        )

    preferred = schedule_request.preferred_datetime
    SessionScheduleChangeRequest.objects.filter(pk=schedule_request.pk).delete()
    return appointment, preferred


def get_schedule_change_requests_for_counselor(
    case: Case,
) -> list[SessionScheduleChangeRequest]:
    """상담사 사례 상세 — 처리 대기 중인 일정 변경 요청(회기별 최신)."""
    latest = _latest_schedule_change_requests(case)
    pending = [
        req
        for req in latest.values()
        if req.appointment_id
        and req.appointment.status == AppointmentStatus.CONFIRMED
    ]
    return sorted(pending, key=lambda req: (req.session_number, req.created_at))


def count_cancel_pending_appointments(*, use_cache: bool = True) -> int:
    from apps.reports.cache_utils import safe_cache_get, safe_cache_set

    cache_key = "kscu:cancel_pending_count"
    if use_cache:
        cached = safe_cache_get(cache_key)
        if cached is not None:
            return int(cached)
    count = Appointment.objects.filter(status=AppointmentStatus.CANCEL_PENDING).count()
    if use_cache:
        safe_cache_set(cache_key, count, 60)
    return count


def application_has_confirmed_appointment(application: CounselingApplication) -> bool:
    try:
        case = application.case
    except Case.DoesNotExist:
        return False
    return case.appointments.filter(status=AppointmentStatus.CONFIRMED).exists()


def client_can_edit_application(application: CounselingApplication) -> bool:
    if application.status == ApplicationStatus.CANCELLED:
        return False
    try:
        case = application.case
    except Case.DoesNotExist:
        case = None
    if case_records_are_locked(case):
        return False
    if application_has_confirmed_appointment(application):
        return not confirmed_appointment_blocks_client_change(application)
    return True


def client_can_delete_application(application: CounselingApplication) -> bool:
    """매칭·예약 확정 전 접수/매칭대기 신청만 내담자가 삭제 가능."""
    if application.status not in (
        ApplicationStatus.RECEIVED,
        ApplicationStatus.WAITING_MATCH,
    ):
        return False
    if application_has_confirmed_appointment(application):
        return False
    try:
        case = application.case
    except Case.DoesNotExist:
        return True
    if case.counselor_id:
        return False
    blocking_statuses = (
        AppointmentStatus.PENDING,
        AppointmentStatus.SCHEDULED,
        AppointmentStatus.CONFIRMED,
        AppointmentStatus.CANCEL_PENDING,
    )
    return not case.appointments.filter(status__in=blocking_statuses).exists()


def _weekly_tokens_for_form(raw) -> list[str]:
    """저장된 조합만 폼 토큰으로 되돌린다. 예전 독립 선택값은 조합으로 바꾸지 않는다."""
    try:
        normalized = normalize_weekly_availability(raw)
    except ValueError:
        return []
    return [f"{day}:{slot}" for day, slots in normalized.items() for slot in slots]


def build_apply_initial_from_application(
    application: CounselingApplication,
    *,
    user: User | None = None,
) -> dict[str, Any]:
    """상담 신청 폼 pre-fill 데이터."""
    user = user or application.client
    ps = application.preferred_schedule or {}
    initial: dict[str, Any] = {
        "name": user.name,
        "phone": user.phone or "",
        "counseling_types": application.counseling_types or [],
        "reason": application.reason,
        "residence_region": application.residence_region or "",
        "clinical_diagnosis": application.clinical_diagnosis or "",
        "current_medication": application.current_medication or "",
        "occupation": application.occupation or "",
        "counseling_method": _apply_form_counseling_method(application),
        "weekly_availability": _weekly_tokens_for_form(ps.get("weekly_availability")),
        "other_requests": ps.get("other_requests") if isinstance(ps.get("other_requests"), str) else "",
    }

    student_id = ps.get("student_id") or ""
    if not student_id:
        try:
            student_id = user.client_profile.student_id or ""
        except ClientProfile.DoesNotExist:
            student_id = ""
    initial["student_id"] = student_id

    birth_date = ps.get("birth_date") or ""
    if not birth_date:
        try:
            profile = user.client_profile
            birth_date = profile.birth_date.isoformat() if profile.birth_date else ""
        except ClientProfile.DoesNotExist:
            birth_date = ""
    elif hasattr(birth_date, "isoformat"):
        birth_date = birth_date.isoformat()
    if birth_date:
        initial["birth_date"] = date.fromisoformat(birth_date)

    department = ps.get("department") or ""
    if not department:
        try:
            department = user.client_profile.department or ""
        except ClientProfile.DoesNotExist:
            department = ""
    initial["department"] = department

    return initial


def serialize_apply_initial(initial: dict[str, Any]) -> dict[str, Any]:
    """세션 저장용 직렬화."""
    data = dict(initial)
    pref_date = data.get("preferred_date")
    if isinstance(pref_date, date):
        data["preferred_date"] = pref_date.isoformat()
    birth_date = data.get("birth_date")
    if isinstance(birth_date, date):
        data["birth_date"] = birth_date.isoformat()
    pref_time = data.get("preferred_time")
    if isinstance(pref_time, time):
        data["preferred_time"] = pref_time.strftime("%H:%M")
    return data


def deserialize_apply_initial(data: dict[str, Any]) -> dict[str, Any]:
    """세션에서 복원."""
    initial = dict(data)
    pref_date = initial.get("preferred_date")
    if isinstance(pref_date, str):
        initial["preferred_date"] = date.fromisoformat(pref_date)
    birth_date = initial.get("birth_date")
    if isinstance(birth_date, str) and birth_date:
        initial["birth_date"] = date.fromisoformat(birth_date)
    pref_time = initial.get("preferred_time")
    if isinstance(pref_time, str):
        initial["preferred_time"] = datetime.strptime(pref_time, "%H:%M").time()
    return initial


@transaction.atomic
def cancel_application_for_reapply(application: CounselingApplication) -> dict[str, Any]:
    """
    신청을 취소하고 사례·대기 예약을 정리한 뒤, 재신청 폼 initial을 반환.
    """
    if not client_can_edit_application(application):
        if confirmed_appointment_blocks_client_change(application):
            raise ValueError("lock_window")
        raise ValueError("confirmed")

    initial = build_apply_initial_from_application(application)

    application.status = ApplicationStatus.CANCELLED
    application.save(update_fields=["status", "updated_at"])

    try:
        case = application.case
    except Case.DoesNotExist:
        return initial

    now = timezone.now()
    case.appointments.exclude(
        status__in=[AppointmentStatus.CANCELLED, AppointmentStatus.COMPLETED]
    ).update(
        status=AppointmentStatus.CANCELLED,
        cancelled_at=now,
        cancel_reason="내담자 신청 내용 수정",
    )

    if case.status == CaseStatus.ACTIVE:
        case.status = CaseStatus.CLOSED
        case.closed_at = now
        case.zoom_meeting_url = ""
        case.save(update_fields=["status", "closed_at", "zoom_meeting_url"])

    return initial


def get_available_counselors():
    """배정 가능한 상담사 목록 (승인된 상담사 우선)"""
    base_qs = CounselorProfile.objects.filter(
        user__role=UserRole.COUNSELOR,
        user__status=UserStatus.ACTIVE,
    ).select_related("user").order_by("user__name")

    approved = base_qs.filter(is_approved=True)
    if approved.exists():
        return approved
    return base_qs


def get_counselor_active_case_counts():
    """상담사별 진행 중(ACTIVE) 사례 건수 {user_id: count}"""
    rows = (
        Case.objects.filter(status=CaseStatus.ACTIVE, counselor_id__isnull=False)
        .values("counselor_id")
        .annotate(count=Count("id"))
    )
    return {row["counselor_id"]: row["count"] for row in rows}


def _counseling_method_for_client(client) -> str:
    if (getattr(client, "name", "") or "").strip() in REMOTE_CLIENT_NAMES:
        return CounselingMethod.REMOTE
    return CounselingMethod.IN_PERSON


def _apply_form_counseling_method(application: CounselingApplication) -> str:
    """수정 폼에는 신청서에 저장된 선호를 그대로 보여 준다."""
    method = (application.counseling_method or "").strip()
    allowed = {code for code, _label in APPLICATION_COUNSELING_METHOD_CHOICES}
    if method in allowed:
        return method
    return counseling_method_for_application(application)


def counseling_method_for_application(application: CounselingApplication) -> str:
    """사례·예약에 쓸 대면/비대면 값.

    '모두 가능'은 신청 선호만 저장하고 사례 진행 방식으로 복사하지 않는다.
    이미 사례가 있으면 그 대면/비대면 값을 유지한다.
    """
    method = (getattr(application, "counseling_method", None) or "").strip()
    if method in (CounselingMethod.IN_PERSON, CounselingMethod.REMOTE):
        return method
    if method == APPLICATION_COUNSELING_METHOD_BOTH:
        try:
            case = application.case
        except Case.DoesNotExist:
            case = None
        if case and case.counseling_method in (
            CounselingMethod.IN_PERSON,
            CounselingMethod.REMOTE,
        ):
            return case.counseling_method
    return _counseling_method_for_client(application.client)


def resolve_assigned_case_method(
    application: CounselingApplication,
    assigned_method: str | None = None,
) -> str:
    """새 사례에 저장할 대면/비대면 값.

    모두 가능은 관리자가 고른 값만 사용한다. 고르지 않으면 사례를 만들지 않는다.
    """
    method = (application.counseling_method or "").strip()
    if method == APPLICATION_COUNSELING_METHOD_BOTH:
        chosen = (assigned_method or "").strip()
        if chosen not in (CounselingMethod.IN_PERSON, CounselingMethod.REMOTE):
            raise ValueError("대면·비대면 모두 가능한 신청은 실제 상담방식을 선택해 주세요.")
        return chosen
    if method in (CounselingMethod.IN_PERSON, CounselingMethod.REMOTE):
        return method
    return counseling_method_for_application(application)


def default_campus_for_new_case(method: str, campus: str | None = None) -> str:
    """새 대면 사례의 기본 장소. 지정하지 않으면 종로입니다.

    비대면은 빈 값입니다. 예약 화면은 이 값을 아직 사용하지 않습니다.
    """
    if method != CounselingMethod.IN_PERSON:
        return ""
    value = (campus or "").strip()
    if value in (IN_PERSON_CAMPUS_JONGNO, IN_PERSON_CAMPUS_GURO):
        return value
    return IN_PERSON_CAMPUS_JONGNO


def update_case_default_in_person_campus(case: Case, campus: str | None) -> Case:
    """사례의 이후 예약용 기본 장소만 저장한다. 기존 예약은 수정하지 않는다."""
    if case.counseling_method != CounselingMethod.IN_PERSON:
        raise ValueError("비대면 사례에는 기본 상담 장소를 지정하지 않습니다.")
    value = (campus or "").strip()
    if value not in (IN_PERSON_CAMPUS_JONGNO, IN_PERSON_CAMPUS_GURO):
        raise ValueError("기본 상담 장소를 선택해 주세요.")
    if case.default_in_person_campus != value:
        case.default_in_person_campus = value
        case.save(update_fields=["default_in_person_campus"])
    return case


_MUTABLE_SESSION_CAMPUS_STATUSES = frozenset(
    {
        AppointmentStatus.PENDING,
        AppointmentStatus.CONFIRMED,
        AppointmentStatus.SCHEDULED,
    }
)
_FROZEN_SESSION_CAMPUS_STATUSES = frozenset(
    {
        AppointmentStatus.COMPLETED,
        AppointmentStatus.NO_SHOW,
        AppointmentStatus.CANCEL_PENDING,
    }
)
_BLOCKING_SESSION_METHOD_STATUSES = frozenset(
    {
        AppointmentStatus.PENDING,
        AppointmentStatus.CONFIRMED,
        AppointmentStatus.SCHEDULED,
        AppointmentStatus.CANCEL_PENDING,
        AppointmentStatus.COMPLETED,
        AppointmentStatus.NO_SHOW,
    }
)


def _preferred_session_appointment(appointments):
    """같은 회기의 예약 중 장소를 보여줄 한 건. 진행 중인 예약을 완료 기록보다 우선한다."""
    chosen = None
    for appointment in appointments:
        if chosen is None:
            chosen = appointment
            continue
        chosen_open = chosen.status in _MUTABLE_SESSION_CAMPUS_STATUSES
        appointment_open = appointment.status in _MUTABLE_SESSION_CAMPUS_STATUSES
        if appointment_open and not chosen_open:
            chosen = appointment
        elif appointment_open == chosen_open and appointment.created_at >= chosen.created_at:
            chosen = appointment
    return chosen


def _session_method_change_blocked(case: Case, session_number: int) -> str:
    """상담방식을 바꿀 수 없으면 이유를 반환한다. 가능하면 빈 문자열."""
    blocking = Appointment.objects.filter(
        case=case,
        session_number=session_number,
        status__in=_BLOCKING_SESSION_METHOD_STATUSES,
    ).exists()
    if blocking:
        return "예약이 있는 회기의 상담방식은 변경하지 않습니다."
    if CounselingJournal.objects.filter(case=case, session_number=session_number).exists():
        return "상담일지가 있는 회기의 상담방식은 변경하지 않습니다."
    return ""


def describe_session_campuses(case: Case) -> list[dict]:
    """관리자 화면용 회기별 장소. 예약이 있으면 저장된 장소, 없으면 예정 장소다."""
    from apps.counseling.session_counseling_method import appointment_is_remote
    from apps.scheduling.in_person_room_capacity import (
        appointment_in_person_campus,
        campus_for_new_in_person_booking,
        in_person_campus_label,
    )

    default_campus = campus_for_new_in_person_booking(case)
    exceptions = {}
    remote_sessions = set()
    for row in case.session_campus_exceptions.all():
        if (row.counseling_method or "").strip() == CounselingMethod.REMOTE:
            remote_sessions.add(row.session_number)
            continue
        exceptions[row.session_number] = row.in_person_campus
    grouped: dict[int, list] = {}
    for appointment in Appointment.objects.filter(case=case).exclude(
        status=AppointmentStatus.CANCELLED
    ):
        if not appointment.session_number:
            continue
        grouped.setdefault(appointment.session_number, []).append(appointment)
    journal_sessions = set(
        CounselingJournal.objects.filter(case=case).values_list(
            "session_number", flat=True
        )
    )

    rows = []
    campus_options = [
        (IN_PERSON_CAMPUS_JONGNO, "종로캠퍼스"),
        (IN_PERSON_CAMPUS_GURO, "구로캠퍼스"),
    ]
    for number in range(1, (case.total_sessions or 0) + 1):
        appointment = _preferred_session_appointment(grouped.get(number, []))
        exception = exceptions.get(number) or ""
        remote_exception = number in remote_sessions
        appointment_remote = appointment is not None and appointment_is_remote(appointment)
        method_block_reason = ""
        if appointment is not None and appointment.status in _BLOCKING_SESSION_METHOD_STATUSES:
            method_block_reason = "예약이 있는 회기의 상담방식은 변경하지 않습니다."
        elif number in journal_sessions:
            method_block_reason = "상담일지가 있는 회기의 상담방식은 변경하지 않습니다."
        method_editable = not method_block_reason
        campus_frozen = (
            appointment is not None
            and appointment.status in _FROZEN_SESSION_CAMPUS_STATUSES
        ) or appointment_remote
        campus_editable = (not campus_frozen) and (
            method_editable or (appointment is not None and not appointment_remote)
        )
        if appointment_remote or (remote_exception and appointment is None):
            selected = CounselingMethod.REMOTE
            place_label = "비대면"
            place_kind = "실제" if appointment is not None else "예정"
            status_label = (
                appointment.get_status_display() if appointment is not None else "예약 없음"
            )
        elif appointment is not None:
            selected = appointment_in_person_campus(appointment)
            place_kind = "실제"
            place_label = in_person_campus_label(selected)
            status_label = appointment.get_status_display()
        else:
            selected = exception or default_campus
            if selected not in (IN_PERSON_CAMPUS_JONGNO, IN_PERSON_CAMPUS_GURO):
                selected = default_campus
            place_kind = "예정"
            place_label = in_person_campus_label(selected)
            status_label = "예약 없음"
        options = list(campus_options)
        if method_editable:
            options.append((CounselingMethod.REMOTE, "비대면"))
        editable = campus_editable or method_editable
        locked_reason = ""
        if not editable:
            if appointment_remote:
                locked_reason = method_block_reason or "예약이 있는 회기의 상담방식은 변경하지 않습니다."
            elif campus_frozen:
                locked_reason = "완료되었거나 취소 대기 중인 예약은 장소를 바꾸지 않습니다."
            else:
                locked_reason = method_block_reason
        rows.append(
            {
                "session_number": number,
                "place_kind": place_kind,
                "place_label": place_label,
                "selected": selected,
                "is_exception": selected == CounselingMethod.REMOTE
                or selected != default_campus
                or exception not in ("", default_campus),
                "status_label": status_label,
                "editable": editable,
                "method_editable": method_editable,
                "options": options if editable else [],
                "locked_reason": locked_reason,
                "default_label": in_person_campus_label(default_campus),
            }
        )
    return rows


@transaction.atomic
def set_session_in_person_campus(
    case: Case,
    session_number,
    campus: str | None = None,
    *,
    clear: bool = False,
) -> tuple[Appointment | None, bool]:
    """한 회기의 장소만 바꾼다.

    예약이 없으면 예외 장소만 저장한다.
    대기·확정 예약은 상태를 유지한 채 장소만 바꾸고 정원을 검사한다.
    반환값의 두 번째는 예약 장소가 실제로 바뀌었는지다.
    """
    from apps.scheduling.in_person_room_capacity import (
        appointment_in_person_campus,
        campus_for_new_in_person_booking,
        ensure_in_person_room_capacity,
    )
    from apps.counseling.session_counseling_method import (
        appointment_is_remote,
        lock_case_for_session_change,
        session_has_remote_exception,
    )
    from apps.scheduling.services import AppointmentServiceError

    case = lock_case_for_session_change(case)
    if case.counseling_method != CounselingMethod.IN_PERSON:
        raise ValueError("대면 사례만 회기 장소를 지정할 수 있습니다.")
    try:
        number = int(session_number)
    except (TypeError, ValueError):
        raise ValueError("회기를 확인해 주세요.") from None
    if number < 1 or number > (case.total_sessions or 0):
        raise ValueError("해당 사례의 회기 범위 안에서만 장소를 지정할 수 있습니다.")

    default_campus = campus_for_new_in_person_booking(case)
    if clear:
        target = default_campus
    else:
        target = (campus or "").strip()
        if target not in (IN_PERSON_CAMPUS_JONGNO, IN_PERSON_CAMPUS_GURO):
            raise ValueError("상담 장소를 선택해 주세요.")

    appointment = (
        Appointment.objects.select_for_update()
        .filter(case=case, session_number=number)
        .exclude(status=AppointmentStatus.CANCELLED)
        .order_by("created_at")
    )
    appointment = _preferred_session_appointment(list(appointment))
    if appointment is not None and appointment.status in _FROZEN_SESSION_CAMPUS_STATUSES:
        raise ValueError("완료되었거나 취소 대기 중인 예약의 장소는 변경하지 않습니다.")
    if appointment is not None and appointment_is_remote(appointment):
        raise ValueError("비대면으로 지정된 회기의 장소는 변경하지 않습니다.")
    if session_has_remote_exception(case, number):
        blocked = _session_method_change_blocked(case, number)
        if blocked:
            raise ValueError(blocked)

    changed = False
    if appointment is not None and appointment_in_person_campus(appointment) != target:
        appointment.in_person_campus = target
        try:
            ensure_in_person_room_capacity(appointment)
        except AppointmentServiceError:
            raise
        appointment.save(update_fields=["in_person_campus", "updated_at"])
        changed = True

    if target == default_campus:
        SessionCampusException.objects.filter(case=case, session_number=number).delete()
    else:
        SessionCampusException.objects.update_or_create(
            case=case,
            session_number=number,
            defaults={"in_person_campus": target, "counseling_method": ""},
        )
    return appointment, changed


@transaction.atomic
def set_session_remote_method_exception(case: Case, session_number) -> SessionCampusException:
    """대면 사례의 예약 없는 회기만 비대면 예외로 지정한다.

    저장과 예약이 겹치지 않게 사례 행을 잠근다.
    """
    from apps.counseling.session_counseling_method import lock_case_for_session_change

    case = lock_case_for_session_change(case)
    if case.counseling_method != CounselingMethod.IN_PERSON:
        raise ValueError("대면 사례만 회기를 비대면으로 지정할 수 있습니다.")
    try:
        number = int(session_number)
    except (TypeError, ValueError):
        raise ValueError("회기를 확인해 주세요.") from None
    if number < 1 or number > (case.total_sessions or 0):
        raise ValueError("해당 사례의 회기 범위 안에서만 상담방식을 지정할 수 있습니다.")

    Appointment.objects.select_for_update().filter(
        case=case,
        session_number=number,
    ).exists()
    blocked = _session_method_change_blocked(case, number)
    if blocked:
        raise ValueError(blocked)

    SessionCampusException.objects.select_for_update().filter(
        case=case,
        session_number=number,
    ).first()
    exception, _created = SessionCampusException.objects.update_or_create(
        case=case,
        session_number=number,
        defaults={"counseling_method": CounselingMethod.REMOTE, "in_person_campus": ""},
    )
    return exception


def sync_case_counseling_method_from_application(application: CounselingApplication) -> None:
    """신청서 상담 방식을 연결된 사례에 반영."""
    try:
        case = application.case
    except Case.DoesNotExist:
        return
    method = counseling_method_for_application(application)
    if case.counseling_method != method:
        case.counseling_method = method
        case.save(update_fields=["counseling_method"])


@transaction.atomic
def assign_counselor(
    application: CounselingApplication,
    counselor: User,
    *,
    total_sessions: int = 10,
    assigned_method: str | None = None,
    default_in_person_campus: str | None = None,
    training_enrollment=None,
) -> Case:
    """
    상담사 배정: 신청 상태를 진행 중으로 변경하고 활성 사례(Case) 생성·갱신.
    최초 매칭 시 total_sessions·remaining_sessions를 동일 값으로 설정합니다.
    """
    if counselor.role != UserRole.COUNSELOR:
        raise ValueError("선택한 사용자는 상담사가 아닙니다.")
    if application.client.role != UserRole.CLIENT:
        raise ValueError(
            f"내담자({application.client.email}) 계정 역할이 내담자(CLIENT)가 아닙니다. "
            "관리자에게 계정 역할 확인을 요청해 주세요."
        )
    if total_sessions < 1:
        raise ValueError("총 회기 수는 1 이상이어야 합니다.")

    from .training_enrollment import enrollment_for_new_case

    existing = (
        Case.objects.filter(application=application)
        .only("pk", "counselor_id", "training_enrollment_id")
        .first()
    )
    needs_link = (
        existing is None
        or existing.counselor_id != counselor.pk
        or existing.training_enrollment_id is None
    )
    enrollment = (
        enrollment_for_new_case(counselor, training_enrollment) if needs_link else None
    )

    application.status = ApplicationStatus.IN_PROGRESS
    application.save(update_fields=["status", "updated_at"])

    counseling_method = resolve_assigned_case_method(application, assigned_method)
    case, created = Case.objects.get_or_create(
        application=application,
        defaults={
            "client": application.client,
            "counselor": counselor,
            "training_enrollment": enrollment,
            "status": CaseStatus.ACTIVE,
            "total_sessions": total_sessions,
            "remaining_sessions": total_sessions,
            "counseling_method": counseling_method,
            "default_in_person_campus": default_campus_for_new_case(
                counseling_method,
                default_in_person_campus,
            ),
        },
    )
    if not created:
        needs_session_reset = not case.counselor_id or case.total_sessions < 1
        case.counselor = counselor
        case.client = application.client
        if (application.counseling_method or "").strip() != APPLICATION_COUNSELING_METHOD_BOTH:
            case.counseling_method = counseling_method_for_application(application)
        if needs_link:
            case.training_enrollment = enrollment
        if case.status != CaseStatus.ACTIVE:
            case.status = CaseStatus.ACTIVE
            case.closed_at = None
            case.termination_type = ""
        if needs_session_reset:
            case.total_sessions = total_sessions
            case.remaining_sessions = total_sessions
        case.save()

    return case


def _sync_application_closed(case: Case) -> None:
    """사례 종결 시 신청서 상태 동기화 (취소·종결 신청서는 그대로 둠)."""
    application = case.application
    if application.status not in (
        ApplicationStatus.CANCELLED,
        ApplicationStatus.CLOSED,
    ):
        application.status = ApplicationStatus.CLOSED
        application.save(update_fields=["status", "updated_at"])


@transaction.atomic
def close_case_on_termination_record(case: Case) -> bool:
    """
    종결기록지 저장에 의한 조기 종결.
    회기가 남아 있어도 종결하되 remaining_sessions는 실제 잔여 회기 그대로 보존하고,
    이미 종결된 사례는 closed_at을 덮어쓰지 않습니다.
    """
    locked = Case.objects.select_for_update().select_related("application").get(pk=case.pk)
    if locked.status == CaseStatus.CLOSED:
        return False

    locked.status = CaseStatus.CLOSED
    locked.closed_at = locked.closed_at or timezone.now()
    locked.save(update_fields=["status", "closed_at"])

    _sync_application_closed(locked)

    case.status = locked.status
    case.closed_at = locked.closed_at
    return True


@transaction.atomic
def consume_counseling_session(case: Case) -> None:
    """상담 1회 완료 시 남은 회기를 1 차감합니다. 0이 되어도 사례는 닫지 않습니다."""
    locked = Case.objects.select_for_update().get(pk=case.pk)
    if locked.status != CaseStatus.ACTIVE:
        return
    if locked.remaining_sessions <= 0:
        return

    locked.remaining_sessions -= 1
    locked.save(update_fields=["remaining_sessions"])


def finalize_completed_journal(journal) -> None:
    """
    상담일지 최종 저장(임시저장 해제) 시 회기 차감.
    동일 일지에 대해 중복 차감하지 않습니다.
    """
    if journal.is_draft or journal.session_consumed:
        return

    consume_counseling_session(journal.case)
    journal.session_consumed = True
    journal.save(update_fields=["session_consumed"])


SUBMIT_ERROR_NOT_OWNER = "이 사례를 제출할 권한이 없습니다."
SUBMIT_ERROR_ALREADY_SUBMITTED = "이미 최종 제출된 사례입니다."
SUBMIT_ERROR_STATUS_NOT_ALLOWED = "휴지 또는 이관 상태의 사례는 최종 제출할 수 없습니다."
SUBMIT_ERROR_NO_TERMINATION_RECORD = "종결기록지가 작성되지 않았습니다."


def _optional_case_related(case, name):
    try:
        return getattr(case, name)
    except ObjectDoesNotExist:
        return None


def case_operation_label(case) -> str:
    """상담사·수퍼바이저 화면용 운영 상태. DB 상태가 아니다."""
    if case.status == CaseStatus.CLOSED:
        if case.termination_type == CaseTerminationType.NORMAL:
            return "정상종결"
        if case.termination_type == CaseTerminationType.EARLY:
            return "조기종결"
        return "종결"
    if case.status == CaseStatus.ON_HOLD:
        return "휴지"
    if case.status == CaseStatus.TRANSFERRED:
        return "이관"
    record = _optional_case_related(case, "termination_counseling_record")
    completed_termination = record is not None and not record.is_draft
    if completed_termination or case.remaining_sessions == 0:
        return "종결준비"
    return "진행중"


def validate_case_records_submission(user, case: Case) -> list[str]:
    """최종 제출 조건 검사 — 충족하지 못한 사유를 모두 반환합니다."""
    errors: list[str] = []

    if not getattr(user, "is_authenticated", False) or case.counselor_id != user.pk:
        errors.append(SUBMIT_ERROR_NOT_OWNER)

    if case.records_submitted_at is not None:
        errors.append(SUBMIT_ERROR_ALREADY_SUBMITTED)

    if case.status not in (CaseStatus.ACTIVE, CaseStatus.CLOSED):
        errors.append(SUBMIT_ERROR_STATUS_NOT_ALLOWED)

    if not TerminationCounselingRecord.objects.filter(case=case, is_draft=False).exists():
        errors.append(SUBMIT_ERROR_NO_TERMINATION_RECORD)

    draft_count = CounselingJournal.objects.filter(case=case, is_draft=True).count()
    if draft_count:
        errors.append(
            f"임시저장 상태의 상담일지가 {draft_count}건 있습니다. 모두 최종 저장해 주세요."
        )

    return errors


@transaction.atomic
def submit_case_records(case: Case, user) -> tuple[bool, list[str]]:
    """
    상담일지·종결기록지 최종 제출.
    잠금 후 조건을 재검증하므로 중복 클릭·중복 요청은 한 번만 반영됩니다.
    """
    locked = Case.objects.select_for_update().select_related("application").get(pk=case.pk)
    errors = validate_case_records_submission(user, locked)
    if errors:
        return False, errors

    now = timezone.now()
    update_fields = ["records_submitted_at", "records_submitted_by"]
    locked.records_submitted_at = now
    locked.records_submitted_by = user
    if locked.status == CaseStatus.ACTIVE:
        locked.status = CaseStatus.CLOSED
        if locked.termination_type == "":
            locked.termination_type = CaseTerminationType.NORMAL
        if locked.closed_at is None:
            locked.closed_at = now
        update_fields.extend(["status", "termination_type", "closed_at"])
        _sync_application_closed(locked)
    locked.save(update_fields=update_fields)

    case.status = locked.status
    case.termination_type = locked.termination_type
    case.closed_at = locked.closed_at
    case.records_submitted_at = locked.records_submitted_at
    case.records_submitted_by = locked.records_submitted_by
    return True, []


@transaction.atomic
def unsubmit_case_records(case: Case) -> bool:
    """
    관리자 최종 제출 취소.
    사례 상태(CLOSED)와 기존 기록은 유지하고 제출 필드만 비웁니다.
    """
    locked = Case.objects.select_for_update().get(pk=case.pk)
    if locked.records_submitted_at is None:
        return False

    locked.records_submitted_at = None
    locked.records_submitted_by = None
    locked.save(update_fields=["records_submitted_at", "records_submitted_by"])

    case.records_submitted_at = None
    case.records_submitted_by = None
    return True


def reassign_counselor(case: Case, counselor: User, training_enrollment=None) -> Case:
    """기존 사례의 담당 상담사 변경. 이미 연결된 기수는 상담사가 그대로면 유지한다."""
    assert_case_records_unlocked(case)
    if counselor.role != UserRole.COUNSELOR:
        raise ValueError("선택한 사용자는 상담사가 아닙니다.")
    from .training_enrollment import enrollment_for_new_case

    needs_link = case.counselor_id != counselor.pk or case.training_enrollment_id is None
    if needs_link:
        case.training_enrollment = enrollment_for_new_case(counselor, training_enrollment)
    case.counselor = counselor
    case.save(update_fields=["counselor", "training_enrollment"])
    application = case.application
    if application.status in (
        ApplicationStatus.RECEIVED,
        ApplicationStatus.WAITING_MATCH,
        ApplicationStatus.MATCHED,
    ):
        application.status = ApplicationStatus.IN_PROGRESS
        application.save(update_fields=["status", "updated_at"])
    return case


def get_client_home_dashboard(user: User) -> dict[str, Any] | None:
    """
    메인 화면용 내담자 요약.
    진행 중(ACTIVE) 사례·최근 예약(최대 3건)·담당 상담사를 반환합니다.
    """
    if not user.is_authenticated or user.role != UserRole.CLIENT:
        return None

    active_cases = list(
        Case.objects.filter(client=user, status=CaseStatus.ACTIVE)
        .select_related("counselor", "application")
        .order_by("-opened_at")
    )

    if not active_cases:
        return {"has_active_counseling": False}

    case_ids = [case.pk for case in active_cases]
    list_statuses = (
        AppointmentStatus.PENDING,
        AppointmentStatus.CONFIRMED,
        AppointmentStatus.SCHEDULED,
        AppointmentStatus.COMPLETED,
    )
    recent_list = list(
        Appointment.objects.filter(
            case_id__in=case_ids,
            client=user,
            status__in=list_statuses,
        )
        .select_related("case", "case__counselor", "counselor", "zoom_meeting")
        .order_by("-scheduled_at")[:3]
    )

    from apps.scheduling.zoom_links import appointment_zoom_schedule_has_ended

    recent_appointments = []
    for apt in recent_list:
        case = apt.case
        zoom_url = _resolve_appointment_zoom_url(apt, case)
        from apps.counseling.session_counseling_method import appointment_is_remote

        show_zoom = (
            apt.status == AppointmentStatus.CONFIRMED
            and appointment_is_remote(apt)
            and bool(zoom_url)
        )
        zoom_schedule_ended = show_zoom and appointment_zoom_schedule_has_ended(apt)
        recent_appointments.append(
            {
                "scheduled_at": apt.scheduled_at,
                "status": apt.status,
                "status_display": apt.get_status_display(),
                "show_zoom": show_zoom,
                "zoom_schedule_ended": zoom_schedule_ended,
                "zoom_url": "" if zoom_schedule_ended else zoom_url,
                "case_pk": case.pk,
            }
        )

    primary_case = recent_list[0].case if recent_list else active_cases[0]

    counselor = primary_case.counselor
    if counselor:
        counselor_name = counselor.name
        counselor_email = counselor.email
        counselor_photo_url = ""
    else:
        counselor_name = "배정 대기"
        counselor_email = ""
        counselor_photo_url = ""

    return {
        "has_active_counseling": True,
        "counselor_name": counselor_name,
        "counselor_email": counselor_email,
        "counselor_photo_url": counselor_photo_url,
        "case_detail_url": primary_case.pk,
        "recent_appointments": recent_appointments,
        "remaining_sessions": primary_case.remaining_sessions,
        "total_sessions": primary_case.total_sessions,
        "sessions_label": primary_case.sessions_label,
    }


@dataclass(frozen=True)
class CaseSessionCard:
    """사례 상세 화면용 회기 슬롯 카드 (1..total_sessions)."""

    session_number: int
    appointment: Optional[Appointment]
    journal: Optional[CounselingJournal]
    zoom_url: str
    status_code: str
    status_label: str
    materials: tuple[SessionMaterial, ...] = field(default_factory=tuple)
    schedule_change_request: Optional[SessionScheduleChangeRequest] = None
    rejected_appointment: Optional[Appointment] = None
    pending_appointment: Optional[Appointment] = None
    initial_record: Optional[InitialCounselingRecord] = None
    termination_record: Optional[TerminationCounselingRecord] = None
    counselor_assigned: bool = False
    total_sessions: int = 0
    counseling_method: str = CounselingMethod.IN_PERSON
    case_closed: bool = False
    records_submitted: bool = False
    is_current_session: bool = False

    @property
    def has_materials(self) -> bool:
        return bool(self.materials)

    @property
    def in_person_location_label(self) -> str:
        """확정·대기 대면 예약의 캠퍼스. 비대면과 빈 예약은 표시하지 않는다."""
        if self.counseling_method != CounselingMethod.IN_PERSON:
            return ""
        appointment = self.appointment
        if appointment is None or appointment.status in (
            AppointmentStatus.CANCELLED,
            AppointmentStatus.NO_SHOW,
        ):
            return ""
        from apps.scheduling.in_person_floor_display import in_person_place_display_name
        from apps.scheduling.in_person_room_capacity import in_person_campus_label

        display_name = in_person_place_display_name(appointment)
        if display_name:
            return f"대면({display_name})"
        return in_person_campus_label(appointment.in_person_campus)

    @property
    def schedule_change_location_label(self) -> str:
        request = self.schedule_change_request
        if request is None or self.counseling_method != CounselingMethod.IN_PERSON:
            return ""
        raw = (request.preferred_in_person_campus or "").strip()
        if not raw:
            return ""
        from apps.scheduling.in_person_room_capacity import in_person_campus_label

        return in_person_campus_label(raw)

    @property
    def scheduled_datetime(self):
        """상담 예정·요청 일시(화면 표시용)."""
        if self.appointment and self.appointment.status not in (
            AppointmentStatus.CANCELLED,
            AppointmentStatus.NO_SHOW,
        ):
            return self.appointment.scheduled_at
        if (
            self.schedule_change_request
            and self.schedule_change_request.preferred_datetime
        ):
            return self.schedule_change_request.preferred_datetime
        return None

    @property
    def confirmed_datetime(self):
        """하위 호환 — 상담 예정 일시."""
        return self.scheduled_datetime

    @property
    def show_pending_review_actions(self) -> bool:
        """상담사 — 대기 중 예약 확정/반려 버튼."""
        return self.show_counselor_review_buttons

    @property
    def show_counselor_review_buttons(self) -> bool:
        """예약 요청중(REQUESTED) 회기 — 확정/반려 버튼 표시."""
        if self.records_submitted:
            return False
        if self.status_code == "REQUESTED":
            return True
        if self.appointment is None:
            return False
        return self.appointment.status == AppointmentStatus.PENDING

    @property
    def show_counselor_direct_booking(self) -> bool:
        """상담사 — 내담자 신청 없이 일정 입력·확정."""
        if not self.counselor_assigned:
            return False
        if self.records_submitted:
            return False
        if self.status_code in (
            "COMPLETED",
            "NO_SHOW",
            "CONFIRMED",
            "CHANGE_REQUESTED",
            "REQUESTED",
        ):
            return False
        if self.has_session_cancel_pending:
            return False
        if self.show_counselor_schedule_change_review_actions:
            return False
        if self.pending_appointment is not None:
            return False
        if self.appointment is not None and self.appointment.status in (
            AppointmentStatus.PENDING,
            AppointmentStatus.CONFIRMED,
            AppointmentStatus.CANCEL_PENDING,
            AppointmentStatus.COMPLETED,
            AppointmentStatus.NO_SHOW,
        ):
            return False
        if (
            self.is_counselor_direct_cancel_completed
            or self.is_client_cancel_completed
            or self.is_counselor_rejection_notice
        ):
            return True
        if self.status_code == "CANCELLED":
            return False
        return self.show_session_actions

    @property
    def show_counselor_appointment_actions(self) -> bool:
        """상담사 예약 확정/반려 버튼 영역 표시."""
        return self.show_counselor_review_buttons

    @property
    def action_appointment(self):
        """템플릿·API용 — 확정/반려 대상 Appointment."""
        if self.pending_appointment is not None:
            return self.pending_appointment
        if self.appointment is not None and self.appointment.status == AppointmentStatus.PENDING:
            return self.appointment
        return None

    @property
    def pending_request_message(self) -> str:
        return self.requested_reason

    @property
    def requested_reason(self) -> str:
        """회기 예약·일정 변경 요청 시 내담자가 입력한 내용."""
        apt = self.pending_appointment
        if apt is None and self.appointment and self.appointment.status == AppointmentStatus.PENDING:
            apt = self.appointment
        if apt and apt.request_message:
            return apt.request_message.strip()
        if self.schedule_change_request and self.schedule_change_request.message:
            return self.schedule_change_request.message.strip()
        return ""

    @property
    def is_client_cancel_completed(self) -> bool:
        """내담자 취소 요청 → 상담사 승인으로 확정된 회기."""
        apt = self.rejected_appointment
        return bool(apt and apt.cancel_requested_at)

    @property
    def is_counselor_direct_cancel_completed(self) -> bool:
        """상담사가 확정 예약을 직접 취소한 회기."""
        apt = self.rejected_appointment
        if not apt or apt.cancel_requested_at:
            return False
        return bool(apt.confirmed_at)

    @property
    def has_cancel_completed_notice(self) -> bool:
        return self.is_client_cancel_completed or self.is_counselor_direct_cancel_completed

    @property
    def is_counselor_rejection_notice(self) -> bool:
        """상담사가 대기 중 예약을 반려한 회기."""
        apt = self.rejected_appointment
        if not apt or not (apt.cancel_reason or "").strip():
            return False
        if apt.cancel_requested_at or apt.confirmed_at:
            return False
        return True

    @property
    def has_rejection_notice(self) -> bool:
        return self.is_counselor_rejection_notice

    @property
    def has_client_cancel_notice(self) -> bool:
        return self.has_cancel_completed_notice

    @property
    def rejection_reason(self) -> str:
        if self.rejected_appointment and self.rejected_appointment.cancel_reason:
            return self.rejected_appointment.cancel_reason.strip()
        return ""

    @property
    def client_cancel_reason(self) -> str:
        if self.has_cancel_completed_notice and self.rejected_appointment:
            return (self.rejected_appointment.cancel_reason or "").strip()
        return ""

    @property
    def show_session_actions(self) -> bool:
        """자료 첨부 — 완료·취소·노쇼 회기 제외."""
        if self.records_submitted:
            return False
        if self.status_code in ("COMPLETED", "CANCELLED", "NO_SHOW"):
            return False
        if self.appointment and self.appointment.status in (
            AppointmentStatus.COMPLETED,
            AppointmentStatus.CANCELLED,
            AppointmentStatus.NO_SHOW,
        ):
            return False
        return True

    @property
    def show_client_materials_section(self) -> bool:
        """내담자 회기 카드 — 첨부 자료 목록·업로드 영역."""
        if self.has_materials:
            return True
        return self.show_session_actions

    @property
    def is_confirmed(self) -> bool:
        """예약 확정(CONFIRMED) 회기 여부."""
        return (
            self.appointment is not None
            and self.appointment.status == AppointmentStatus.CONFIRMED
        )

    @property
    def schedule_action_label(self) -> str:
        """일정 버튼 명칭 — 확정: 변경, 예약 전·대기: 예약."""
        if self.is_confirmed:
            return "예약일정 변경"
        return "상담일정 예약"

    @property
    def client_status_label(self) -> str:
        """내담자·상담사 상담 상세 회기 상태 배지 문구."""
        if self.has_cancel_completed_notice:
            return "취소 완료"
        if self.has_rejection_notice:
            return "반려"
        labels = {
            "REQUESTED": "예약 요청중",
            "CHANGE_REQUESTED": "일정 변경 요청 중",
            "PLANNED": "예정",
            "COMPLETED": "상담종료",
            "CANCELLED": "취소 완료",
            "REJECTED": "반려",
            "CONFIRMED": "예약 확정",
        }
        return labels.get(self.status_code, self.status_label)

    def confirmed_schedule_has_ended(self, now: datetime | None = None) -> bool:
        """확정 예약의 예정 종료 시각(시작 + 저장된 상담 시간)이 지났으면 True."""
        appointment = self.appointment
        if (
            appointment is None
            or appointment.status != AppointmentStatus.CONFIRMED
            or getattr(appointment, "scheduled_at", None) is None
        ):
            return False
        from apps.scheduling.zoom_capacity import appointment_duration_minutes

        seoul = ZoneInfo("Asia/Seoul")
        start = appointment.scheduled_at
        current = now or timezone.now()
        if timezone.is_naive(start):
            start = timezone.make_aware(start, seoul)
        if timezone.is_naive(current):
            current = timezone.make_aware(current, seoul)
        end = start + timedelta(minutes=appointment_duration_minutes(appointment))
        return end < current

    @property
    def status_badge_label(self) -> str:
        """회기 카드 상태 배지. 빈 문자열이면 배지를 그리지 않는다."""
        if self.status_code == "NO_SHOW":
            return ""
        if self.status_code == "COMPLETED":
            return "상담 완료"
        if self.status_code == "CANCELLED" or self.has_cancel_completed_notice:
            return "예약 취소"
        if self.status_code == "PLANNED":
            return ""
        if self.status_code == "CONFIRMED" and self.confirmed_schedule_has_ended():
            return "예약 종료"
        if self.has_session_cancel_pending:
            return "취소 대기 중"
        return self.client_status_label

    @property
    def status_badge_tone(self) -> str:
        return {
            "예약 확정": "confirmed",
            "예약 종료": "ended",
            "상담 완료": "completed",
            "예약 취소": "cancelled",
            "취소 대기 중": "cancel-pending",
        }.get(self.status_badge_label, "")

    @property
    def show_schedule_change(self) -> bool:
        """일정 변경·예약 요청 — 예정·확정·대기·취소 완료·반려 후 재예약."""
        if self.records_submitted:
            return False
        if self.status_code in ("COMPLETED", "NO_SHOW"):
            return False
        if (
            self.is_client_cancel_completed
            or self.is_counselor_direct_cancel_completed
            or self.is_counselor_rejection_notice
        ):
            return True
        if self.status_code in ("CANCELLED", "REJECTED"):
            return False
        if self.appointment and self.appointment.status in (
            AppointmentStatus.COMPLETED,
            AppointmentStatus.CANCELLED,
            AppointmentStatus.NO_SHOW,
        ):
            return False
        if self.status_code == "PLANNED":
            return True
        if self.appointment and self.appointment.status in (
            AppointmentStatus.CONFIRMED,
            AppointmentStatus.PENDING,
            AppointmentStatus.SCHEDULED,
            AppointmentStatus.CANCEL_PENDING,
        ):
            return True
        return False

    @property
    def schedule_change_blocked(self) -> bool:
        """확정·기타 비대기 예약 — 24시간 이내·이미 지난 경우 변경 불가."""
        if not self.appointment:
            return False
        if self.appointment.status == AppointmentStatus.PENDING:
            return False
        return client_change_blocked(self.appointment)

    @property
    def confirmed_actions_blocked(self) -> bool:
        """확정 회기 일정 변경·취소 — 24시간 이내·이미 지난 예약."""
        if not self.is_confirmed or not self.appointment:
            return False
        return client_change_blocked(self.appointment)

    @property
    def has_session_cancel_pending(self) -> bool:
        return (
            self.appointment is not None
            and self.appointment.status == AppointmentStatus.CANCEL_PENDING
        )

    @property
    def show_counselor_cancel_review_actions(self) -> bool:
        """상담사 — 취소 요청 승인/반려."""
        if self.records_submitted:
            return False
        return self.has_session_cancel_pending

    @property
    def show_counselor_direct_cancel(self) -> bool:
        """상담사 — 확정 예약 직접 취소 (과거 일정 포함)."""
        if self.records_submitted:
            return False
        if not self.counselor_assigned or not self.is_confirmed:
            return False
        if self.has_session_cancel_pending:
            return False
        return True

    @property
    def show_counselor_direct_reschedule(self) -> bool:
        """상담사 — 확정 회기 일정 변경 (과거 일정 포함)."""
        if not self.counselor_assigned or not self.is_confirmed:
            return False
        if self.records_submitted:
            return False
        if self.has_session_cancel_pending:
            return False
        if self.status_code in ("COMPLETED", "NO_SHOW"):
            return False
        if self.appointment and self.appointment.status in (
            AppointmentStatus.COMPLETED,
            AppointmentStatus.NO_SHOW,
        ):
            return False
        return True

    @property
    def show_counselor_schedule_change_review_actions(self) -> bool:
        """상담사 — 확정 회기 일정 변경 요청 승인/반려."""
        if self.records_submitted:
            return False
        return (
            self.status_code == "CHANGE_REQUESTED"
            and self.schedule_change_request is not None
            and self.is_confirmed
        )

    @property
    def schedule_change_preferred_datetime(self):
        if self.schedule_change_request:
            return self.schedule_change_request.preferred_datetime
        return None

    @property
    def schedule_change_requested_at(self):
        if self.schedule_change_request:
            return self.schedule_change_request.created_at
        return None

    @property
    def confirmed_appointment_datetime(self):
        """확정 예약의 현재(기존) 일시."""
        if self.appointment and self.appointment.status == AppointmentStatus.CONFIRMED:
            return self.appointment.scheduled_at
        return None

    @property
    def cancel_request_reason(self) -> str:
        if not self.has_session_cancel_pending or not self.appointment:
            return ""
        return (self.appointment.cancel_reason or "").strip()

    @property
    def cancel_requested_at(self):
        if self.has_session_cancel_pending and self.appointment:
            return self.appointment.cancel_requested_at
        return None

    @property
    def show_pending_session_actions(self) -> bool:
        """예약 요청 중 회기 — 일정 수정·요청 철회."""
        if self.records_submitted:
            return False
        if self.has_session_cancel_pending:
            return False
        if self.status_code != "REQUESTED":
            return False
        if self.appointment is None:
            return False
        return self.appointment.status == AppointmentStatus.PENDING

    @property
    def show_confirmed_session_actions(self) -> bool:
        """예약 확정 회기 — 일정 변경·취소 요청 버튼."""
        if self.records_submitted:
            return False
        if not self.is_confirmed:
            return False
        if self.has_session_cancel_pending:
            return False
        if self.status_code == "CHANGE_REQUESTED":
            return False
        return True

    @property
    def show_schedule_change_booking(self) -> bool:
        """미확정·취소 완료·반려 후 — 상담일정 예약 버튼."""
        if self.show_pending_session_actions:
            return False
        if (
            self.is_client_cancel_completed
            or self.is_counselor_direct_cancel_completed
            or self.is_counselor_rejection_notice
        ):
            return True
        return self.show_schedule_change and not self.is_confirmed

    @property
    def show_zoom(self) -> bool:
        return (
            self.appointment is not None
            and self.appointment.status == AppointmentStatus.CONFIRMED
            and self.counseling_method == CounselingMethod.REMOTE
            and bool(self.zoom_url)
        )

    @property
    def zoom_schedule_ended(self) -> bool:
        """확정 회기 중 예약 날짜가 오늘보다 이전인 경우. 버튼은 남기고 접속만 막는다."""
        if not self.show_zoom:
            return False
        from apps.scheduling.zoom_links import appointment_zoom_schedule_has_ended

        return appointment_zoom_schedule_has_ended(self.appointment)

    @property
    def zoom_launch_url(self) -> str:
        """화면·응답에 넣을 참가 URL. 종료된 회기는 빈 문자열."""
        if self.zoom_schedule_ended:
            return ""
        return self.zoom_url

    @property
    def show_zoom_host_key_help(self) -> bool:
        """상담사 — Claim Host 안내 (비대면 확정 회기 + 호스트 키 설정 시)."""
        from apps.scheduling.utils import is_zoom_host_key_configured

        return self.show_zoom and is_zoom_host_key_configured()

    @property
    def zoom_host_key(self) -> str:
        from apps.scheduling.utils import get_zoom_host_key

        if not self.show_zoom_host_key_help:
            return ""
        return get_zoom_host_key()

    @property
    def show_counselor_journal(self) -> bool:
        """
        상담사: 내담자 매칭(담당 배정) 후 일지 작성·열람.
        최종 제출 후에는 열람만 가능합니다.
        """
        if not self.counselor_assigned:
            return False
        if self.records_submitted:
            return bool(self.journal and not self.journal.is_draft)
        return True

    @property
    def counselor_journal_label(self) -> str:
        if self.journal and not self.journal.is_draft:
            return "상담일지 보기"
        return "상담일지 작성"

    @property
    def show_initial_record(self) -> bool:
        """상담사: 1회기에서 초기상담 기록지 작성·열람 (매칭 후, 최종 제출 후에는 열람만)."""
        if self.session_number != 1 or not self.counselor_assigned:
            return False
        if self.records_submitted:
            return bool(self.initial_record and not self.initial_record.is_draft)
        return True

    @property
    def initial_record_label(self) -> str:
        if self.initial_record and not self.initial_record.is_draft:
            return "초기상담 기록지 보기"
        if self.initial_record:
            return "초기상담 기록지 이어쓰기"
        return "초기상담 기록지 작성"

    @property
    def show_termination_record(self) -> bool:
        """상담사: 마지막 회기에서 종결기록지 작성·열람 (매칭 후)."""
        if not self.counselor_assigned or self.total_sessions < 1:
            return False
        if self.session_number != self.total_sessions:
            return False
        if self.records_submitted:
            return bool(self.termination_record and not self.termination_record.is_draft)
        return True

    @property
    def termination_record_label(self) -> str:
        if self.termination_record and not self.termination_record.is_draft:
            return "종결기록지 보기"
        if self.termination_record:
            return "종결기록지 이어쓰기"
        return "종결기록지 작성"

    @property
    def counselor_can_update_status(self) -> bool:
        if self.records_submitted:
            return False
        if self.appointment is None:
            return False
        return self.appointment.status in (
            AppointmentStatus.CONFIRMED,
            AppointmentStatus.COMPLETED,
        )

    @property
    def counselor_status_form_value(self) -> str:
        if not self.appointment:
            return "PLANNED"
        if self.appointment.status == AppointmentStatus.COMPLETED:
            return "COMPLETED"
        if self.appointment.status == AppointmentStatus.CONFIRMED:
            return "CONFIRMED"
        return self.appointment.status


def _session_status_for_appointment(
    appointment: Optional[Appointment],
    *,
    schedule_change_request: Optional[SessionScheduleChangeRequest] = None,
) -> tuple[str, str]:
    if appointment is None:
        if schedule_change_request:
            return "REQUESTED", "예약 요청 중"
        return "PLANNED", "예정"
    status = appointment.status
    if status == AppointmentStatus.COMPLETED:
        return "COMPLETED", "완료"
    if status == AppointmentStatus.CANCELLED:
        return "CANCELLED", "취소"
    if status == AppointmentStatus.NO_SHOW:
        return "NO_SHOW", "노쇼"
    if status == AppointmentStatus.CONFIRMED:
        if schedule_change_request:
            return "CHANGE_REQUESTED", "일정 변경 요청 중"
        return "CONFIRMED", "예약 확정"
    if status == AppointmentStatus.PENDING:
        return "REQUESTED", "예약 요청 중"
    if status == AppointmentStatus.CANCEL_PENDING:
        return status, appointment.get_status_display()
    if status == AppointmentStatus.SCHEDULED:
        return "SCHEDULED", "예약"
    return status, appointment.get_status_display()


def _map_appointments_to_sessions(
    appointments: list[Appointment],
    total: int,
    journals_by_appointment: dict,
) -> dict[int, Appointment]:
    """예약을 회기 번호에 매핑 — session_number · 일지 회차 · 빈 슬롯 순."""
    by_session: dict[int, Appointment] = {}
    unassigned: list[Appointment] = []

    for apt in appointments:
        if apt.session_number and 1 <= apt.session_number <= total:
            key = apt.session_number
            if key not in by_session:
                by_session[key] = apt
            else:
                unassigned.append(apt)
            continue
        journal = journals_by_appointment.get(apt.pk)
        if journal and 1 <= journal.session_number <= total:
            key = journal.session_number
            if key not in by_session:
                by_session[key] = apt
            else:
                unassigned.append(apt)
            continue
        unassigned.append(apt)

    for apt in unassigned:
        for session_num in range(1, total + 1):
            if session_num not in by_session:
                by_session[session_num] = apt
                break
    return by_session


def _latest_schedule_change_requests(case: Case) -> dict[int, SessionScheduleChangeRequest]:
    """회기별 최신 일정 변경 요청."""
    requests: dict[int, SessionScheduleChangeRequest] = {}
    for req in SessionScheduleChangeRequest.objects.filter(case=case).select_related(
        "appointment", "client"
    ).order_by(
        "-created_at"
    ):
        if req.session_number not in requests:
            requests[req.session_number] = req
    return requests


def _resolve_pending_appointment_for_session(
    session_number: int,
    active_appointments: list[Appointment],
    appointment_by_session: dict[int, Appointment],
) -> Optional[Appointment]:
    """회기별 대기(PENDING) Appointment — session_number·매핑 모두 확인."""
    for apt in active_appointments:
        if apt.status != AppointmentStatus.PENDING:
            continue
        if apt.session_number == session_number:
            return apt
    mapped = appointment_by_session.get(session_number)
    if mapped and mapped.status == AppointmentStatus.PENDING:
        return mapped
    return None


def _is_zoom_host_url(url: str) -> bool:
    from apps.scheduling.zoom_links import is_zoom_host_url

    return is_zoom_host_url(url)


def _resolve_appointment_zoom_url(
    appointment: Optional[Appointment],
    case: Case,
) -> str:
    from apps.scheduling.zoom_links import resolve_appointment_zoom_join_url

    return resolve_appointment_zoom_join_url(appointment, case)


def _session_card_counseling_method(case, session_number, appointment) -> str:
    from apps.counseling.session_counseling_method import (
        session_counseling_method_for_booking,
    )

    return session_counseling_method_for_booking(
        case,
        session_number=session_number,
        appointment=appointment,
    )


def build_case_session_cards(case: Case) -> list[CaseSessionCard]:
    """
    사례의 total_sessions만큼 회기 슬롯(1..N)을 생성하고,
    기존 Appointment·일지 데이터를 회차에 매핑합니다.

    Appointment는 회기별로 내담자가 예약 신청할 때마다 1건씩 생성되므로,
    확정 시점에 N개를 미리 만들지 않습니다.
    """
    total = case.total_sessions or 0
    if total < 1:
        return []

    appointments = list(
        Appointment.objects.filter(case=case)
        .select_related("counselor", "zoom_meeting")
        .order_by("scheduled_at", "created_at")
    )
    journals_by_appointment = {
        j.appointment_id: j
        for j in CounselingJournal.objects.filter(
            case=case,
            is_draft=False,
            appointment_id__isnull=False,
        )
    }
    journals_by_number = {
        j.session_number: j
        for j in CounselingJournal.objects.filter(case=case, is_draft=False)
    }
    initial_record = None
    try:
        initial_record = case.initial_counseling_record
    except InitialCounselingRecord.DoesNotExist:
        pass
    termination_record = None
    try:
        termination_record = case.termination_counseling_record
    except TerminationCounselingRecord.DoesNotExist:
        pass
    counselor_assigned = bool(case.counselor_id)

    rejected_by_session: dict[int, Appointment] = {}
    active_appointments: list[Appointment] = []
    for apt in appointments:
        if apt.status == AppointmentStatus.CANCELLED:
            if apt.cancel_reason and apt.session_number:
                sn = apt.session_number
                if sn not in rejected_by_session:
                    rejected_by_session[sn] = apt
            continue
        active_appointments.append(apt)

    appointment_by_session = _map_appointments_to_sessions(
        active_appointments, total, journals_by_appointment
    )
    schedule_requests_by_session = _latest_schedule_change_requests(case)

    appointment_id_to_session = {
        apt.pk: session_num for session_num, apt in appointment_by_session.items()
    }
    materials_by_session: dict[int, list[SessionMaterial]] = {
        n: [] for n in range(1, total + 1)
    }
    seen_material_ids: set = set()
    for material in SessionMaterial.objects.filter(
        Q(case=case) | Q(appointment__case=case),
        is_shared=False,
    ).select_related("uploaded_by", "appointment").order_by("-created_at"):
        session_num = material.session_number
        if not session_num and material.appointment_id:
            session_num = appointment_id_to_session.get(material.appointment_id)
        if not session_num or session_num not in materials_by_session:
            continue
        if material.pk in seen_material_ids:
            continue
        seen_material_ids.add(material.pk)
        materials_by_session[session_num].append(material)

    cards: list[CaseSessionCard] = []
    for session_number in range(1, total + 1):
        appointment = appointment_by_session.get(session_number)
        pending_appointment = _resolve_pending_appointment_for_session(
            session_number,
            active_appointments,
            appointment_by_session,
        )
        if appointment is None and pending_appointment:
            appointment = pending_appointment
        journal = journals_by_number.get(session_number)
        if appointment and not journal:
            journal = journals_by_appointment.get(appointment.pk)
        schedule_request = schedule_requests_by_session.get(session_number)
        rejected = rejected_by_session.get(session_number)
        if appointment is None and rejected:
            rejected_appointment = rejected
        else:
            rejected_appointment = None
        status_code, status_label = _session_status_for_appointment(
            appointment,
            schedule_change_request=schedule_request,
        )
        if appointment is None and rejected_appointment:
            if (
                rejected_appointment.cancel_requested_at
                or rejected_appointment.confirmed_at
            ):
                status_code, status_label = "CANCELLED", "취소 완료"
            elif (rejected_appointment.cancel_reason or "").strip():
                status_code, status_label = "REJECTED", "반려"
            else:
                status_code, status_label = "CANCELLED", "취소"
        cards.append(
            CaseSessionCard(
                session_number=session_number,
                appointment=appointment,
                journal=journal,
                initial_record=initial_record if session_number == 1 else None,
                termination_record=termination_record if session_number == total else None,
                counselor_assigned=counselor_assigned,
                total_sessions=total,
                counseling_method=_session_card_counseling_method(
                    case,
                    session_number,
                    appointment,
                ),
                case_closed=case.status == CaseStatus.CLOSED,
                records_submitted=case.records_submitted_at is not None,
                zoom_url=_resolve_appointment_zoom_url(appointment, case)
                if appointment
                else "",
                status_code=status_code,
                status_label=status_label,
                materials=tuple(materials_by_session.get(session_number, [])),
                schedule_change_request=schedule_request,
                rejected_appointment=rejected_appointment,
                pending_appointment=pending_appointment,
            )
        )
    return mark_current_session_cards(cards)


def _appointment_date_in_seoul(appointment: Appointment) -> date | None:
    start = getattr(appointment, "scheduled_at", None)
    if start is None:
        return None
    seoul = ZoneInfo("Asia/Seoul")
    if timezone.is_naive(start):
        start = timezone.make_aware(start, seoul)
    return start.astimezone(seoul).date()


def mark_current_session_cards(
    cards: list[CaseSessionCard],
    *,
    now: datetime | None = None,
) -> list[CaseSessionCard]:
    """
    예약이 확정되고 예약일이 오늘(Asia/Seoul)인 회기 카드를 강조한다.

    시각은 보지 않는다. 취소·다른 날짜·종결 사례는 강조하지 않는다.
    당일 확정 예약이 여러 건이면 각각 표시한다.
    """
    if not cards or any(card.case_closed for card in cards):
        return [replace(card, is_current_session=False) if card.is_current_session else card for card in cards]
    seoul = ZoneInfo("Asia/Seoul")
    current = now or timezone.now()
    if timezone.is_naive(current):
        current = timezone.make_aware(current, seoul)
    today = current.astimezone(seoul).date()
    marked: list[CaseSessionCard] = []
    for card in cards:
        appointment = card.appointment
        is_today = bool(
            appointment is not None
            and appointment.status == AppointmentStatus.CONFIRMED
            and _appointment_date_in_seoul(appointment) == today
        )
        if card.is_current_session == is_today:
            marked.append(card)
        else:
            marked.append(replace(card, is_current_session=is_today))
    return marked


class CounselorSessionCardView:
    """상담사 회기 카드 + 확정/반려용 PENDING Appointment 연결."""

    __slots__ = ("_card", "action_appointment", "cohort_journals")

    def __init__(
        self,
        card: CaseSessionCard,
        action_appointment: Optional[Appointment] = None,
        cohort_journals=(),
    ):
        self._card = card
        self.action_appointment = action_appointment
        self.cohort_journals = tuple(cohort_journals or ())

    def __getattr__(self, name: str):
        return getattr(self._card, name)

    @property
    def show_counselor_materials_section(self) -> bool:
        """상담사 회기 카드 — 첨부 자료·액션 버튼 영역."""
        if self.has_materials:
            return True
        return self.show_session_actions

    @property
    def show_counselor_session_toolbar(self) -> bool:
        """자료/과제 버튼 행 — 모든 회기에 표시."""
        return True

    @property
    def zoom_url(self) -> str:
        """상담사 입장 — join_url + Claim Host (start_url 미사용)."""
        from apps.scheduling.zoom_links import resolve_appointment_zoom_counselor_url

        appointment = self.appointment
        if appointment is None:
            return self._card.zoom_url
        return resolve_appointment_zoom_counselor_url(appointment, appointment.case)

    @property
    def show_zoom_host_key_help(self) -> bool:
        if not self.show_zoom:
            return False
        from apps.scheduling.utils import is_zoom_host_key_configured
        from apps.scheduling.zoom_links import appointment_counselor_host_key

        override = appointment_counselor_host_key(self.appointment)
        if override:
            return True
        return is_zoom_host_key_configured()

    @property
    def zoom_host_key(self) -> str:
        from apps.scheduling.utils import get_zoom_host_key
        from apps.scheduling.zoom_links import appointment_counselor_host_key

        override = appointment_counselor_host_key(self.appointment)
        if override:
            return override
        if not self.show_zoom_host_key_help:
            return ""
        return get_zoom_host_key()

    @property
    def show_counselor_appointment_actions(self) -> bool:
        if self.action_appointment is not None:
            return True
        return self._card.show_counselor_appointment_actions

    @property
    def show_initial_record(self) -> bool:
        return self._card.show_initial_record

    @property
    def initial_record(self):
        return self._card.initial_record

    @property
    def initial_record_label(self) -> str:
        return self._card.initial_record_label

    @property
    def show_termination_record(self) -> bool:
        return self._card.show_termination_record

    @property
    def termination_record(self):
        return self._card.termination_record

    @property
    def termination_record_label(self) -> str:
        return self._card.termination_record_label

    @property
    def has_cohort_journals(self) -> bool:
        return bool(self.cohort_journals)


def build_case_session_cards_cached(case: Case) -> list[CaseSessionCard]:
    """동일 요청·동일 Case 인스턴스에서 회기 카드 빌드를 한 번만 수행."""
    cache_attr = "_kscu_session_cards_cache"
    cached = getattr(case, cache_attr, None)
    if cached is None:
        cached = build_case_session_cards(case)
        setattr(case, cache_attr, cached)
    return cached


def build_counselor_session_views(
    case: Case,
    *,
    prebuilt_cards: list[CaseSessionCard] | None = None,
    cohort_journals_by_session: dict | None = None,
) -> list[CounselorSessionCardView]:
    """상담사 사례 상세 — 회기 카드에 PENDING Appointment를 확실히 연결."""
    cohort_journals_by_session = cohort_journals_by_session or {}
    cards = prebuilt_cards or build_case_session_cards(case)
    pending_apts = list(
        case.appointments.filter(status=AppointmentStatus.PENDING).order_by(
            "session_number", "scheduled_at", "created_at"
        )
    )
    pending_by_session: dict[int, Appointment] = {}
    for apt in pending_apts:
        if apt.session_number and apt.session_number not in pending_by_session:
            pending_by_session[apt.session_number] = apt

    unscoped_pending = [apt for apt in pending_apts if not apt.session_number]
    needs_link = [
        card
        for card in cards
        if card.status_code == "REQUESTED"
        and not (
            card.action_appointment
            or card.pending_appointment
            or pending_by_session.get(card.session_number)
        )
    ]
    for apt in unscoped_pending:
        if not needs_link:
            break
        card = needs_link.pop(0)
        pending_by_session[card.session_number] = apt

    views: list[CounselorSessionCardView] = []
    for card in cards:
        action_apt = (
            card.pending_appointment
            or card.action_appointment
            or pending_by_session.get(card.session_number)
        )
        if action_apt is None and card.status_code == "REQUESTED":
            for apt in pending_apts:
                if apt.session_number == card.session_number:
                    action_apt = apt
                    break
        if action_apt is None and card.status_code == "REQUESTED":
            action_apt = repair_orphan_session_request(case, card)
            if action_apt:
                pending_by_session[card.session_number] = action_apt
        views.append(
            CounselorSessionCardView(
                card,
                action_apt,
                cohort_journals=cohort_journals_by_session.get(card.session_number, ()),
            )
        )
    return views


def sync_orphan_session_requests(
    case: Case,
    cards: list[CaseSessionCard] | None = None,
) -> None:
    """일정 변경 요청만 있는 회기 → PENDING Appointment 동기화."""
    if not SessionScheduleChangeRequest.objects.filter(case=case).exists():
        return
    cards = cards or build_case_session_cards(case)
    for card in cards:
        repair_orphan_session_request(case, card)


def repair_orphan_session_request(
    case: Case, card: CaseSessionCard
) -> Optional[Appointment]:
    """
    SessionScheduleChangeRequest만 있고 Appointment가 없을 때 PENDING 예약 생성.
    (화면 '예약 요청중' ↔ Admin Appointment 불일치 복구)
    """
    if card.status_code != "REQUESTED":
        return None
    existing = Appointment.objects.filter(
        case=case,
        session_number=card.session_number,
        status=AppointmentStatus.PENDING,
    ).first()
    if existing:
        return existing
    schedule_request = card.schedule_change_request
    if not schedule_request or not schedule_request.preferred_datetime:
        return None
    client = schedule_request.client or case.client
    message = (schedule_request.message or "").strip()
    appointment = create_appointment_request(
        case=case,
        client=client,
        scheduled_at=schedule_request.preferred_datetime,
        session_number=card.session_number,
        request_message=message,
        notify=False,
    )
    SessionScheduleChangeRequest.objects.filter(
        case=case,
        session_number=card.session_number,
    ).delete()
    return appointment


def get_case_shared_materials(case: Case):
    """사례 게시판 글 (상담사·관리자 작성, is_shared=True)."""
    return list(
        SessionMaterial.objects.filter(
            case=case,
            is_shared=True,
        )
        .exclude(uploaded_by__role=UserRole.CLIENT)
        .select_related("uploaded_by")
        .order_by("-created_at")
    )


def user_can_manage_board(user, case: Case) -> bool:
    """게시판 작성·수정·삭제 권한 (담당 상담사·관리자)."""
    if not user.is_authenticated:
        return False
    if user.is_superuser or user.role == UserRole.ADMIN:
        return True
    return user.role == UserRole.COUNSELOR and case.counselor_id == user.pk
