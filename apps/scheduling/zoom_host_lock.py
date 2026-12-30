"""예약 확정·변경 시 동시성 제어 — select_for_update."""

from __future__ import annotations

from datetime import date

from apps.counseling.session_counseling_method import effective_remote_appointment_q
from apps.reports.appointment_calendar import _calendar_localtime, calendar_day_bounds
from apps.scheduling.models import Appointment, AppointmentStatus


def _day_bounds_for_scheduled_at(scheduled_at) -> tuple:
    local_day = _calendar_localtime(scheduled_at).date()
    return calendar_day_bounds(local_day)


def lock_remote_scheduling_day(*, scheduled_at) -> None:
    """해당 날짜의 확정 비대면 예약 행을 잠금 (Zoom 호스트 풀 직렬화)."""
    day_start, day_end = _day_bounds_for_scheduled_at(scheduled_at)
    list(
        Appointment.objects.select_for_update()
        .filter(
            effective_remote_appointment_q(),
            status=AppointmentStatus.CONFIRMED,
            scheduled_at__gte=day_start,
            scheduled_at__lt=day_end,
        )
        .order_by("pk")
    )


def lock_counselor_scheduling_day(*, counselor_id, scheduled_at) -> None:
    """해당 상담사·날짜의 활성 예약 행을 잠금 (상담사 시간 중복 직렬화)."""
    if not counselor_id:
        return
    day_start, day_end = _day_bounds_for_scheduled_at(scheduled_at)
    list(
        Appointment.objects.select_for_update()
        .filter(
            counselor_id=counselor_id,
            status__in=(
                AppointmentStatus.PENDING,
                AppointmentStatus.SCHEDULED,
                AppointmentStatus.CONFIRMED,
                AppointmentStatus.CANCEL_PENDING,
            ),
            scheduled_at__gte=day_start,
            scheduled_at__lt=day_end,
        )
        .order_by("pk")
    )


# 대면 캠퍼스 잠금(1482182739)과 다른 네임스페이스. 호스트 풀 전체 1개 키.
_REMOTE_ZOOM_HOST_LOCK_NAMESPACE = 1482182741
_REMOTE_ZOOM_HOST_LOCK_KEY = 1


def lock_remote_zoom_host_pool() -> None:
    """Zoom 호스트 풀 배정을 트랜잭션 끝까지 직렬화한다.

    PostgreSQL은 pg_advisory_xact_lock을 쓴다. 그 날짜에 확정 예약이 없어도
    두 건의 동시 확정이 같은 호스트를 받지 않는다. SQLite에서는 아무 일도 하지 않는다.
    """
    from django.db import connection

    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            [_REMOTE_ZOOM_HOST_LOCK_NAMESPACE, _REMOTE_ZOOM_HOST_LOCK_KEY],
        )


def acquire_scheduling_locks(*, counselor_id, scheduled_at) -> None:
    lock_remote_scheduling_day(scheduled_at=scheduled_at)
    lock_counselor_scheduling_day(counselor_id=counselor_id, scheduled_at=scheduled_at)
