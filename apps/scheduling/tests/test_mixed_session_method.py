"""대면 사례의 회기별 비대면 예약은 Zoom·정원·링크를 따로 계산한다."""

from datetime import timedelta
from threading import Barrier, Thread
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from apps.accounts.models import CounselorProfile, User, UserRole, UserStatus
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CaseStatus,
    CounselingApplication,
    CounselingMethod,
)
from apps.counseling.services import set_session_remote_method_exception
from apps.counseling.session_counseling_method import appointment_is_remote
from apps.scheduling.booking_calendar import build_booking_calendar_context
from apps.scheduling.booking_slots import build_booking_slots_for_date
from apps.scheduling.constants import DEFAULT_APPOINTMENT_DURATION_MINUTES
from apps.scheduling.in_person_room_capacity import count_overlapping_confirmed_in_person
from apps.scheduling.models import Appointment, AppointmentStatus
from apps.scheduling.services import (
    confirm_appointment_with_zoom,
    create_appointment_request,
    ensure_pending_session_appointment,
)
from apps.scheduling.zoom_capacity import count_buffer_overlapping_confirmed_remote
from apps.scheduling.zoom_links import resolve_appointment_zoom_join_url
from apps.sessions_app.models import ZoomMeeting


def _user(name, role):
    user = User.objects.create_user(
        email=f"{name}@mixed-method.example.com",
        password="pass12345",
        name=name,
        role=role,
        status=UserStatus.ACTIVE,
    )
    if role == UserRole.COUNSELOR:
        CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
    return user


def _case(client, counselor, label, method=CounselingMethod.IN_PERSON):
    application = CounselingApplication.objects.create(
        client=client,
        counseling_types=["진로상담"],
        reason=label,
        counseling_method=method,
        status=ApplicationStatus.IN_PROGRESS,
    )
    return Case.objects.create(
        application=application,
        client=client,
        counselor=counselor,
        case_number=f"MX-{label}",
        status=CaseStatus.ACTIVE,
        counseling_method=method,
        total_sessions=4,
        default_in_person_campus="" if method == CounselingMethod.REMOTE else "JONGNO",
        zoom_meeting_url="https://zoom.us/j/11111111111" if method == CounselingMethod.REMOTE else "",
    )


def _future(days=12, hour=15):
    return timezone.localtime(timezone.now() + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


@override_settings(ZOOM_LICENSED_USERS="host1@example.com,host2@example.com")
class MixedSessionMethodTests(TestCase):
    def setUp(self):
        self.client_user = _user("혼합내담", UserRole.CLIENT)
        self.counselor = _user("혼합상담", UserRole.COUNSELOR)
        self.case = _case(self.client_user, self.counselor, "MAIN")
        self.when = _future()

    def test_mixed_remote_booking_uses_zoom_capacity_not_room_capacity(self):
        set_session_remote_method_exception(self.case, 2)
        other_counselor = _user("혼합상담2", UserRole.COUNSELOR)
        remote_case = _case(
            _user("기존비대면", UserRole.CLIENT),
            other_counselor,
            "REMOTE",
            CounselingMethod.REMOTE,
        )
        Appointment.objects.create(
            case=remote_case,
            counselor=other_counselor,
            client=remote_case.client,
            scheduled_at=self.when,
            duration_minutes=50,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            session_number=1,
        )
        mixed = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=2,
            notify=False,
        )
        mixed.status = AppointmentStatus.CONFIRMED
        mixed.confirmed_at = timezone.now()
        mixed.save(update_fields=["status", "confirmed_at", "updated_at"])

        self.assertTrue(appointment_is_remote(mixed))
        self.assertEqual(
            count_buffer_overlapping_confirmed_remote(
                scheduled_at=self.when,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            ),
            2,
        )
        self.assertEqual(
            count_overlapping_confirmed_in_person(
                scheduled_at=self.when,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            ),
            0,
        )

    def test_booking_slots_and_calendar_treat_remote_exception_as_remote(self):
        set_session_remote_method_exception(self.case, 2)
        context = build_booking_calendar_context(
            self.case,
            session_number=2,
            role="client",
        )
        self.assertTrue(context["booking_calendar_remote"])
        in_person_context = build_booking_calendar_context(
            self.case,
            session_number=1,
            role="client",
        )
        self.assertFalse(in_person_context["booking_calendar_remote"])

        other = _case(
            _user("만석내담", UserRole.CLIENT),
            _user("만석상담", UserRole.COUNSELOR),
            "FULL",
            CounselingMethod.REMOTE,
        )
        Appointment.objects.create(
            case=other,
            counselor=other.counselor,
            client=other.client,
            scheduled_at=self.when,
            duration_minutes=50,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=timezone.now(),
        )
        other_b = _case(
            _user("만석내담2", UserRole.CLIENT),
            _user("만석상담2", UserRole.COUNSELOR),
            "FULL2",
            CounselingMethod.REMOTE,
        )
        Appointment.objects.create(
            case=other_b,
            counselor=other_b.counselor,
            client=other_b.client,
            scheduled_at=self.when,
            duration_minutes=50,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=timezone.now(),
        )
        slots = build_booking_slots_for_date(
            case=self.case,
            on_date=self.when.date(),
            session_number=2,
        )
        matching = [slot for slot in slots if slot.start == self.when]
        self.assertTrue(matching)
        self.assertEqual(matching[0].state, "zoom_full")

    def test_mixed_remote_does_not_fall_back_to_another_session_case_url(self):
        set_session_remote_method_exception(self.case, 2)
        mixed = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=2,
            notify=False,
        )
        self.case.zoom_meeting_url = "https://zoom.us/j/22222222222"
        self.case.save(update_fields=["zoom_meeting_url"])
        self.assertEqual(resolve_appointment_zoom_join_url(mixed, self.case), "")
        ZoomMeeting.objects.create(
            appointment=mixed,
            zoom_meeting_id="999",
            join_url="https://zoom.us/j/33333333333",
        )
        mixed.refresh_from_db()
        self.assertEqual(
            resolve_appointment_zoom_join_url(mixed, self.case),
            "https://zoom.us/j/33333333333",
        )

    def test_ordinary_remote_case_keeps_case_url_fallback(self):
        remote_case = _case(
            _user("일반비대면내담", UserRole.CLIENT),
            _user("일반비대면상담", UserRole.COUNSELOR),
            "PLAIN",
            CounselingMethod.REMOTE,
        )
        appointment = create_appointment_request(
            case=remote_case,
            client=remote_case.client,
            scheduled_at=self.when,
            session_number=1,
            notify=False,
        )
        self.assertEqual(appointment.counseling_method, "")
        self.assertEqual(
            resolve_appointment_zoom_join_url(appointment, remote_case),
            "https://zoom.us/j/11111111111",
        )

    def test_confirm_mixed_remote_creates_zoom_and_does_not_sync_case_url(self):
        set_session_remote_method_exception(self.case, 2)
        pending = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=2,
            notify=False,
        )
        zoom = ZoomMeeting(
            appointment=pending,
            zoom_meeting_id="444",
            join_url="https://zoom.us/j/44444444444",
        )
        with patch(
            "apps.scheduling.services._create_zoom_meeting_for_appointment",
            return_value=(zoom, zoom.join_url),
        ):
            confirmed, _meeting = confirm_appointment_with_zoom(pending, notify=False)
        confirmed.refresh_from_db()
        self.case.refresh_from_db()
        self.assertEqual(confirmed.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(confirmed.counseling_method, CounselingMethod.REMOTE)
        self.assertEqual(self.case.zoom_meeting_url, "")


class MixedSessionMethodBookingTransactionTests(TransactionTestCase):
    def test_pending_session_booking_locks_the_case_outside_testcase_atomic(self):
        client = _user("잠금내담", UserRole.CLIENT)
        counselor = _user("잠금상담", UserRole.COUNSELOR)
        case = _case(client, counselor, "LOCK")
        appointment = ensure_pending_session_appointment(
            case=case,
            client=client,
            session_number=1,
            scheduled_at=_future(days=15, hour=14),
            notify=False,
        )
        self.assertEqual(appointment.status, AppointmentStatus.PENDING)
        self.assertEqual(appointment.counseling_method, "")


class MixedSessionMethodConcurrencyTests(TransactionTestCase):
    def test_exception_save_and_booking_do_not_cross(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL에서만 예외 저장과 예약의 잠금을 검증한다.")

        client = _user("동시내담", UserRole.CLIENT)
        counselor = _user("동시상담", UserRole.COUNSELOR)
        case = _case(client, counselor, "RACE")
        when = _future(days=16, hour=11)
        barrier = Barrier(2)
        results = {}

        def save_exception():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                set_session_remote_method_exception(case, 2)
                results["exception"] = "saved"
            except Exception as exc:
                results["exception"] = str(exc)
            finally:
                close_old_connections()

        def book():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                appointment = create_appointment_request(
                    case=case,
                    client=client,
                    scheduled_at=when,
                    session_number=2,
                    notify=False,
                )
                results["booking"] = appointment.counseling_method
            except Exception as exc:
                results["booking"] = str(exc)
            finally:
                close_old_connections()

        threads = [Thread(target=save_exception), Thread(target=book)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        appointment = Appointment.objects.filter(case=case, session_number=2).first()
        exception_saved = results.get("exception") == "saved"
        if appointment is None:
            self.assertTrue(exception_saved, results)
            return
        if exception_saved:
            self.assertEqual(appointment.counseling_method, CounselingMethod.REMOTE)
        else:
            self.assertEqual(appointment.counseling_method, "")
            self.assertIn("예약이 있는 회기", results.get("exception", ""))
