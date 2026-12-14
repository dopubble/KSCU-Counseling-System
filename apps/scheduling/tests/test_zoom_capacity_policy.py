"""80분 버퍼·최대 2건 비대면 용량 정책 테스트."""

from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import CounselorProfile, User, UserRole, UserStatus
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CaseStatus,
    CounselingApplication,
    CounselingMethod,
)
from apps.scheduling.constants import DEFAULT_APPOINTMENT_DURATION_MINUTES
from apps.scheduling.models import Appointment, AppointmentStatus
from apps.scheduling.remote_zoom_capacity import (
    REMOTE_ZOOM_CAPACITY_FULL_MESSAGE,
    is_remote_zoom_slot_available,
    remote_zoom_buffer_overlapping_remaining,
)
from apps.scheduling.services import AppointmentServiceError, confirm_appointment_with_zoom
from apps.scheduling.validators import validate_remote_zoom_concurrency
from apps.scheduling.zoom_capacity import (
    count_buffer_overlapping_confirmed_remote,
    is_remote_zoom_buffer_slot_available,
    remote_zoom_licensed_slot_limit,
)


def _create_client(name: str = "내담자") -> User:
    return User.objects.create_user(
        email=f"{name}@example.com",
        password="pass12345",
        name=name,
        role=UserRole.CLIENT,
        status=UserStatus.ACTIVE,
    )


def _create_counselor(name: str = "상담사") -> User:
    user = User.objects.create_user(
        email=f"{name}@example.com",
        password="pass12345",
        name=name,
        role=UserRole.COUNSELOR,
        status=UserStatus.ACTIVE,
    )
    CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
    return user


def _create_remote_case(client: User, counselor: User, label: str) -> Case:
    application = CounselingApplication.objects.create(
        client=client,
        counseling_types=["진로상담"],
        reason=label,
        counseling_method=CounselingMethod.REMOTE,
        status=ApplicationStatus.IN_PROGRESS,
    )
    return Case.objects.create(
        application=application,
        client=client,
        counselor=counselor,
        case_number=f"CASE-{label}",
        status=CaseStatus.ACTIVE,
        counseling_method=CounselingMethod.REMOTE,
    )


def _create_confirmed_remote(
    case: Case,
    *,
    scheduled_at,
    counselor: User | None = None,
) -> Appointment:
    apt = Appointment.objects.create(
        case=case,
        counselor=counselor or case.counselor,
        client=case.client,
        scheduled_at=scheduled_at,
        duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
        status=AppointmentStatus.CONFIRMED,
        confirmed_at=timezone.now(),
    )
    return apt


@override_settings(
    ZOOM_LICENSED_USERS="host1@example.com,host2@example.com",
    ZOOM_HOST_BUFFER_MINUTES=30,
)
class RemoteZoomCapacityPolicyTests(TestCase):
    def setUp(self):
        self.base = timezone.now().replace(
            hour=10, minute=0, second=0, microsecond=0
        ) + timedelta(days=14)
        self.counselor_a = _create_counselor("상담사A")
        self.counselor_b = _create_counselor("상담사B")

    def test_licensed_slot_limit_is_two(self):
        self.assertEqual(remote_zoom_licensed_slot_limit(), 2)

    def test_staggered_overlap_counts_two_within_buffer_window(self):
        client1 = _create_client("내담자1")
        client2 = _create_client("내담자2")
        case1 = _create_remote_case(client1, self.counselor_a, "A")
        case2 = _create_remote_case(client2, self.counselor_b, "B")
        _create_confirmed_remote(case1, scheduled_at=self.base)
        _create_confirmed_remote(case2, scheduled_at=self.base + timedelta(minutes=30))

        count = count_buffer_overlapping_confirmed_remote(
            scheduled_at=self.base + timedelta(minutes=30),
            duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
        )
        self.assertEqual(count, 2)

    def test_third_slot_in_buffer_window_blocked(self):
        client1 = _create_client("내담자1")
        client2 = _create_client("내담자2")
        case1 = _create_remote_case(client1, self.counselor_a, "A")
        case2 = _create_remote_case(client2, self.counselor_b, "B")
        _create_confirmed_remote(case1, scheduled_at=self.base)
        _create_confirmed_remote(case2, scheduled_at=self.base + timedelta(minutes=30))

        self.assertFalse(
            is_remote_zoom_buffer_slot_available(
                scheduled_at=self.base + timedelta(hours=1),
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            )
        )
        self.assertEqual(
            remote_zoom_buffer_overlapping_remaining(
                scheduled_at=self.base + timedelta(hours=1),
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            ),
            0,
        )

    def test_non_overlapping_after_buffer_allowed(self):
        client1 = _create_client("내담자1")
        case1 = _create_remote_case(client1, self.counselor_a, "A")
        _create_confirmed_remote(case1, scheduled_at=self.base)

        # 10:00 + 50분 + 30분 버퍼 = 11:20 종료 → 11:30부터 여유
        self.assertTrue(
            is_remote_zoom_buffer_slot_available(
                scheduled_at=self.base + timedelta(hours=1, minutes=30),
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            )
        )

    def test_confirm_rejects_third_overlapping_within_buffer_window(self):
        client1 = _create_client("내담자1")
        client2 = _create_client("내담자2")
        client3 = _create_client("내담자3")
        counselor_c = _create_counselor("상담사C")
        case1 = _create_remote_case(client1, self.counselor_a, "A")
        case2 = _create_remote_case(client2, self.counselor_b, "B")
        case3 = _create_remote_case(client3, counselor_c, "C")
        _create_confirmed_remote(case1, scheduled_at=self.base)
        _create_confirmed_remote(case2, scheduled_at=self.base + timedelta(minutes=30))

        pending = Appointment.objects.create(
            case=case3,
            counselor=case3.counselor,
            client=case3.client,
            scheduled_at=self.base + timedelta(hours=1),
            duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            status=AppointmentStatus.PENDING,
        )

        with patch("apps.scheduling.services._create_zoom_meeting_for_appointment"):
            with self.assertRaises(AppointmentServiceError) as ctx:
                confirm_appointment_with_zoom(pending, notify=False)
            self.assertEqual(str(ctx.exception), REMOTE_ZOOM_CAPACITY_FULL_MESSAGE)

    def test_appointment_clean_rejects_over_capacity(self):
        client1 = _create_client("내담자1")
        client2 = _create_client("내담자2")
        case1 = _create_remote_case(client1, self.counselor_a, "A")
        case2 = _create_remote_case(client2, self.counselor_b, "B")
        _create_confirmed_remote(case1, scheduled_at=self.base)
        _create_confirmed_remote(case2, scheduled_at=self.base + timedelta(minutes=30))

        client3 = _create_client("내담자3")
        case3 = _create_remote_case(client3, self.counselor_a, "C")
        overflow = Appointment(
            case=case3,
            counselor=case3.counselor,
            client=case3.client,
            scheduled_at=self.base + timedelta(hours=1),
            duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=timezone.now(),
        )
        with self.assertRaises(ValidationError):
            validate_remote_zoom_concurrency(overflow)

    def test_is_remote_zoom_slot_available_requires_host_after_capacity(self):
        client1 = _create_client("내담자1")
        client2 = _create_client("내담자2")
        case1 = _create_remote_case(client1, self.counselor_a, "A")
        case2 = _create_remote_case(client2, self.counselor_b, "B")
        _create_confirmed_remote(case1, scheduled_at=self.base)
        _create_confirmed_remote(case2, scheduled_at=self.base + timedelta(minutes=30))

        self.assertFalse(
            is_remote_zoom_slot_available(
                scheduled_at=self.base + timedelta(hours=1),
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            )
        )

    def test_booking_slot_10am_zoom_full_and_zero_remaining_when_11am_has_two(self):
        """11:00 확정 2건 → 10:00 슬롯 zoom_full, 비대면 여석 0 (상담사 UI)."""
        from datetime import datetime, time as time_cls

        from apps.scheduling.availability import local_timezone
        from apps.scheduling.booking_slots import build_booking_slots_for_date
        from apps.scheduling.models import CounselorAvailability

        tz = local_timezone()
        on_date = self.base.date()
        eleven = timezone.make_aware(datetime.combine(on_date, time_cls(11, 0)), tz)

        CounselorAvailability.objects.create(
            counselor=self.counselor_a,
            is_recurring=True,
            day_of_week=on_date.weekday(),
            start_time=time_cls(9, 0),
            end_time=time_cls(22, 0),
            is_available=True,
        )

        client1 = _create_client("내담자1")
        client2 = _create_client("내담자2")
        case1 = _create_remote_case(client1, self.counselor_a, "A")
        case2 = _create_remote_case(client2, self.counselor_b, "B")
        _create_confirmed_remote(case1, scheduled_at=eleven)
        _create_confirmed_remote(case2, scheduled_at=eleven)

        booker = _create_client("예약시도")
        counselor_c = _create_counselor("상담사C")
        CounselorAvailability.objects.create(
            counselor=counselor_c,
            is_recurring=True,
            day_of_week=on_date.weekday(),
            start_time=time_cls(9, 0),
            end_time=time_cls(22, 0),
            is_available=True,
        )
        booker_case = _create_remote_case(booker, counselor_c, "BOOK")
        slots = build_booking_slots_for_date(
            case=booker_case,
            on_date=on_date,
            include_venue_remainings=True,
        )
        slot_10 = next(s for s in slots if s.start.hour == 10 and s.start.minute == 0)
        slot_11 = next(s for s in slots if s.start.hour == 11 and s.start.minute == 0)

        self.assertEqual(slot_10.state, "zoom_full")
        self.assertEqual(slot_10.zoom_remaining, 0)
        self.assertEqual(slot_11.state, "zoom_full")
        self.assertEqual(slot_11.zoom_remaining, 0)

    def test_schedule_form_validates_without_case_on_instance(self):
        """상담사 직접 예약 폼 — case 미연결 인스턴스 full_clean 시 500 방지."""
        from apps.scheduling.forms import AppointmentScheduleForm

        when = self.base + timedelta(hours=2)
        form = AppointmentScheduleForm(
            {
                "scheduled_at": when.strftime("%Y-%m-%dT%H:%M"),
                "duration_minutes": str(DEFAULT_APPOINTMENT_DURATION_MINUTES),
            },
            counselor_label=True,
            calendar_picker=True,
        )
        self.assertTrue(form.is_valid(), form.errors)


@override_settings(ZOOM_LICENSED_USERS="host1@example.com,host2@example.com")
class RemoteBufferTenMinuteBoundaryTests(TestCase):
    """기본 여유 10분이면 19:00 상담 종료 시각과 20:00 시작은 겹치지 않는다."""

    def setUp(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        seoul = ZoneInfo("Asia/Seoul")
        self.at_19 = datetime(2026, 12, 15, 19, 0, tzinfo=seoul)
        self.at_20 = datetime(2026, 12, 15, 20, 0, tzinfo=seoul)
        self.counselor_a = _create_counselor("19시상담사")
        self.counselor_b = _create_counselor("20시상담사")
        self.counselor_c = _create_counselor("추가상담사")

    def test_default_buffer_is_10_and_env_override_wins(self):
        from django.conf import settings

        from apps.reports.appointment_calendar import get_zoom_host_buffer_minutes
        from apps.scheduling.constants import DEFAULT_ZOOM_HOST_BUFFER_MINUTES

        self.assertEqual(DEFAULT_ZOOM_HOST_BUFFER_MINUTES, 10)
        self.assertEqual(settings.ZOOM_HOST_BUFFER_MINUTES, 10)
        self.assertEqual(get_zoom_host_buffer_minutes(), 10)
        with override_settings(ZOOM_HOST_BUFFER_MINUTES=30):
            self.assertEqual(get_zoom_host_buffer_minutes(), 30)

    def test_19_then_20_is_available_and_second_19_fits_beside_existing_20(self):
        from apps.scheduling.booking_slots import counselor_has_overlapping_appointment

        case_19 = _create_remote_case(
            _create_client("기존19내담"), self.counselor_a, "B19"
        )
        case_20 = _create_remote_case(
            _create_client("기존20내담"), self.counselor_b, "B20"
        )
        _create_confirmed_remote(case_19, scheduled_at=self.at_19)
        _create_confirmed_remote(case_20, scheduled_at=self.at_20)

        self.assertTrue(
            is_remote_zoom_slot_available(
                scheduled_at=self.at_20,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
                exclude_appointment_id=case_20.appointments.get().pk,
            )
        )
        self.assertEqual(
            count_buffer_overlapping_confirmed_remote(
                scheduled_at=self.at_19,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            ),
            1,
        )
        self.assertTrue(
            is_remote_zoom_slot_available(
                scheduled_at=self.at_19,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            )
        )
        self.assertTrue(
            counselor_has_overlapping_appointment(
                self.counselor_a.pk,
                self.at_19,
                DEFAULT_APPOINTMENT_DURATION_MINUTES,
            )
        )

    @override_settings(ZOOM_HOST_BUFFER_MINUTES=30)
    def test_30_minute_buffer_still_blocks_19_when_20_is_booked(self):
        case_19 = _create_remote_case(
            _create_client("버퍼30-19"), self.counselor_a, "C19"
        )
        case_20 = _create_remote_case(
            _create_client("버퍼30-20"), self.counselor_b, "C20"
        )
        _create_confirmed_remote(case_19, scheduled_at=self.at_19)
        _create_confirmed_remote(case_20, scheduled_at=self.at_20)
        self.assertFalse(
            is_remote_zoom_slot_available(
                scheduled_at=self.at_19,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            )
        )

    def test_admin_buffer_help_follows_effective_setting(self):
        from apps.scheduling.admin import RemoteZoomSchedulingSettingsForm

        form = RemoteZoomSchedulingSettingsForm()
        self.assertIn(
            "상담 50분+버퍼 10분(60분)",
            form.fields["simultaneous_session_capacity"].help_text,
        )
        with override_settings(ZOOM_HOST_BUFFER_MINUTES=30):
            overridden = RemoteZoomSchedulingSettingsForm()
        self.assertIn(
            "상담 50분+버퍼 30분(80분)",
            overridden.fields["simultaneous_session_capacity"].help_text,
        )
