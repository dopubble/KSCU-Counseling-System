"""관리자 예약 캘린더 — FullCalendar 이벤트 직렬화·Zoom 호스트 분배 표시."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.counseling.models import CounselingMethod
from apps.scheduling.constants import (
    DEFAULT_APPOINTMENT_DURATION_MINUTES,
    DEFAULT_ZOOM_HOST_BUFFER_MINUTES,
)
from apps.scheduling.models import Appointment, AppointmentStatus
from apps.scheduling.zoom_account import (
    ZOOM_ACCOUNT_KIND_CURRENT,
    ZOOM_ACCOUNT_KIND_LEGACY,
    zoom_meeting_account_kind,
)

logger = logging.getLogger(__name__)


def _in_person_location_label(row: dict) -> str:
    from apps.scheduling.in_person_room_capacity import in_person_campus_label

    return in_person_campus_label(row.get("in_person_campus"))


def admin_calendar_campus_short(raw) -> str:
    """관리자 캘린더 제목용. 구로만 구로이고, 빈 값과 종로는 종로다."""
    from apps.scheduling.constants import IN_PERSON_CAMPUS_GURO
    from apps.scheduling.in_person_room_capacity import normalize_in_person_campus

    if normalize_in_person_campus(raw) == IN_PERSON_CAMPUS_GURO:
        return "구로"
    return "종로"


def admin_calendar_event_title(
    client_name: str,
    session_number,
    *,
    is_remote: bool,
    campus=None,
    include_campus: bool = False,
    floor_marker: str = "",
) -> str:
    """관리자 제목은 `이름(N회차)`이고, 대면에만 `/종로` 또는 `/구로`를 붙인다."""
    session_label = f"{session_number}회차" if session_number else "회차 미지정"
    if include_campus and not is_remote:
        campus_short = admin_calendar_campus_short(campus)
        if floor_marker and campus_short == "구로":
            campus_short = f"{campus_short} {floor_marker}"
        session_label = f"{session_label}/{campus_short}"
    name = client_name or "내담자"
    if include_campus:
        return f"{name}({session_label})"
    return f"{name} ({session_label})"

DEFAULT_ZOOM_HOST_POOL = ("host_01", "host_02")

HOST_COLORS: dict[str, dict[str, str]] = {
    "host_01": {"bg": "#4f46e5", "border": "#3730a3"},
    "host_02": {"bg": "#059669", "border": "#047857"},
    "host_03": {"bg": "#d97706", "border": "#b45309"},
    "host_04": {"bg": "#db2777", "border": "#be185d"},
}
HOST_COLORS_CURRENT: dict[str, dict[str, str]] = {
    "host_01": {"bg": "#fdba74", "border": "#ea580c"},
    "host_02": {"bg": "#7dd3fc", "border": "#0284c7"},
    "host_03": {"bg": "#d97706", "border": "#b45309"},
    "host_04": {"bg": "#db2777", "border": "#be185d"},
}

IN_PERSON_COLORS = {"bg": "#64748b", "border": "#475569"}
REMOTE_NO_ZOOM_COLORS = {"bg": "#0891b2", "border": "#0e7490"}

# Google Calendar 스타일(테스트 서버) — 옅은 배경 + 검정 글자
GCAL_HOST_COLORS: dict[str, dict[str, str]] = {
    "host_01": {"bg": "#ede9fe", "border": "#7c3aed", "text": "#202124"},
    "host_02": {"bg": "#d1fae5", "border": "#059669", "text": "#202124"},
    "host_03": {"bg": "#ffedd5", "border": "#d97706", "text": "#202124"},
    "host_04": {"bg": "#fce7f3", "border": "#db2777", "text": "#202124"},
}
GCAL_HOST_COLORS_CURRENT: dict[str, dict[str, str]] = {
    "host_01": {"bg": "#fde6d8", "border": "#e8a07c", "text": "#202124"},
    "host_02": {"bg": "#dbeafe", "border": "#60a5fa", "text": "#202124"},
    "host_03": {"bg": "#ffedd5", "border": "#d97706", "text": "#202124"},
    "host_04": {"bg": "#fce7f3", "border": "#db2777", "text": "#202124"},
}
GCAL_IN_PERSON_COLORS = {"bg": "#f1f3f4", "border": "#9aa0a6", "text": "#202124"}
GCAL_REMOTE_NO_ZOOM_COLORS = {"bg": "#e0f2fe", "border": "#0284c7", "text": "#202124"}
GCAL_EVENT_TEXT = "#202124"

# 캘린더 표시 전용 — 기존(legacy) Zoom Account Host 이메일
_CALENDAR_LEGACY_EMAIL_HOST_ID = {
    "sscukscu@gmail.com": "host_01",
    "kcuplan@mail.kcu.ac": "host_01",
    "sedulife@mail.kcu.ac": "host_02",
}


def calendar_gcal_ui_enabled() -> bool:
    return getattr(settings, "CALENDAR_GCAL_UI", False)


def resolve_calendar_zoom_host_display(
    *,
    is_remote: bool,
    zoom_host_email: str | None,
    expected_host_id: str,
    email_to_host_id,
    zoom_account_kind: str = ZOOM_ACCOUNT_KIND_LEGACY,
) -> tuple[str, str, str, bool]:
    """
    캘린더 이벤트 색상·라벨용 호스트 ID.

    색상은 DB zoom_host_email + 생성 계정 스냅샷 기준.
    expected_host_id(알고리즘)는 불일치 툴팁용만 쓰고 색상을 바꾸지 않는다.
    """
    if not is_remote:
        return "", "", "", False

    stored_email = (zoom_host_email or "").strip()
    host_stored_id = ""
    host_id = ""
    if stored_email:
        if zoom_account_kind == ZOOM_ACCOUNT_KIND_CURRENT:
            host_stored_id = email_to_host_id(stored_email) or "host_03"
        else:
            host_stored_id = _CALENDAR_LEGACY_EMAIL_HOST_ID.get(
                stored_email.strip().lower(),
                "host_03",
            )
        host_id = host_stored_id
    elif expected_host_id:
        host_id = expected_host_id

    mismatch = bool(
        host_stored_id and expected_host_id and host_stored_id != expected_host_id
    )
    return host_id, host_stored_id, expected_host_id, mismatch


def _host_palette(*, host_id: str, account_kind: str, gcal: bool) -> dict[str, str] | None:
    if gcal:
        table = (
            GCAL_HOST_COLORS_CURRENT
            if account_kind == ZOOM_ACCOUNT_KIND_CURRENT
            else GCAL_HOST_COLORS
        )
        return table.get(host_id)
    table = (
        HOST_COLORS_CURRENT
        if account_kind == ZOOM_ACCOUNT_KIND_CURRENT
        else HOST_COLORS
    )
    return table.get(host_id)


def _resolve_event_colors(
    *,
    host_id: str,
    is_remote: bool,
    account_kind: str = ZOOM_ACCOUNT_KIND_LEGACY,
) -> dict[str, str]:
    if calendar_gcal_ui_enabled():
        if not is_remote:
            return dict(GCAL_IN_PERSON_COLORS)
        if host_id:
            palette = _host_palette(host_id=host_id, account_kind=account_kind, gcal=True)
            if palette:
                return dict(palette)
            idx = hash(host_id) % len(GCAL_HOST_COLORS)
            return dict(list(GCAL_HOST_COLORS.values())[idx])
        return dict(GCAL_REMOTE_NO_ZOOM_COLORS)

    if not is_remote:
        return dict(IN_PERSON_COLORS)
    if host_id:
        palette = _host_palette(host_id=host_id, account_kind=account_kind, gcal=False)
        if palette:
            return dict(palette)
        return dict(_host_colors(host_id))
    return dict(REMOTE_NO_ZOOM_COLORS)

# DB 선필터용 — 최장 상담 시간보다 넉넉한 버퍼(분)
CALENDAR_RANGE_BUFFER_MINUTES = 180

# 관리자·상담사 캘린더에 표시할 예약 상태 (완료 건도 이력 조회용으로 유지)
CALENDAR_VISIBLE_APPOINTMENT_STATUSES = (
    AppointmentStatus.CONFIRMED,
    AppointmentStatus.COMPLETED,
)


@dataclass(frozen=True)
class CalendarInterval:
    appointment_id: str
    start: datetime
    end: datetime
    is_remote: bool


def get_calendar_timezone_name() -> str:
    return getattr(settings, "TIME_ZONE", "Asia/Seoul")


def get_zoom_host_pool() -> tuple[str, ...]:
    from apps.scheduling.zoom_hosts import get_zoom_host_pool as licensed_host_pool

    return licensed_host_pool()


def zoom_host_label(host_id: str, *, account_kind: str = "") -> str:
    if host_id.startswith("host_"):
        suffix = host_id.removeprefix("host_").lstrip("0") or "0"
        try:
            base = f"Zoom 호스트 {int(suffix)}번"
        except ValueError:
            base = host_id
    else:
        base = host_id
    if account_kind == ZOOM_ACCOUNT_KIND_CURRENT:
        return f"{base} (신규)"
    if account_kind == ZOOM_ACCOUNT_KIND_LEGACY:
        return f"{base} (기존)"
    return base


def calendar_legend_hosts() -> list[dict[str, str]]:
    """관리자 캘린더 범례 — 기존/신규 Account Host 1·2 + 대면은 템플릿에서 추가."""
    entries: list[dict[str, str]] = []
    specs = (
        (ZOOM_ACCOUNT_KIND_LEGACY, "기존", "host_01"),
        (ZOOM_ACCOUNT_KIND_LEGACY, "기존", "host_02"),
        (ZOOM_ACCOUNT_KIND_CURRENT, "신규", "host_01"),
        (ZOOM_ACCOUNT_KIND_CURRENT, "신규", "host_02"),
    )
    for kind, kind_label, host_id in specs:
        number = "1" if host_id.endswith("01") else "2"
        colors = _resolve_event_colors(
            host_id=host_id,
            is_remote=True,
            account_kind=kind,
        )
        entries.append(
            {
                "id": f"{kind}:{host_id}",
                "label": f"Zoom {number} ({kind_label})",
                "color": colors["bg"],
            }
        )
    return entries


def _host_colors(host_id: str) -> dict[str, str]:
    if host_id in HOST_COLORS:
        return HOST_COLORS[host_id]
    idx = hash(host_id) % len(HOST_COLORS)
    return list(HOST_COLORS.values())[idx]


def _intervals_overlap(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    return a_start < b_end and b_start < a_end


def intervals_conflict_with_buffer(
    a_start: datetime,
    a_end: datetime,
    b_start: datetime,
    b_end: datetime,
    *,
    buffer_minutes: int | None = None,
) -> bool:
    """호스트 배정·용량 검사 공통 — 30분 버퍼 포함 겹침."""
    buffer = timedelta(
        minutes=(
            buffer_minutes
            if buffer_minutes is not None
            else get_zoom_host_buffer_minutes()
        )
    )
    return _intervals_overlap(a_start, a_end + buffer, b_start, b_end + buffer)


def _calendar_service_tz() -> ZoneInfo:
    return ZoneInfo(get_calendar_timezone_name())


def _calendar_localtime(value: datetime) -> datetime:
    """캘린더 구간 비교·표시는 서비스 타임존(Asia/Seoul) 기준."""
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())
    return timezone.localtime(value, _calendar_service_tz())


def parse_calendar_bound(raw: str) -> datetime | None:
    """FullCalendar start/end 쿼리를 Asia/Seoul 기준 aware datetime으로 변환."""
    text = (raw or "").strip()
    if not text:
        return None
    parsed = parse_datetime(text)
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, _calendar_service_tz())
    return _calendar_localtime(parsed)


def calendar_day_bounds(local_day: date) -> tuple[datetime, datetime]:
    """로컬 날짜 하루 구간 [00:00, 다음날 00:00) — FullCalendar day view와 동일."""
    service_tz = _calendar_service_tz()
    start = timezone.make_aware(datetime.combine(local_day, time.min), service_tz)
    end = start + timedelta(days=1)
    return start, end


def appointment_in_calendar_events(
    appointment_id,
    *,
    local_day: date,
) -> bool:
    """해당 날짜 day view 범위에 예약 이벤트가 포함되는지."""
    start, end = calendar_day_bounds(local_day)
    event_ids = {event["id"] for event in build_calendar_events(start=start, end=end)}
    return str(appointment_id) in event_ids


def _db_query_bounds(
    start: datetime | None,
    end: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    """FullCalendar 구간을 PostgreSQL timestamptz 비교용 UTC 경계로 변환."""
    query_start = query_end = None
    if start is not None:
        query_start = _calendar_localtime(start) - timedelta(
            minutes=CALENDAR_RANGE_BUFFER_MINUTES
        )
        query_start = query_start.astimezone(dt_timezone.utc)
    if end is not None:
        query_end = _calendar_localtime(end) + timedelta(
            minutes=CALENDAR_RANGE_BUFFER_MINUTES
        )
        query_end = query_end.astimezone(dt_timezone.utc)
    return query_start, query_end


def appointment_overlaps_range(
    start_at: datetime,
    end_at: datetime,
    *,
    range_start: datetime | None,
    range_end: datetime | None,
) -> bool:
    """예약 구간 [start_at, end_at)이 캘린더 표시 구간과 겹치는지."""
    start_at = _calendar_localtime(start_at)
    end_at = _calendar_localtime(end_at)
    range_start = _calendar_localtime(range_start) if range_start is not None else None
    range_end = _calendar_localtime(range_end) if range_end is not None else None

    if range_start is None and range_end is None:
        return True
    if range_end is not None and start_at >= range_end:
        return False
    if range_start is not None and end_at <= range_start:
        return False
    return True


def get_zoom_host_buffer_minutes() -> int:
    raw = getattr(settings, "ZOOM_HOST_BUFFER_MINUTES", None)
    if raw is not None:
        try:
            value = int(raw)
            if value >= 0:
                return value
        except (TypeError, ValueError):
            pass
    return DEFAULT_ZOOM_HOST_BUFFER_MINUTES


def assign_zoom_hosts(intervals: list[CalendarInterval]) -> dict[str, str | None]:
    """겹치는 비대면 확정 예약에 호스트 풀을 순차 배정 (표시·배정 공통).

    가용 호스트가 없으면 해당 appointment_id 값은 None (pool[0] 강제 배정 없음).
    """
    pool = get_zoom_host_pool()
    buffer = timedelta(minutes=get_zoom_host_buffer_minutes())
    remote_intervals = sorted(
        [item for item in intervals if item.is_remote],
        key=lambda item: (item.start, item.appointment_id),
    )
    host_schedules: dict[str, list[tuple[datetime, datetime]]] = {host: [] for host in pool}
    assignments: dict[str, str | None] = {}

    for item in remote_intervals:
        occupied_end = item.end + buffer
        assigned: str | None = None
        for host in pool:
            busy = host_schedules[host]
            if all(
                not _intervals_overlap(item.start, occupied_end, start, end)
                for start, end in busy
            ):
                assigned = host
                break
        if assigned is not None:
            host_schedules[assigned].append((item.start, occupied_end))
        assignments[item.appointment_id] = assigned

    return assignments


def get_mock_calendar_events(*, base_date: datetime | None = None) -> list[dict[str, Any]]:
    """개발·데모용 가상 일정 (요구사항 예시 구조)."""
    base = timezone.localtime(base_date or timezone.now())
    day = base.replace(hour=0, minute=0, second=0, microsecond=0)
    if base.weekday() >= 5:
        day += timedelta(days=(7 - base.weekday()))

    samples = [
        {
            "id": "mock-1",
            "title": "김내담(3회차)",
            "start": (day + timedelta(hours=14)).isoformat(),
            "end": (day + timedelta(hours=15)).isoformat(),
            "counselor": "박상담",
            "client_name": "김내담",
            "client_phone": "010-1234-5678",
            "counselor_phone": "010-8765-4321",
            "session_number": 3,
            "zoom_host_id": "host_01",
            "zoom_url": "https://zoom.us/j/1234567890",
            "counseling_method": CounselingMethod.REMOTE,
            "status": AppointmentStatus.CONFIRMED,
            "case_number": "CASE-MOCK-001",
        },
        {
            "id": "mock-2",
            "title": "이내담(1회차)",
            "start": (day + timedelta(hours=14, minutes=30)).isoformat(),
            "end": (day + timedelta(hours=15, minutes=30)).isoformat(),
            "counselor": "최상담",
            "client_name": "이내담",
            "client_phone": "010-2222-3333",
            "counselor_phone": "010-4444-5555",
            "session_number": 1,
            "zoom_host_id": "host_02",
            "zoom_url": "https://zoom.us/j/0987654321",
            "counseling_method": CounselingMethod.REMOTE,
            "status": AppointmentStatus.CONFIRMED,
            "case_number": "CASE-MOCK-002",
        },
        {
            "id": "mock-3",
            "title": "박내담(2회차/종로)",
            "start": (day + timedelta(days=1, hours=11)).isoformat(),
            "end": (day + timedelta(days=1, hours=11, minutes=50)).isoformat(),
            "counselor": "정상담",
            "client_name": "박내담",
            "client_phone": "",
            "counselor_phone": "010-6666-7777",
            "session_number": 2,
            "zoom_host_id": "",
            "zoom_url": "",
            "counseling_method": CounselingMethod.IN_PERSON,
            "status": AppointmentStatus.CONFIRMED,
            "case_number": "CASE-MOCK-003",
        },
    ]
    return [_serialize_event_row(row) for row in samples]


def _serialize_event_row(row: dict[str, Any]) -> dict[str, Any]:
    host_id = (row.get("zoom_host_id") or "").strip()
    method = row.get("counseling_method") or CounselingMethod.REMOTE
    zoom_url = (row.get("zoom_url") or "").strip()
    is_remote = method == CounselingMethod.REMOTE
    account_kind = (row.get("zoom_account_kind") or "").strip()
    if is_remote and not account_kind:
        account_kind = ZOOM_ACCOUNT_KIND_LEGACY

    colors = _resolve_event_colors(
        host_id=host_id,
        is_remote=is_remote,
        account_kind=account_kind or ZOOM_ACCOUNT_KIND_LEGACY,
    )

    status = row.get("status") or AppointmentStatus.CONFIRMED
    status_label = dict(AppointmentStatus.choices).get(status, status)

    payload: dict[str, Any] = {
        "id": str(row["id"]),
        "title": row["title"],
        "start": row["start"],
        "end": row["end"],
        "backgroundColor": colors["bg"],
        "borderColor": colors["border"],
        "extendedProps": {
            "client_name": row.get("client_name") or "",
            "client_phone": (row.get("client_phone") or "").strip(),
            "counselor_name": row.get("counselor") or row.get("counselor_name") or "",
            "counselor_phone": (row.get("counselor_phone") or "").strip(),
            "session_number": row.get("session_number"),
            "zoom_host_id": host_id,
            "zoom_host_label": zoom_host_label(host_id, account_kind=account_kind)
            if host_id
            else "",
            "zoom_host_stored_id": (row.get("zoom_host_stored_id") or "").strip(),
            "zoom_host_mismatch": bool(row.get("zoom_host_mismatch")),
            "zoom_account_kind": account_kind,
            "zoom_url": zoom_url,
            "case_number": row.get("case_number") or "",
            "counseling_method": method,
            "counseling_method_label": "비대면" if is_remote else "대면",
            "location_label": "" if is_remote else _in_person_location_label(row),
            "status": status,
            "status_label": status_label,
            "is_mock": str(row.get("id", "")).startswith("mock-"),
        },
    }
    floor_marker = (row.get("in_person_floor_marker") or "").strip()
    location_label = payload["extendedProps"]["location_label"]
    if floor_marker and "구로" in location_label:
        payload["extendedProps"]["counseling_method_detail_label"] = (
            f"대면(구로 {floor_marker})"
        )
    if calendar_gcal_ui_enabled():
        payload["textColor"] = colors.get("text", GCAL_EVENT_TEXT)
        payload["classNames"] = ["gcal-event-block"]
        payload["display"] = "block"
    return payload


def build_calendar_events(
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    counselor_id=None,
    include_campus_in_title: bool = False,
) -> list[dict[str, Any]]:
    """확정·완료 예약을 FullCalendar 이벤트 JSON으로 변환."""
    query_start, query_end = _db_query_bounds(start, end)
    qs = (
        Appointment.objects.filter(status__in=CALENDAR_VISIBLE_APPOINTMENT_STATUSES)
        .select_related("client", "counselor", "case", "zoom_meeting")
        .order_by("scheduled_at")
    )
    if counselor_id:
        qs = qs.filter(counselor_id=counselor_id)
    if query_end is not None:
        qs = qs.filter(scheduled_at__lt=query_end)
    if query_start is not None:
        qs = qs.filter(scheduled_at__gte=query_start)

    appointments: list[Appointment] = []
    intervals: list[CalendarInterval] = []
    for apt in qs:
        try:
            is_remote = apt.case.counseling_method == CounselingMethod.REMOTE
            start_at = _calendar_localtime(apt.scheduled_at)
            duration = apt.duration_minutes or DEFAULT_APPOINTMENT_DURATION_MINUTES
            if duration <= 0:
                duration = 50
            end_at = start_at + timedelta(minutes=duration)
            if not appointment_overlaps_range(
                start_at, end_at, range_start=start, range_end=end
            ):
                continue
            appointments.append(apt)
            intervals.append(
                CalendarInterval(
                    appointment_id=str(apt.id),
                    start=start_at,
                    end=end_at,
                    is_remote=is_remote,
                )
            )
        except Exception:
            logger.exception("캘린더 이벤트 변환 실패 appointment_id=%s", apt.pk)
            continue

    from apps.scheduling.zoom_hosts import (
        assign_host_emails_for_appointments,
        host_id_for_email,
    )

    host_assignments = {
        apt_id: host_id_for_email(email)
        for apt_id, email in assign_host_emails_for_appointments(
            list(appointments)
        ).items()
    }
    from apps.scheduling.in_person_floor_display import guro_in_person_floor_marker

    events: list[dict[str, Any]] = []

    for apt, interval in zip(appointments, intervals, strict=True):
        try:
            is_remote = interval.is_remote
            zoom_meeting = getattr(apt, "zoom_meeting", None)
            zoom_url = ""
            if is_remote:
                from apps.scheduling.zoom_links import resolve_appointment_zoom_join_url

                zoom_url = resolve_appointment_zoom_join_url(apt, apt.case).strip()

            session_no = apt.session_number
            client_name = apt.client.name or "내담자"
            client_phone = (apt.client.phone or "").strip()
            counselor_name = apt.counselor.name or "상담사"
            counselor_phone = (apt.counselor.phone or "").strip() if apt.counselor else ""

            host_id = ""
            host_stored_id = ""
            host_expected_id = ""
            host_mismatch = False
            account_kind = ""
            if is_remote:
                stored_email = ""
                if zoom_meeting and getattr(zoom_meeting, "zoom_host_email", ""):
                    stored_email = zoom_meeting.zoom_host_email
                account_kind = zoom_meeting_account_kind(zoom_meeting)
                host_expected_id = host_assignments.get(str(apt.id), "") or ""
                (
                    host_id,
                    host_stored_id,
                    host_expected_id,
                    host_mismatch,
                ) = resolve_calendar_zoom_host_display(
                    is_remote=True,
                    zoom_host_email=stored_email,
                    expected_host_id=host_expected_id,
                    email_to_host_id=host_id_for_email,
                    zoom_account_kind=account_kind,
                )

            floor_marker = "" if is_remote else guro_in_person_floor_marker(apt)
            row = {
                "id": str(apt.id),
                "title": admin_calendar_event_title(
                    client_name,
                    session_no,
                    is_remote=is_remote,
                    campus=apt.in_person_campus,
                    include_campus=include_campus_in_title,
                    floor_marker=floor_marker,
                ),
                "start": interval.start.isoformat(),
                "end": interval.end.isoformat(),
                "counselor": counselor_name,
                "counselor_phone": counselor_phone,
                "client_name": client_name,
                "client_phone": client_phone,
                "session_number": session_no,
                "zoom_host_id": host_id,
                "zoom_host_stored_id": host_stored_id,
                "zoom_host_mismatch": host_mismatch,
                "zoom_account_kind": account_kind,
                "zoom_url": zoom_url,
                "counseling_method": apt.case.counseling_method,
                "in_person_campus": apt.in_person_campus,
                "in_person_floor_marker": floor_marker,
                "status": apt.status,
                "case_number": apt.case.case_number,
            }
            events.append(_serialize_event_row(row))
        except Exception:
            logger.exception("캘린더 이벤트 직렬화 실패 appointment_id=%s", apt.pk)
            continue

    return events
