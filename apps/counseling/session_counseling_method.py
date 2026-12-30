"""회기·예약의 실제 상담 방식.

빈 예약 상담방식은 사례 기본값을 따른다.
회기별 비대면 예외로 만든 예약만 REMOTE를 저장하고, 이후 사례 방식이 바뀌어도 유지한다.
"""

from __future__ import annotations

from django.db.models import Q

from apps.counseling.models import Case, CounselingMethod, SessionCampusException

REMOTE = CounselingMethod.REMOTE
IN_PERSON = CounselingMethod.IN_PERSON


def stored_appointment_method(appointment) -> str:
    return (getattr(appointment, "counseling_method", None) or "").strip()


def appointment_counseling_method(appointment) -> str:
    stored = stored_appointment_method(appointment)
    if stored in (IN_PERSON, REMOTE):
        return stored
    case = getattr(appointment, "case", None)
    if case is None and getattr(appointment, "case_id", None):
        case = (
            Case.objects.filter(pk=appointment.case_id)
            .only("counseling_method")
            .first()
        )
    return (getattr(case, "counseling_method", None) or "").strip()


def appointment_is_remote(appointment) -> bool:
    return appointment_counseling_method(appointment) == REMOTE


def appointment_is_in_person(appointment) -> bool:
    return appointment_counseling_method(appointment) == IN_PERSON


def counseling_method_label(method) -> str:
    return "비대면" if (method or "").strip() == REMOTE else "대면"


def journal_default_counseling_method(case, session_number) -> str:
    """신규 일지 기본값. 유효 예약이 있으면 그 예약 방식, 없으면 회기 예정 방식."""
    from apps.scheduling.models import Appointment, AppointmentStatus

    number = _session_number_or_none(session_number)
    appointment = None
    if number and getattr(case, "pk", None):
        appointment = (
            Appointment.objects.filter(case_id=case.pk, session_number=number)
            .exclude(status=AppointmentStatus.CANCELLED)
            .select_related("case")
            .order_by("-created_at")
            .first()
        )
    return session_counseling_method_for_booking(
        case,
        session_number=number,
        appointment=appointment,
    )


def session_exception_row(case, session_number):
    number = _session_number_or_none(session_number)
    if not number or not getattr(case, "pk", None):
        return None
    return SessionCampusException.objects.filter(
        case_id=case.pk,
        session_number=number,
    ).first()


def session_has_remote_exception(case, session_number) -> bool:
    if (getattr(case, "counseling_method", None) or "").strip() != IN_PERSON:
        return False
    row = session_exception_row(case, session_number)
    return bool(row and (row.counseling_method or "").strip() == REMOTE)


def session_counseling_method_for_booking(
    case,
    session_number=None,
    appointment=None,
) -> str:
    """예약 가능 여부·신규 예약에 쓸 상담 방식.

    이미 있는 예약은 저장된 방식(없으면 사례 방식)을 따른다.
    예약이 없으면 회기 비대면 예외, 없으면 사례 기본 방식이다.
    """
    if appointment is not None and getattr(appointment, "pk", None):
        return appointment_counseling_method(appointment)
    number = session_number
    if number is None and appointment is not None:
        number = getattr(appointment, "session_number", None)
    if session_has_remote_exception(case, number):
        return REMOTE
    return (getattr(case, "counseling_method", None) or "").strip()


def stored_method_for_new_appointment(case, session_number=None) -> str:
    """신규 예약에 저장할 상담 방식. 일반 예약은 비워 사례 방식을 따른다."""
    if (
        (getattr(case, "counseling_method", None) or "").strip() == IN_PERSON
        and session_has_remote_exception(case, session_number)
    ):
        return REMOTE
    return ""


def appointment_allows_case_zoom_fallback(appointment, case) -> bool:
    """일반 비대면 사례만 사례 Zoom URL로 보완한다. 회기 예외 예약은 자기 회의만 쓴다."""
    stored = stored_appointment_method(appointment)
    if stored == REMOTE:
        return False
    if stored == IN_PERSON:
        return False
    case_method = (getattr(case, "counseling_method", None) or "").strip()
    if case_method == IN_PERSON:
        return False
    return True


def empty_appointment_method_q() -> Q:
    return Q(counseling_method="") | Q(counseling_method__isnull=True)


def effective_remote_appointment_q() -> Q:
    return Q(counseling_method=REMOTE) | (
        empty_appointment_method_q() & Q(case__counseling_method=REMOTE)
    )


def effective_in_person_appointment_q() -> Q:
    return Q(counseling_method=IN_PERSON) | (
        empty_appointment_method_q() & Q(case__counseling_method=IN_PERSON)
    )


def effective_remote_zoom_meeting_q() -> Q:
    empty = Q(appointment__counseling_method="") | Q(
        appointment__counseling_method__isnull=True
    )
    return Q(appointment__counseling_method=REMOTE) | (
        empty & Q(appointment__case__counseling_method=REMOTE)
    )


def lock_case_for_session_change(case):
    """예외 저장과 예약 생성이 같은 사례 행에서 만나게 잠근다."""
    return Case.objects.select_for_update().get(pk=case.pk)


def _session_number_or_none(raw):
    if raw is None or raw == "":
        return None
    try:
        number = int(raw)
    except (TypeError, ValueError):
        return None
    if number < 1:
        return None
    return number
