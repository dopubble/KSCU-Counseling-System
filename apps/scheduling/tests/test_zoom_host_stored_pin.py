"""이미 생성된 Zoom 회의의 호스트를 유지한 채 빈 계정만 배정한다."""

from datetime import datetime, timedelta
from threading import Barrier, Lock, Thread
from unittest.mock import patch
from zoneinfo import ZoneInfo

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
from apps.scheduling.models import Appointment, AppointmentStatus
from apps.scheduling.remote_zoom_capacity import REMOTE_ZOOM_CAPACITY_FULL_MESSAGE
from apps.scheduling.services import (
    AppointmentServiceError,
    attach_zoom_meeting_to_confirmed_appointment,
    confirm_appointment_with_zoom,
    reschedule_confirmed_appointment,
)
from apps.scheduling.zoom_hosts import assign_host_emails_for_appointments
from apps.sessions_app.models import ZoomMeeting

KST = ZoneInfo("Asia/Seoul")
HOST_01 = "host1@example.com"
HOST_02 = "host2@example.com"
LICENSED = f"{HOST_01},{HOST_02}"


def _client(name: str) -> User:
    return User.objects.create_user(
        email=f"{name}@example.com",
        password="pass12345",
        name=name,
        role=UserRole.CLIENT,
        status=UserStatus.ACTIVE,
    )


def _counselor(name: str) -> User:
    user = User.objects.create_user(
        email=f"{name}@example.com",
        password="pass12345",
        name=name,
        role=UserRole.COUNSELOR,
        status=UserStatus.ACTIVE,
    )
    CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
    return user


def _case(client: User, counselor: User, label: str) -> Case:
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
        case_number=label,
        status=CaseStatus.ACTIVE,
        counseling_method=CounselingMethod.REMOTE,
    )


def _appointment(case: Case, when, *, status, confirmed_at=None) -> Appointment:
    return Appointment.objects.create(
        case=case,
        counselor=case.counselor,
        client=case.client,
        scheduled_at=when,
        duration_minutes=50,
        status=status,
        confirmed_at=confirmed_at,
    )


def _zoom(appointment: Appointment, meeting_id: str, host: str) -> ZoomMeeting:
    return ZoomMeeting.objects.create(
        appointment=appointment,
        zoom_meeting_id=meeting_id,
        join_url=f"https://zoom.example/j/{meeting_id}",
        start_url=f"https://zoom.example/s/{meeting_id}",
        zoom_host_email=host,
    )


class _ZoomApi:
    def __init__(self):
        self.created: list[dict] = []
        self.deleted: list[str] = []
        self.updated: list[str] = []
        self._n = 0
        self._lock = Lock()

    def create(self, **kwargs):
        with self._lock:
            self._n += 1
            meeting_id = f"910{self._n}"
        host = kwargs.get("host_user_email")
        payload = {
            "id": meeting_id,
            "join_url": f"https://zoom.example/j/{meeting_id}",
            "start_url": f"https://zoom.example/s/{meeting_id}",
            "password": "",
            "host": host,
        }
        with self._lock:
            self.created.append(payload)
        return payload

    def get(self, meeting_id):
        return {
            "id": meeting_id,
            "join_url": f"https://zoom.example/j/{meeting_id}",
            "start_url": f"https://zoom.example/s/{meeting_id}",
        }

    def patch_settings(self, meeting_id):
        return None

    def update(self, meeting_id, **kwargs):
        self.updated.append(str(meeting_id))
        return self.get(meeting_id)

    def delete(self, meeting_id):
        self.deleted.append(str(meeting_id))


@override_settings(
    ZOOM_LICENSED_USERS=LICENSED,
    ZOOM_HOST_BUFFER_MINUTES=30,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class StoredZoomHostPinTests(TestCase):
    def setUp(self):
        self.when = timezone.make_aware(datetime(2026, 12, 3, 20, 0), KST)
        self.api = _ZoomApi()
        self.patches = [
            patch(
                "apps.scheduling.services.create_zoom_meeting",
                side_effect=self.api.create,
            ),
            patch(
                "apps.scheduling.services.get_zoom_meeting",
                side_effect=self.api.get,
            ),
            patch(
                "apps.scheduling.services.update_zoom_meeting_participant_settings",
                side_effect=self.api.patch_settings,
            ),
            patch(
                "apps.scheduling.services.update_zoom_meeting",
                side_effect=self.api.update,
            ),
            patch(
                "apps.scheduling.services.delete_zoom_meeting",
                side_effect=self.api.delete,
            ),
        ]
        for item in self.patches:
            item.start()
        self.addCleanup(lambda: [item.stop() for item in self.patches])

    def test_confirm_locks_the_zoom_pool_before_creating_the_meeting(self):
        pending = _appointment(
            _case(_client("잠금내담"), _counselor("잠금상담"), "PIN-L1"),
            self.when,
            status=AppointmentStatus.PENDING,
        )
        order: list[str] = []

        def lock():
            order.append("lock")

        def create(**kwargs):
            order.append("create")
            return self.api.create(**kwargs)

        with (
            patch(
                "apps.scheduling.zoom_host_lock.lock_remote_zoom_host_pool",
                side_effect=lock,
            ),
            patch("apps.scheduling.services.create_zoom_meeting", side_effect=create),
        ):
            confirm_appointment_with_zoom(pending, notify=False)
        self.assertEqual(order[:2], ["lock", "create"])

    def test_new_booking_uses_zoom1_when_existing_meeting_stays_on_zoom2(self):
        """12월 3일 사례: 기존 회의가 Zoom 2여도 새 확정은 비어 있는 Zoom 1을 받는다."""
        existing = _appointment(
            _case(_client("기존내담"), _counselor("기존상담"), "PIN-OLD"),
            self.when,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=self.when - timedelta(days=12),
        )
        _zoom(existing, "84521159655", HOST_02)
        pending = _appointment(
            _case(_client("신규내담"), _counselor("신규상담"), "PIN-NEW"),
            self.when,
            status=AppointmentStatus.PENDING,
        )

        confirm_appointment_with_zoom(pending, notify=False)

        existing.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(existing.zoom_meeting.zoom_meeting_id, "84521159655")
        self.assertEqual(existing.zoom_meeting.zoom_host_email, HOST_02)
        self.assertEqual(pending.zoom_meeting.zoom_host_email, HOST_01)
        self.assertEqual(self.api.created[0]["host"], HOST_01)
        self.assertEqual(
            pending.zoom_meeting.join_url,
            "https://zoom.example/j/9101",
        )
        self.assertEqual(existing.scheduled_at, self.when)
        self.assertEqual(pending.scheduled_at, self.when)

    def test_two_new_confirms_at_the_same_time_use_both_accounts(self):
        first = _appointment(
            _case(_client("동시1"), _counselor("상담1"), "PIN-C1"),
            self.when,
            status=AppointmentStatus.PENDING,
        )
        second = _appointment(
            _case(_client("동시2"), _counselor("상담2"), "PIN-C2"),
            self.when,
            status=AppointmentStatus.PENDING,
        )
        confirm_appointment_with_zoom(first, notify=False)
        confirm_appointment_with_zoom(second, notify=False)
        hosts = {
            first.zoom_meeting.zoom_host_email,
            Appointment.objects.get(pk=second.pk).zoom_meeting.zoom_host_email,
        }
        self.assertEqual(hosts, {HOST_01, HOST_02})

    def test_third_same_time_booking_is_rejected_with_the_existing_full_message(self):
        for label, host, meeting_id in (
            ("PIN-F1", HOST_01, "7001"),
            ("PIN-F2", HOST_02, "7002"),
        ):
            appointment = _appointment(
                _case(_client(label), _counselor(f"c-{label}"), label),
                self.when,
                status=AppointmentStatus.CONFIRMED,
                confirmed_at=self.when - timedelta(days=1),
            )
            _zoom(appointment, meeting_id, host)
        pending = _appointment(
            _case(_client("PIN-F3"), _counselor("c-PIN-F3"), "PIN-F3"),
            self.when,
            status=AppointmentStatus.PENDING,
        )
        with self.assertRaises(AppointmentServiceError) as ctx:
            confirm_appointment_with_zoom(pending, notify=False)
        self.assertEqual(str(ctx.exception), REMOTE_ZOOM_CAPACITY_FULL_MESSAGE)
        self.assertEqual(self.api.created, [])
        pending.refresh_from_db()
        self.assertEqual(pending.status, AppointmentStatus.PENDING)

    def test_partial_overlap_uses_the_other_account_and_blocks_a_third(self):
        first = _appointment(
            _case(_client("겹침1"), _counselor("겹상담1"), "PIN-P1"),
            self.when,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=self.when - timedelta(days=2),
        )
        _zoom(first, "7011", HOST_01)
        second = _appointment(
            _case(_client("겹침2"), _counselor("겹상담2"), "PIN-P2"),
            self.when + timedelta(minutes=30),
            status=AppointmentStatus.PENDING,
        )
        confirm_appointment_with_zoom(second, notify=False)
        second.refresh_from_db()
        self.assertEqual(second.zoom_meeting.zoom_host_email, HOST_02)

        third = _appointment(
            _case(_client("겹침3"), _counselor("겹상담3"), "PIN-P3"),
            self.when + timedelta(minutes=40),
            status=AppointmentStatus.PENDING,
        )
        with self.assertRaises(AppointmentServiceError) as ctx:
            confirm_appointment_with_zoom(third, notify=False)
        self.assertEqual(str(ctx.exception), REMOTE_ZOOM_CAPACITY_FULL_MESSAGE)

    def test_reschedule_onto_a_busy_host_moves_only_that_meeting(self):
        stay = _appointment(
            _case(_client("유지"), _counselor("유지상담"), "PIN-R1"),
            self.when,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=self.when - timedelta(days=3),
        )
        _zoom(stay, "7021", HOST_02)
        moving = _appointment(
            _case(_client("이동"), _counselor("이동상담"), "PIN-R2"),
            self.when - timedelta(days=7),
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=self.when - timedelta(days=10),
        )
        _zoom(moving, "7022", HOST_02)

        reschedule_confirmed_appointment(
            moving,
            new_scheduled_at=self.when,
            skip_availability=True,
            notify_zoom_link_change=False,
        )

        stay.refresh_from_db()
        moving.refresh_from_db()
        self.assertEqual(stay.zoom_meeting.zoom_meeting_id, "7021")
        self.assertEqual(stay.zoom_meeting.zoom_host_email, HOST_02)
        self.assertEqual(stay.scheduled_at, self.when)
        self.assertEqual(moving.scheduled_at, self.when)
        self.assertEqual(moving.zoom_meeting.zoom_host_email, HOST_01)
        self.assertNotEqual(moving.zoom_meeting.zoom_meeting_id, "7022")
        self.assertEqual(
            moving.zoom_meeting.join_url,
            f"https://zoom.example/j/{moving.zoom_meeting.zoom_meeting_id}",
        )
        self.assertEqual(self.api.created[0]["host"], HOST_01)
        self.assertEqual(self.api.deleted, ["7022"])

    def test_reschedule_to_an_empty_slot_keeps_the_existing_meeting(self):
        moving = _appointment(
            _case(_client("빈시간"), _counselor("빈상담"), "PIN-E1"),
            self.when - timedelta(days=7),
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=self.when - timedelta(days=8),
        )
        _zoom(moving, "7031", HOST_02)
        reschedule_confirmed_appointment(
            moving,
            new_scheduled_at=self.when,
            skip_availability=True,
            notify_zoom_link_change=False,
        )
        moving.refresh_from_db()
        self.assertEqual(moving.zoom_meeting.zoom_meeting_id, "7031")
        self.assertEqual(moving.zoom_meeting.zoom_host_email, HOST_02)
        self.assertEqual(moving.zoom_meeting.join_url, "https://zoom.example/j/7031")
        self.assertEqual(self.api.updated, ["7031"])
        self.assertEqual(self.api.created, [])

    def test_reschedule_is_blocked_when_both_accounts_are_busy(self):
        for label, host, meeting_id in (
            ("PIN-B1", HOST_01, "7041"),
            ("PIN-B2", HOST_02, "7042"),
        ):
            appointment = _appointment(
                _case(_client(label), _counselor(f"c-{label}"), label),
                self.when,
                status=AppointmentStatus.CONFIRMED,
                confirmed_at=self.when - timedelta(days=1),
            )
            _zoom(appointment, meeting_id, host)
        moving = _appointment(
            _case(_client("PIN-B3"), _counselor("c-PIN-B3"), "PIN-B3"),
            self.when - timedelta(days=7),
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=self.when - timedelta(days=8),
        )
        _zoom(moving, "7043", HOST_01)
        original = moving.scheduled_at
        with self.assertRaises(AppointmentServiceError) as ctx:
            reschedule_confirmed_appointment(
                moving,
                new_scheduled_at=self.when,
                skip_availability=True,
                notify_zoom_link_change=False,
            )
        self.assertEqual(str(ctx.exception), REMOTE_ZOOM_CAPACITY_FULL_MESSAGE)
        moving.refresh_from_db()
        self.assertEqual(moving.scheduled_at, original)
        self.assertEqual(moving.zoom_meeting.zoom_meeting_id, "7043")
        self.assertEqual(self.api.deleted, [])
        self.assertEqual(self.api.created, [])

    def test_reusing_an_existing_meeting_rechecks_the_host(self):
        peer = _appointment(
            _case(_client("재사용옆"), _counselor("재사용상담1"), "PIN-U1"),
            self.when,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=self.when - timedelta(days=4),
        )
        _zoom(peer, "7051", HOST_02)
        reused = _appointment(
            _case(_client("재사용"), _counselor("재사용상담2"), "PIN-U2"),
            self.when,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=self.when - timedelta(days=1),
        )
        existing = _zoom(reused, "7052", HOST_02)

        with patch(
            "apps.scheduling.services._sync_zoom_meeting_from_api",
            return_value=existing,
        ):
            attached = attach_zoom_meeting_to_confirmed_appointment(reused)

        peer.refresh_from_db()
        self.assertEqual(peer.zoom_meeting.zoom_meeting_id, "7051")
        self.assertEqual(attached.zoom_host_email, HOST_01)
        self.assertEqual(attached.join_url, f"https://zoom.example/j/{attached.zoom_meeting_id}")
        self.assertEqual(self.api.created[0]["host"], HOST_01)
        self.assertEqual(self.api.deleted, ["7052"])

    def test_planner_without_pin_still_rewrites_a_stored_zoom2_meeting(self):
        """감사 도구의 기본 배정은 기존 회의를 실제로 옮기지 않고 첫 빈 계정을 다시 계산한다."""
        day = self.when
        stored = _appointment(
            _case(_client("계획기존"), _counselor("계획상담1"), "PIN-G1"),
            day,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=day - timedelta(days=12),
        )
        _zoom(stored, "7061", HOST_02)
        pending = _appointment(
            _case(_client("계획신규"), _counselor("계획상담2"), "PIN-G2"),
            day,
            status=AppointmentStatus.PENDING,
        )
        stored.zoom_meeting = stored.zoom_meeting
        emails = assign_host_emails_for_appointments([stored, pending])
        self.assertEqual(emails[str(stored.pk)], HOST_01)
        self.assertEqual(emails[str(pending.pk)], HOST_02)

        pinned = assign_host_emails_for_appointments(
            [stored, pending],
            pin_stored_hosts=True,
        )
        self.assertEqual(pinned[str(stored.pk)], HOST_02)
        self.assertEqual(pinned[str(pending.pk)], HOST_01)


@override_settings(
    ZOOM_LICENSED_USERS=LICENSED,
    ZOOM_HOST_BUFFER_MINUTES=30,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class ZoomHostConcurrentConfirmTests(TransactionTestCase):
    def test_two_simultaneous_confirms_receive_different_hosts(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL pg_advisory_xact_lock 직렬화는 PostgreSQL에서만 검증한다.")

        when = timezone.make_aware(datetime(2026, 12, 10, 20, 0), KST)
        first = _appointment(
            _case(_client("경합1"), _counselor("경합상담1"), "PIN-X1"),
            when,
            status=AppointmentStatus.PENDING,
        )
        second = _appointment(
            _case(_client("경합2"), _counselor("경합상담2"), "PIN-X2"),
            when,
            status=AppointmentStatus.PENDING,
        )
        api = _ZoomApi()
        barrier = Barrier(2)
        results: list[str] = []

        def confirm(appointment_id):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                appointment = Appointment.objects.get(pk=appointment_id)
                confirm_appointment_with_zoom(appointment, notify=False)
                results.append("confirmed")
            except AppointmentServiceError as exc:
                results.append(str(exc))
            finally:
                close_old_connections()

        with (
            patch("apps.scheduling.services.create_zoom_meeting", side_effect=api.create),
            patch("apps.scheduling.services.get_zoom_meeting", side_effect=api.get),
            patch(
                "apps.scheduling.services.update_zoom_meeting_participant_settings",
                side_effect=api.patch_settings,
            ),
            patch("apps.scheduling.services.update_zoom_meeting", side_effect=api.update),
            patch("apps.scheduling.services.delete_zoom_meeting", side_effect=api.delete),
        ):
            threads = [
                Thread(target=confirm, args=(first.pk,)),
                Thread(target=confirm, args=(second.pk,)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

        self.assertEqual(sorted(results), ["confirmed", "confirmed"])
        hosts = set(
            ZoomMeeting.objects.filter(
                appointment_id__in=[first.pk, second.pk]
            ).values_list("zoom_host_email", flat=True)
        )
        self.assertEqual(hosts, {HOST_01, HOST_02})
