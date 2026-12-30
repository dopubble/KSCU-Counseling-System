"""대면 상담실 동시 예약 용량 — 상담실 수만큼 겹치는 확정 예약 제한."""

from __future__ import annotations

from datetime import datetime, timedelta

from apps.counseling.models import CounselingMethod
from apps.counseling.session_counseling_method import (
    appointment_is_in_person,
    effective_in_person_appointment_q,
    session_counseling_method_for_booking,
)
from apps.reports.appointment_calendar import _calendar_localtime, _intervals_overlap
from apps.scheduling.constants import (
    IN_PERSON_CAMPUS_CAPACITY,
    IN_PERSON_CAMPUS_GURO,
    IN_PERSON_CAMPUS_JONGNO,
    IN_PERSON_CAMPUS_LABELS,
)
from apps.scheduling.models import Appointment, AppointmentStatus, InPersonCampus
from apps.scheduling.remote_zoom_capacity import appointment_duration_minutes

IN_PERSON_ROOM_CAPACITY_FULL_MESSAGE = (
    "해당 시간대는 종로캠퍼스 대면 상담실 예약이 마감되었습니다. 다른 시간을 선택해 주세요."
)
IN_PERSON_GURO_ROOM_CAPACITY_FULL_MESSAGE = (
    "해당 시간대는 구로캠퍼스 대면 상담실 예약이 마감되었습니다. 다른 시간을 선택해 주세요."
)


def normalize_in_person_campus(raw) -> str:
    """비어 있거나 알 수 없는 값은 종로캠퍼스. 구로로 적힌 값만 구로다."""
    value = (raw or "").strip()
    if value == IN_PERSON_CAMPUS_GURO:
        return IN_PERSON_CAMPUS_GURO
    return IN_PERSON_CAMPUS_JONGNO


def campus_for_new_in_person_booking(case, session_number=None) -> str:
    """신규 대면 예약 장소.

    그 회기에 예외 장소가 있으면 예외를 쓴다.
    없으면 사례 기본 장소이고, 기본 장소도 비어 있으면 종로다.
    """
    if getattr(case, "counseling_method", "") != CounselingMethod.IN_PERSON:
        return IN_PERSON_CAMPUS_JONGNO
    number = _session_number_or_none(session_number)
    if number and getattr(case, "pk", None):
        from apps.counseling.models import SessionCampusException

        exception = (
            SessionCampusException.objects.filter(case_id=case.pk, session_number=number)
            .values("in_person_campus", "counseling_method")
            .first()
        )
        if exception and (exception.get("counseling_method") or "").strip() == CounselingMethod.REMOTE:
            return IN_PERSON_CAMPUS_JONGNO
        campus = (exception or {}).get("in_person_campus") if exception else ""
        if campus:
            return normalize_in_person_campus(campus)
    value = (getattr(case, "default_in_person_campus", "") or "").strip()
    if value == IN_PERSON_CAMPUS_GURO:
        return IN_PERSON_CAMPUS_GURO
    return IN_PERSON_CAMPUS_JONGNO


def campus_for_booking(case, appointment=None, session_number=None) -> str | None:
    """예약 가능 여부를 판단할 캠퍼스.

    기존 예약이 있으면 그 회기에 저장된 장소다.
    아직 예약이 없으면 회기 예외 장소, 없으면 사례 기본 장소다.
    """
    if appointment is not None and getattr(appointment, "pk", None):
        if not appointment_is_in_person(appointment):
            return None
        return appointment_in_person_campus(appointment)
    number = session_number
    if number is None and appointment is not None:
        number = getattr(appointment, "session_number", None)
    if session_counseling_method_for_booking(case, number, appointment) != CounselingMethod.IN_PERSON:
        return None
    return campus_for_new_in_person_booking(case, number)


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


def in_person_campus_label(raw) -> str:
    return IN_PERSON_CAMPUS_LABELS[normalize_in_person_campus(raw)]


def in_person_room_full_message(campus: str | None = None) -> str:
    if normalize_in_person_campus(campus) == IN_PERSON_CAMPUS_GURO:
        return IN_PERSON_GURO_ROOM_CAPACITY_FULL_MESSAGE
    return IN_PERSON_ROOM_CAPACITY_FULL_MESSAGE


def in_person_room_capacity_limit(campus: str | None = None) -> int:
    return IN_PERSON_CAMPUS_CAPACITY[normalize_in_person_campus(campus)]


def appointment_in_person_campus(appointment: Appointment) -> str:
    return normalize_in_person_campus(getattr(appointment, "in_person_campus", ""))


def filter_confirmed_in_person_by_campus(queryset, campus: str | None):
    """구로만 구로로 센다. 그 외 확정 대면 예약은 모두 종로다."""
    if normalize_in_person_campus(campus) == IN_PERSON_CAMPUS_GURO:
        return queryset.filter(in_person_campus=InPersonCampus.GURO)
    return queryset.exclude(in_person_campus=InPersonCampus.GURO)


def count_overlapping_confirmed_in_person(
    *,
    scheduled_at: datetime,
    duration_minutes: int,
    exclude_appointment_id=None,
    campus: str | None = None,
) -> int:
    """겹치는 확정 대면 예약 수. 캠퍼스별로 따로 센다."""
    start = _calendar_localtime(scheduled_at)
    end = start + timedelta(minutes=duration_minutes)

    peers = Appointment.objects.filter(
        effective_in_person_appointment_q(),
        status=AppointmentStatus.CONFIRMED,
    )
    peers = filter_confirmed_in_person_by_campus(peers, campus)
    if exclude_appointment_id:
        peers = peers.exclude(pk=exclude_appointment_id)

    count = 0
    for appointment in peers.iterator():
        peer_start = _calendar_localtime(appointment.scheduled_at)
        peer_end = peer_start + timedelta(
            minutes=appointment_duration_minutes(appointment)
        )
        if _intervals_overlap(start, end, peer_start, peer_end):
            count += 1
    return count


def check_in_person_room_capacity(
    appointment: Appointment,
    *,
    scheduled_at: datetime | None = None,
    duration_minutes: int | None = None,
    exclude_appointment_id=None,
) -> tuple[bool, str]:
    """대면 예약이 상담실 동시 용량 내인지 확인."""
    if not appointment_is_in_person(appointment):
        return True, ""

    campus = appointment_in_person_campus(appointment)
    limit = in_person_room_capacity_limit(campus)
    if limit <= 0:
        return True, ""

    when = scheduled_at or appointment.scheduled_at
    duration = (
        duration_minutes
        if duration_minutes is not None
        else appointment_duration_minutes(appointment)
    )
    exclude = (
        exclude_appointment_id
        if exclude_appointment_id is not None
        else appointment.pk
    )
    overlap_count = count_overlapping_confirmed_in_person(
        scheduled_at=when,
        duration_minutes=duration,
        exclude_appointment_id=exclude,
        campus=campus,
    )
    if overlap_count >= limit:
        return False, in_person_room_full_message(campus)
    return True, ""


# PostgreSQL 트랜잭션 자문 잠금. 예약 행이 없어도 같은 캠퍼스 검사를 직렬화한다.
_IN_PERSON_CAPACITY_LOCK_NAMESPACE = 1482182739


def lock_in_person_campus_capacity(campus: str | None) -> None:
    """같은 캠퍼스의 대면 정원 검사를 트랜잭션 끝까지 직렬화한다.

    PostgreSQL은 pg_advisory_xact_lock을 쓴다. 확정 예약이 없는 시간에도
    두 상담사의 마지막 좌석 확정이 동시에 통과하지 않는다.
    """
    from django.db import connection

    if connection.vendor != "postgresql":
        return
    normalized = normalize_in_person_campus(campus)
    campus_key = 2 if normalized == IN_PERSON_CAMPUS_GURO else 1
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            [_IN_PERSON_CAPACITY_LOCK_NAMESPACE, campus_key],
        )


def ensure_in_person_room_capacity(
    appointment: Appointment,
    *,
    scheduled_at: datetime | None = None,
    duration_minutes: int | None = None,
    exclude_appointment_id=None,
) -> None:
    if appointment_is_in_person(appointment):
        lock_in_person_campus_capacity(appointment_in_person_campus(appointment))
    ok, message = check_in_person_room_capacity(
        appointment,
        scheduled_at=scheduled_at,
        duration_minutes=duration_minutes,
        exclude_appointment_id=exclude_appointment_id,
    )
    if not ok:
        from apps.scheduling.services import AppointmentServiceError

        raise AppointmentServiceError(message)


def get_in_person_busy_intervals(
    range_start: datetime,
    range_end: datetime,
    *,
    exclude_appointment_id=None,
    campus: str | None = None,
) -> list[dict[str, str]]:
    """캘린더 UI용 — 선택한 캠퍼스와 겹치는 확정 대면 예약 목록."""
    range_start = _calendar_localtime(range_start)
    range_end = _calendar_localtime(range_end)

    peers = Appointment.objects.filter(
        effective_in_person_appointment_q(),
        status=AppointmentStatus.CONFIRMED,
        scheduled_at__lt=range_end,
    )
    peers = filter_confirmed_in_person_by_campus(peers, campus)
    if exclude_appointment_id:
        peers = peers.exclude(pk=exclude_appointment_id)

    intervals: list[dict[str, str]] = []
    for appointment in peers.iterator():
        peer_start = _calendar_localtime(appointment.scheduled_at)
        peer_end = peer_start + timedelta(
            minutes=appointment_duration_minutes(appointment)
        )
        if peer_start < range_end and peer_end > range_start:
            intervals.append(
                {
                    "id": str(appointment.pk),
                    "start": peer_start.isoformat(),
                    "end": peer_end.isoformat(),
                }
            )
    return intervals
