from datetime import datetime
from datetime import timedelta

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User, UserRole, UserStatus
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CaseStatus,
    CounselingApplication,
    CounselingMethod,
)
from apps.reports.appointment_calendar import (
    GCAL_HOST_COLORS,
    GCAL_HOST_COLORS_CURRENT,
    GCAL_IN_PERSON_COLORS,
    HOST_COLORS,
    REMOTE_NO_ZOOM_COLORS,
    assign_zoom_hosts,
    appointment_overlaps_range,
    build_calendar_events,
    calendar_legend_hosts,
    get_mock_calendar_events,
    CalendarInterval,
    parse_calendar_bound,
    resolve_calendar_zoom_host_display,
    zoom_host_label,
    _resolve_event_colors,
)
from apps.scheduling.zoom_account import (
    ZOOM_ACCOUNT_KIND_CURRENT,
    ZOOM_ACCOUNT_KIND_LEGACY,
    zoom_meeting_account_kind,
)
from apps.sessions_app.models import ZoomMeeting
from apps.scheduling.zoom_hosts import host_id_for_email
from apps.scheduling.models import Appointment, AppointmentStatus, InPersonCampus


class AppointmentCalendarTests(TestCase):
    def test_zoom_host_label(self):
        self.assertEqual(zoom_host_label("host_01"), "Zoom 호스트 1번")
        self.assertEqual(zoom_host_label("host_02"), "Zoom 호스트 2번")

    @override_settings(
        CALENDAR_GCAL_UI=False,
        ZOOM_LICENSED_USERS="sscukscu@gmail.com,sedulife@mail.kcu.ac",
    )
    def test_hakyss_stored_host_uses_host03_yellow_not_blue(self):
        """구현정 등 hakyss 고정 → host_03(누런/주황), 블루 fallback 아님."""
        host_id, stored, expected, mismatch = resolve_calendar_zoom_host_display(
            is_remote=True,
            zoom_host_email="hakyss@mail.kcu.ac",
            expected_host_id="host_01",
            email_to_host_id=host_id_for_email,
        )
        self.assertEqual(host_id, "host_03")
        self.assertEqual(stored, "host_03")
        self.assertEqual(expected, "host_01")
        self.assertTrue(mismatch)
        colors = _resolve_event_colors(host_id=host_id, is_remote=True)
        self.assertEqual(colors["bg"], HOST_COLORS["host_03"]["bg"])
        self.assertNotEqual(colors["bg"], REMOTE_NO_ZOOM_COLORS["bg"])

    @override_settings(
        CALENDAR_GCAL_UI=False,
        ZOOM_LICENSED_USERS="sscukscu@gmail.com,sedulife@mail.kcu.ac",
    )
    def test_kim_sumi_stored_host01_stays_purple_not_blue(self):
        """김수미 DB host_01 → 보라(host_01), 알고리즘이 달라도 색은 DB 기준."""
        host_id, stored, expected, mismatch = resolve_calendar_zoom_host_display(
            is_remote=True,
            zoom_host_email="sscukscu@gmail.com",
            expected_host_id="host_02",
            email_to_host_id=host_id_for_email,
        )
        self.assertEqual(host_id, "host_01")
        self.assertEqual(stored, "host_01")
        self.assertTrue(mismatch)
        colors = _resolve_event_colors(host_id=host_id, is_remote=True)
        self.assertEqual(colors["bg"], HOST_COLORS["host_01"]["bg"])
        self.assertNotEqual(colors["bg"], REMOTE_NO_ZOOM_COLORS["bg"])

    @override_settings(
        CALENDAR_GCAL_UI=True,
        ZOOM_LICENSED_USERS="kcuplan@mail.kcu.ac,sedulife@mail.kcu.ac",
    )
    def test_legacy_sscukscu_calendar_display_uses_host01_pastel(self):
        """Licensed에서 제거된 legacy host_01 이메일 — 캘린더만 host_01 색 유지."""
        host_id, stored, expected, mismatch = resolve_calendar_zoom_host_display(
            is_remote=True,
            zoom_host_email="sscukscu@gmail.com",
            expected_host_id="",
            email_to_host_id=host_id_for_email,
        )
        self.assertEqual(host_id, "host_01")
        self.assertEqual(stored, "host_01")
        self.assertFalse(mismatch)
        colors = _resolve_event_colors(host_id=host_id, is_remote=True)
        self.assertEqual(colors["bg"], GCAL_HOST_COLORS["host_01"]["bg"])

    @override_settings(
        CALENDAR_GCAL_UI=True,
        ZOOM_LICENSED_USERS="kcuplan@mail.kcu.ac,sedulife@mail.kcu.ac",
    )
    def test_kcuplan_calendar_display_uses_host01_via_licensed_users(self):
        host_id, stored, expected, mismatch = resolve_calendar_zoom_host_display(
            is_remote=True,
            zoom_host_email="kcuplan@mail.kcu.ac",
            expected_host_id="host_01",
            email_to_host_id=host_id_for_email,
        )
        self.assertEqual(host_id, "host_01")
        self.assertEqual(stored, "host_01")
        colors = _resolve_event_colors(host_id=host_id, is_remote=True)
        self.assertEqual(colors["bg"], GCAL_HOST_COLORS["host_01"]["bg"])

    @override_settings(
        CALENDAR_GCAL_UI=True,
        ZOOM_LICENSED_USERS="kcuplan@mail.kcu.ac,sedulife@mail.kcu.ac",
    )
    def test_unlicensed_email_still_uses_host03_fallback(self):
        host_id, stored, _, _ = resolve_calendar_zoom_host_display(
            is_remote=True,
            zoom_host_email="hakyss@mail.kcu.ac",
            expected_host_id="host_01",
            email_to_host_id=host_id_for_email,
        )
        self.assertEqual(host_id, "host_03")
        self.assertEqual(stored, "host_03")

    @override_settings(
        CALENDAR_GCAL_UI=True,
        ZOOM_LICENSED_USERS="sscukscu@gmail.com,sedulife@mail.kcu.ac",
    )
    def test_gcal_ui_uses_pastel_host_colors_not_vivid(self):
        """운영 파스텔 UI — 진한 HOST_COLORS가 아닌 GCAL 팔레트."""
        pastel = _resolve_event_colors(host_id="host_01", is_remote=True)
        vivid = HOST_COLORS["host_01"]["bg"]
        self.assertEqual(pastel["bg"], GCAL_HOST_COLORS["host_01"]["bg"])
        self.assertNotEqual(pastel["bg"], vivid)

    def test_assign_zoom_hosts_splits_overlaps(self):
        start = timezone.now().replace(minute=0, second=0, microsecond=0)
        intervals = [
            CalendarInterval("a", start, start + timedelta(minutes=50), True),
            CalendarInterval(
                "b",
                start + timedelta(minutes=30),
                start + timedelta(minutes=80),
                True,
            ),
        ]
        with override_settings(ZOOM_HOST_POOL="host_01,host_02"):
            assignments = assign_zoom_hosts(intervals)
        self.assertEqual(assignments["a"], "host_01")
        self.assertEqual(assignments["b"], "host_02")

    def test_assign_zoom_hosts_splits_consecutive_hourly_with_buffer(self):
        """14:00·15:00 연속 타임 — 30분 버퍼로 서로 다른 호스트."""
        start = timezone.now().replace(hour=14, minute=0, second=0, microsecond=0)
        intervals = [
            CalendarInterval("a", start, start + timedelta(minutes=50), True),
            CalendarInterval(
                "b",
                start + timedelta(hours=1),
                start + timedelta(hours=1, minutes=50),
                True,
            ),
        ]
        with override_settings(
            ZOOM_HOST_POOL="host_01,host_02",
            ZOOM_HOST_BUFFER_MINUTES=30,
        ):
            assignments = assign_zoom_hosts(intervals)
        self.assertEqual(assignments["a"], "host_01")
        self.assertEqual(assignments["b"], "host_02")

    def test_assign_zoom_hosts_reuses_host_when_buffer_clear(self):
        """3시간 간격이면 동일 호스트 재사용 가능."""
        start = timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)
        intervals = [
            CalendarInterval("a", start, start + timedelta(minutes=50), True),
            CalendarInterval(
                "b",
                start + timedelta(hours=3),
                start + timedelta(hours=3, minutes=50),
                True,
            ),
        ]
        with override_settings(
            ZOOM_HOST_POOL="host_01,host_02",
            ZOOM_HOST_BUFFER_MINUTES=30,
        ):
            assignments = assign_zoom_hosts(intervals)
        self.assertEqual(assignments["a"], "host_01")
        self.assertEqual(assignments["b"], "host_01")

    def test_assign_zoom_hosts_returns_none_when_pool_exhausted(self):
        start = timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)
        slot_end = start + timedelta(minutes=50)
        intervals = [
            CalendarInterval("a", start, slot_end, True),
            CalendarInterval("b", start, slot_end, True),
            CalendarInterval("c", start, slot_end, True),
        ]
        with override_settings(
            ZOOM_HOST_POOL="host_01,host_02",
            ZOOM_HOST_BUFFER_MINUTES=30,
        ):
            assignments = assign_zoom_hosts(intervals)
        self.assertEqual(assignments["a"], "host_01")
        self.assertEqual(assignments["b"], "host_02")
        self.assertIsNone(assignments["c"])

    def test_mock_events_structure(self):
        events = get_mock_calendar_events()
        self.assertGreaterEqual(len(events), 2)
        first = events[0]
        self.assertIn("title", first)
        self.assertIn("extendedProps", first)
        self.assertEqual(first["extendedProps"]["zoom_host_id"], "host_01")
        self.assertEqual(first["extendedProps"]["client_phone"], "010-1234-5678")
        self.assertEqual(first["extendedProps"]["counselor_phone"], "010-8765-4321")

    def test_build_calendar_events_includes_phone_numbers(self):
        client_user = User.objects.create_user(
            email="phone-cal-client@example.com",
            password="pass",
            name="전화내담",
            phone="010-1111-2222",
            role=UserRole.CLIENT,
        )
        counselor = User.objects.create_user(
            email="phone-cal-counselor@example.com",
            password="pass",
            name="전화상담사",
            phone="010-3333-4444",
            role=UserRole.COUNSELOR,
        )
        application = CounselingApplication.objects.create(
            client=client_user,
            counseling_types=["개인상담"],
            reason="test",
            counseling_method=CounselingMethod.IN_PERSON,
            status=ApplicationStatus.IN_PROGRESS,
        )
        case = Case.objects.create(
            application=application,
            client=client_user,
            counselor=counselor,
            case_number="CASE-CAL-PHONE",
            status=CaseStatus.ACTIVE,
            counseling_method=CounselingMethod.IN_PERSON,
        )
        scheduled_at = timezone.make_aware(datetime(2026, 7, 15, 14, 0))
        appointment = Appointment.objects.create(
            case=case,
            counselor=counselor,
            client=client_user,
            scheduled_at=scheduled_at,
            status=AppointmentStatus.CONFIRMED,
            session_number=2,
            confirmed_at=timezone.now(),
        )

        day_start = parse_calendar_bound("2026-07-15T00:00:00+09:00")
        day_end = parse_calendar_bound("2026-07-16T00:00:00+09:00")
        events = build_calendar_events(start=day_start, end=day_end)
        event = next(item for item in events if item["id"] == str(appointment.pk))
        props = event["extendedProps"]
        self.assertEqual(props["client_phone"], "010-1111-2222")
        self.assertEqual(props["counselor_phone"], "010-3333-4444")

    def test_build_calendar_events_empty(self):
        events = build_calendar_events()
        self.assertEqual(events, [])

    def test_parse_calendar_bound_makes_naive_datetime_aware(self):
        parsed = parse_calendar_bound("2026-06-17")
        self.assertIsNotNone(parsed)
        self.assertIsNotNone(parsed.tzinfo)

    def test_confirmed_session1_client_visible_in_day_and_month_views(self):
        """1회기 확정(이현옥 유형) 일정이 FullCalendar 요청 범위에서 누락되지 않아야 한다."""
        apt = Appointment.objects.filter(
            client__name="이현옥",
            status=AppointmentStatus.CONFIRMED,
            session_number=1,
        ).first()
        if apt is None:
            self.skipTest("로컬 DB에 이현옥 1회기 확정 예약 없음")

        day_start = parse_calendar_bound("2026-06-17T00:00:00+09:00")
        day_end = parse_calendar_bound("2026-06-18T00:00:00+09:00")
        month_start = parse_calendar_bound("2026-06-01")
        month_end = parse_calendar_bound("2026-07-01")

        for start, end in ((day_start, day_end), (month_start, month_end)):
            events = build_calendar_events(start=start, end=end)
            names = [event["extendedProps"]["client_name"] for event in events]
            self.assertIn("이현옥", names, msg=f"range {start} ~ {end}")

        start_at = timezone.localtime(apt.scheduled_at)
        end_at = start_at + timedelta(minutes=apt.duration_minutes or 50)
        self.assertTrue(
            appointment_overlaps_range(
                start_at, end_at, range_start=day_start, range_end=day_end
            )
        )

    def test_pending_appointment_excluded_from_calendar(self):
        pending_count = Appointment.objects.filter(
            status=AppointmentStatus.PENDING
        ).count()
        if pending_count == 0:
            self.skipTest("PENDING 예약 없음")

        start = parse_calendar_bound("2026-06-01")
        end = parse_calendar_bound("2026-07-01")
        events = build_calendar_events(start=start, end=end)
        event_ids = {event["id"] for event in events}
        pending_ids = {
            str(pk)
            for pk in Appointment.objects.filter(status=AppointmentStatus.PENDING).values_list(
                "pk", flat=True
            )
        }
        self.assertFalse(event_ids & pending_ids)

    def test_completed_appointment_included_in_calendar(self):
        client_user = User.objects.create_user(
            email="completed-cal@example.com",
            password="pass",
            name="완료내담",
            role=UserRole.CLIENT,
        )
        counselor = User.objects.create_user(
            email="counselor-cal@example.com",
            password="pass",
            name="상담사",
            role=UserRole.COUNSELOR,
        )
        application = CounselingApplication.objects.create(
            client=client_user,
            counseling_types=["개인상담"],
            reason="test",
            counseling_method=CounselingMethod.IN_PERSON,
            status=ApplicationStatus.IN_PROGRESS,
        )
        case = Case.objects.create(
            application=application,
            client=client_user,
            counselor=counselor,
            case_number="CASE-CAL-COMPLETED",
            status=CaseStatus.ACTIVE,
            counseling_method=CounselingMethod.IN_PERSON,
        )
        scheduled_at = timezone.make_aware(datetime(2026, 7, 1, 10, 0))
        completed = Appointment.objects.create(
            case=case,
            counselor=counselor,
            client=client_user,
            scheduled_at=scheduled_at,
            status=AppointmentStatus.COMPLETED,
            session_number=3,
            confirmed_at=timezone.now(),
        )

        day_start = parse_calendar_bound("2026-07-01T00:00:00+09:00")
        day_end = parse_calendar_bound("2026-07-02T00:00:00+09:00")
        events = build_calendar_events(start=day_start, end=day_end)
        event_ids = {event["id"] for event in events}
        self.assertIn(str(completed.pk), event_ids)

    def test_fullcalendar_utc_month_range_includes_june_17(self):
        """FullCalendar month view가 UTC ISO로 전달해도 6/17 확정 일정이 포함되어야 한다."""
        apt = Appointment.objects.filter(
            client__name="이현옥",
            status=AppointmentStatus.CONFIRMED,
            session_number=1,
        ).first()
        if apt is None:
            self.skipTest("로컬 DB에 이현옥 1회기 확정 예약 없음")

        ranges = (
            ("seoul", "2026-05-31T00:00:00+09:00", "2026-07-06T00:00:00+09:00"),
            ("utc", "2026-05-30T15:00:00.000Z", "2026-07-05T15:00:00.000Z"),
        )
        for label, start_raw, end_raw in ranges:
            events = build_calendar_events(
                start=parse_calendar_bound(start_raw),
                end=parse_calendar_bound(end_raw),
            )
            names = [event["extendedProps"]["client_name"] for event in events]
            self.assertIn(
                "이현옥",
                names,
                msg=f"{label} range {start_raw} ~ {end_raw}",
            )

    def test_calendar_events_api_returns_confirmed_client(self):
        apt = Appointment.objects.filter(
            client__name="이현옥",
            status=AppointmentStatus.CONFIRMED,
        ).first()
        if apt is None:
            self.skipTest("로컬 DB에 이현옥 확정 예약 없음")

        admin = User.objects.create_user(
            email="admin-calendar@example.com",
            password="Testpass123!",
            name="관리자",
            role=UserRole.ADMIN,
            status=UserStatus.ACTIVE,
        )
        client = Client()
        client.force_login(admin)
        response = client.get(
            reverse("admin_panel:appointment_calendar_events"),
            {
                "start": "2026-06-17T00:00:00+09:00",
                "end": "2026-06-18T00:00:00+09:00",
            },
        )
        self.assertEqual(response.status_code, 200)
        names = [
            event["extendedProps"]["client_name"] for event in response.json()["events"]
        ]
        self.assertIn("이현옥", names)


@override_settings(
    CALENDAR_GCAL_UI=True,
    ZOOM_ACCOUNT_ID="current-account-id",
    ZOOM_LICENSED_USERS="sedulife@mail.kcu.ac,newhost2@example.com",
)
class ZoomAccountCalendarColorTests(TestCase):
    def _make_remote_event(self, *, host_email: str, zoom_account_id: str, name: str):
        client_user = User.objects.create_user(
            email=f"{name}@example.com",
            password="pass",
            name=name,
            role=UserRole.CLIENT,
            status=UserStatus.ACTIVE,
        )
        counselor = User.objects.create_user(
            email=f"{name}-c@example.com",
            password="pass",
            name=f"{name}상담",
            role=UserRole.COUNSELOR,
            status=UserStatus.ACTIVE,
        )
        application = CounselingApplication.objects.create(
            client=client_user,
            counseling_types=["개인상담"],
            reason="color",
            counseling_method=CounselingMethod.REMOTE,
            status=ApplicationStatus.IN_PROGRESS,
        )
        case = Case.objects.create(
            application=application,
            client=client_user,
            counselor=counselor,
            case_number=f"CASE-{name}",
            status=CaseStatus.ACTIVE,
            counseling_method=CounselingMethod.REMOTE,
        )
        start = timezone.now().replace(minute=0, second=0, microsecond=0) + timedelta(days=3)
        apt = Appointment.objects.create(
            case=case,
            client=client_user,
            counselor=counselor,
            scheduled_at=start,
            duration_minutes=50,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            session_number=1,
        )
        ZoomMeeting.objects.create(
            appointment=apt,
            zoom_meeting_id=f"mid-{name}",
            join_url=f"https://zoom.us/j/{name}",
            zoom_host_email=host_email,
            zoom_account_id=zoom_account_id,
        )
        return apt

    def _event_for(self, appointment):
        start = appointment.scheduled_at - timedelta(hours=1)
        end = appointment.scheduled_at + timedelta(hours=2)
        events = build_calendar_events(start=start, end=end)
        return next(item for item in events if item["id"] == str(appointment.pk))

    def test_legacy_host1_keeps_lavender(self):
        apt = self._make_remote_event(
            host_email="kcuplan@mail.kcu.ac",
            zoom_account_id="",
            name="legacy1",
        )
        event = self._event_for(apt)
        self.assertEqual(event["backgroundColor"], GCAL_HOST_COLORS["host_01"]["bg"])
        self.assertEqual(event["extendedProps"]["zoom_account_kind"], "legacy")

    def test_legacy_host2_keeps_mint(self):
        apt = self._make_remote_event(
            host_email="sedulife@mail.kcu.ac",
            zoom_account_id="",
            name="legacy2",
        )
        event = self._event_for(apt)
        self.assertEqual(event["backgroundColor"], GCAL_HOST_COLORS["host_02"]["bg"])

    def test_current_host1_uses_peach(self):
        apt = self._make_remote_event(
            host_email="sedulife@mail.kcu.ac",
            zoom_account_id="current-account-id",
            name="current1",
        )
        event = self._event_for(apt)
        self.assertEqual(
            event["backgroundColor"], GCAL_HOST_COLORS_CURRENT["host_01"]["bg"]
        )
        self.assertEqual(event["extendedProps"]["zoom_account_kind"], "current")

    def test_stale_zoom_account_id_is_legacy_color(self):
        apt = self._make_remote_event(
            host_email="kcuplan@mail.kcu.ac",
            zoom_account_id="old-kcuplan-account-id",
            name="stalesnap",
        )
        self.assertEqual(
            zoom_meeting_account_kind(apt.zoom_meeting),
            ZOOM_ACCOUNT_KIND_LEGACY,
        )
        event = self._event_for(apt)
        self.assertEqual(event["extendedProps"]["zoom_account_kind"], "legacy")
        self.assertEqual(event["backgroundColor"], GCAL_HOST_COLORS["host_01"]["bg"])
        self.assertNotEqual(
            event["backgroundColor"], GCAL_HOST_COLORS_CURRENT["host_01"]["bg"]
        )

    def test_current_host2_uses_sky(self):
        apt = self._make_remote_event(
            host_email="newhost2@example.com",
            zoom_account_id="current-account-id",
            name="current2",
        )
        event = self._event_for(apt)
        self.assertEqual(
            event["backgroundColor"], GCAL_HOST_COLORS_CURRENT["host_02"]["bg"]
        )

    def test_same_sedulife_email_differs_by_account_snapshot(self):
        host_id, *_ = resolve_calendar_zoom_host_display(
            is_remote=True,
            zoom_host_email="sedulife@mail.kcu.ac",
            expected_host_id="",
            email_to_host_id=host_id_for_email,
            zoom_account_kind=ZOOM_ACCOUNT_KIND_LEGACY,
        )
        current_id, *_ = resolve_calendar_zoom_host_display(
            is_remote=True,
            zoom_host_email="sedulife@mail.kcu.ac",
            expected_host_id="",
            email_to_host_id=host_id_for_email,
            zoom_account_kind=ZOOM_ACCOUNT_KIND_CURRENT,
        )
        self.assertEqual(host_id, "host_02")
        self.assertEqual(current_id, "host_01")
        legacy_color = _resolve_event_colors(
            host_id="host_02",
            is_remote=True,
            account_kind=ZOOM_ACCOUNT_KIND_LEGACY,
        )
        current_color = _resolve_event_colors(
            host_id="host_01",
            is_remote=True,
            account_kind=ZOOM_ACCOUNT_KIND_CURRENT,
        )
        self.assertNotEqual(legacy_color["bg"], current_color["bg"])

    def test_in_person_color_unchanged(self):
        from apps.reports.appointment_calendar import GCAL_IN_PERSON_COLORS

        colors = _resolve_event_colors(host_id="", is_remote=False)
        self.assertEqual(colors["bg"], GCAL_IN_PERSON_COLORS["bg"])

    def test_legend_matches_event_palettes(self):
        legend = calendar_legend_hosts()
        labels = [item["label"] for item in legend]
        self.assertEqual(
            labels,
            ["Zoom 1 (기존)", "Zoom 2 (기존)", "Zoom 1 (신규)", "Zoom 2 (신규)"],
        )
        self.assertEqual(legend[0]["color"], GCAL_HOST_COLORS["host_01"]["bg"])
        self.assertEqual(legend[1]["color"], GCAL_HOST_COLORS["host_02"]["bg"])
        self.assertEqual(legend[2]["color"], GCAL_HOST_COLORS_CURRENT["host_01"]["bg"])
        self.assertEqual(legend[3]["color"], GCAL_HOST_COLORS_CURRENT["host_02"]["bg"])

    def test_host_admin_change_does_not_recolor_legacy_meeting(self):
        apt = self._make_remote_event(
            host_email="kcuplan@mail.kcu.ac",
            zoom_account_id="",
            name="noshift",
        )
        from apps.scheduling.models import RemoteZoomSchedulingSettings

        row, _ = RemoteZoomSchedulingSettings.objects.get_or_create(
            pk=RemoteZoomSchedulingSettings.SETTINGS_PK,
            defaults={"simultaneous_session_capacity": 2},
        )
        row.licensed_user_emails = "sedulife@mail.kcu.ac\nnewhost2@example.com"
        row.save()
        event = self._event_for(apt)
        self.assertEqual(event["backgroundColor"], GCAL_HOST_COLORS["host_01"]["bg"])
        apt.zoom_meeting.refresh_from_db()
        self.assertEqual(apt.zoom_meeting.zoom_account_id, "")
        self.assertEqual(apt.zoom_meeting.zoom_meeting_id, "mid-noshift")


class AdminCalendarCampusTitleTests(TestCase):
    """관리자 캘린더 제목에만 대면 캠퍼스를 붙인다."""

    def setUp(self):
        self.client_user = User.objects.create_user(
            email="cal-campus-client@example.com",
            password="pass",
            name="김정옥",
            role=UserRole.CLIENT,
            status=UserStatus.ACTIVE,
        )
        self.counselor = User.objects.create_user(
            email="cal-campus-counselor@example.com",
            password="pass",
            name="박상담",
            role=UserRole.COUNSELOR,
            status=UserStatus.ACTIVE,
        )
        self.when = timezone.make_aware(datetime(2026, 8, 3, 14, 0))
        self.day_start = parse_calendar_bound("2026-08-03T00:00:00+09:00")
        self.day_end = parse_calendar_bound("2026-08-04T00:00:00+09:00")

    def _case(self, label, method):
        application = CounselingApplication.objects.create(
            client=self.client_user,
            counseling_types=["개인상담"],
            reason=label,
            counseling_method=method,
            status=ApplicationStatus.IN_PROGRESS,
        )
        return Case.objects.create(
            application=application,
            client=self.client_user,
            counselor=self.counselor,
            case_number=f"CASE-CAL-{label}",
            status=CaseStatus.ACTIVE,
            counseling_method=method,
        )

    def _event(self, *, method, campus="", session_number=2, when=None):
        case = self._case(f"{method}-{campus or 'blank'}-{session_number}-{when}", method)
        appointment = Appointment.objects.create(
            case=case,
            counselor=self.counselor,
            client=self.client_user,
            scheduled_at=when or self.when,
            duration_minutes=50,
            status=AppointmentStatus.CONFIRMED,
            session_number=session_number,
            confirmed_at=timezone.now(),
            in_person_campus=campus,
        )
        events = build_calendar_events(
            start=self.day_start,
            end=self.day_end,
            include_campus_in_title=True,
        )
        return appointment, next(item for item in events if item["id"] == str(appointment.pk))

    def test_jongno_guro_remote_and_blank_titles(self):
        _apt, jongno = self._event(method=CounselingMethod.IN_PERSON, campus=InPersonCampus.JONGNO)
        self.assertEqual(jongno["title"], "김정옥 (2회차/종로)")
        self.assertEqual(jongno["extendedProps"]["counselor_name"], "박상담")
        self.assertEqual(jongno["extendedProps"]["session_number"], 2)
        self.assertEqual(jongno["backgroundColor"], GCAL_IN_PERSON_COLORS["bg"])

        _apt, guro = self._event(
            method=CounselingMethod.IN_PERSON,
            campus=InPersonCampus.GURO,
            when=self.when + timedelta(hours=1),
        )
        self.assertEqual(guro["title"], "김정옥 (2회차/구로)")
        self.assertEqual(guro["backgroundColor"], GCAL_IN_PERSON_COLORS["bg"])

        _apt, blank = self._event(
            method=CounselingMethod.IN_PERSON,
            campus="",
            when=self.when + timedelta(hours=2),
        )
        self.assertEqual(blank["title"], "김정옥 (2회차/종로)")

        _apt, remote = self._event(
            method=CounselingMethod.REMOTE,
            campus=InPersonCampus.GURO,
            when=self.when + timedelta(hours=3),
        )
        self.assertEqual(remote["title"], "김정옥 (2회차)")
        self.assertNotIn("/구로", remote["title"])
        self.assertNotIn("/종로", remote["title"])

    def test_campus_change_updates_admin_title_only(self):
        appointment, before = self._event(
            method=CounselingMethod.IN_PERSON,
            campus=InPersonCampus.JONGNO,
        )
        self.assertEqual(before["title"], "김정옥 (2회차/종로)")

        counselor_events = build_calendar_events(
            start=self.day_start,
            end=self.day_end,
            counselor_id=self.counselor.pk,
        )
        counselor_title = next(
            item["title"] for item in counselor_events if item["id"] == str(appointment.pk)
        )
        self.assertEqual(counselor_title, "김정옥 (2회차)")

        appointment.in_person_campus = InPersonCampus.GURO
        appointment.save(update_fields=["in_person_campus", "updated_at"])
        events = build_calendar_events(
            start=self.day_start,
            end=self.day_end,
            include_campus_in_title=True,
        )
        after = next(item for item in events if item["id"] == str(appointment.pk))
        self.assertEqual(after["title"], "김정옥 (2회차/구로)")
        self.assertEqual(after["start"], before["start"])
        self.assertEqual(after["extendedProps"]["counselor_name"], "박상담")
        self.assertEqual(after["extendedProps"]["session_number"], 2)
        self.assertEqual(after["backgroundColor"], before["backgroundColor"])

    def test_mock_in_person_title_includes_jongno(self):
        events = get_mock_calendar_events()
        in_person = next(
            item for item in events if item["extendedProps"]["counseling_method"] == CounselingMethod.IN_PERSON
        )
        remote = next(
            item for item in events if item["extendedProps"]["counseling_method"] == CounselingMethod.REMOTE
        )
        self.assertEqual(in_person["title"], "박내담 (2회차/종로)")
        self.assertEqual(remote["title"], "김내담 (3회차)")
        self.assertEqual(in_person["backgroundColor"], GCAL_IN_PERSON_COLORS["bg"])
