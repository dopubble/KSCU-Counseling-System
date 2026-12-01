"""대면 정원 직렬화와 취소 복귀 재검사."""

from datetime import timedelta
from threading import Barrier, Event, Thread
from unittest.mock import patch

from django.contrib import messages
from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import close_old_connections, connection, transaction
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.utils import timezone

from apps.accounts.models import CounselorProfile, User, UserRole, UserStatus
from apps.counseling.cancellation_policy import AppointmentOperationError
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CaseStatus,
    CounselingApplication,
    CounselingMethod,
)
from apps.counseling.services import (
    reject_appointment_cancel_request,
    set_session_in_person_campus,
    withdraw_appointment_cancel_request,
)
from apps.scheduling.admin import AppointmentAdmin
from apps.scheduling.constants import (
    DEFAULT_APPOINTMENT_DURATION_MINUTES,
    IN_PERSON_CAMPUS_GURO,
    IN_PERSON_CAMPUS_JONGNO,
)
from apps.scheduling.in_person_room_capacity import (
    _IN_PERSON_CAPACITY_LOCK_NAMESPACE,
    IN_PERSON_GURO_ROOM_CAPACITY_FULL_MESSAGE,
    IN_PERSON_ROOM_CAPACITY_FULL_MESSAGE,
    ensure_in_person_room_capacity,
    lock_in_person_campus_capacity,
)
from apps.scheduling.models import Appointment, AppointmentStatus, InPersonCampus
from apps.scheduling.services import (
    AppointmentServiceError,
    confirm_appointment_with_zoom,
    create_and_confirm_appointment_by_counselor,
    create_appointment_request,
    reschedule_confirmed_appointment,
)


def _create_client(name: str) -> User:
    return User.objects.create_user(
        email=f"{name}@capacity-guard.example.com",
        password="pass12345",
        name=name,
        role=UserRole.CLIENT,
        status=UserStatus.ACTIVE,
    )


def _create_counselor(name: str) -> User:
    user = User.objects.create_user(
        email=f"{name}@capacity-guard.example.com",
        password="pass12345",
        name=name,
        role=UserRole.COUNSELOR,
        status=UserStatus.ACTIVE,
    )
    CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
    return user


def _create_case(client: User, counselor: User, label: str) -> Case:
    application = CounselingApplication.objects.create(
        client=client,
        counseling_types=["진로상담"],
        reason=label,
        counseling_method=CounselingMethod.IN_PERSON,
        status=ApplicationStatus.IN_PROGRESS,
    )
    return Case.objects.create(
        application=application,
        client=client,
        counselor=counselor,
        case_number=f"CASE-GUARD-{label}",
        status=CaseStatus.ACTIVE,
        counseling_method=CounselingMethod.IN_PERSON,
    )


def _appointment(case: Case, when, *, campus: str, status: str, session_number=None) -> Appointment:
    return Appointment.objects.create(
        case=case,
        counselor=case.counselor,
        client=case.client,
        scheduled_at=when,
        duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
        status=status,
        confirmed_at=timezone.now() if status == AppointmentStatus.CONFIRMED else None,
        in_person_campus=campus,
        session_number=session_number,
        cancel_reason="일정 취소 요청" if status == AppointmentStatus.CANCEL_PENDING else "",
        cancel_requested_at=timezone.now() if status == AppointmentStatus.CANCEL_PENDING else None,
    )


class InPersonCapacityRestoreTests(TestCase):
    def setUp(self):
        self.when = timezone.now().replace(
            hour=13, minute=0, second=0, microsecond=0
        ) + timedelta(days=9)
        self.counselor_a = _create_counselor("가드상담A")
        self.counselor_b = _create_counselor("가드상담B")
        self.case_a = _create_case(_create_client("가드내담A"), self.counselor_a, "A")
        self.case_b = _create_case(_create_client("가드내담B"), self.counselor_b, "B")

    def test_withdraw_keeps_cancel_pending_when_guro_is_full(self):
        _appointment(
            self.case_a,
            self.when,
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.CONFIRMED,
        )
        pending_cancel = _appointment(
            self.case_b,
            self.when + timedelta(minutes=20),
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.CANCEL_PENDING,
        )

        with self.assertRaises(AppointmentOperationError) as ctx:
            withdraw_appointment_cancel_request(pending_cancel)

        self.assertEqual(ctx.exception.code, "room_full")
        self.assertEqual(str(ctx.exception), IN_PERSON_GURO_ROOM_CAPACITY_FULL_MESSAGE)
        pending_cancel.refresh_from_db()
        self.assertEqual(pending_cancel.status, AppointmentStatus.CANCEL_PENDING)
        self.assertEqual(pending_cancel.cancel_reason, "일정 취소 요청")

    def test_reject_keeps_cancel_pending_when_jongno_is_full(self):
        counselor_c = _create_counselor("가드상담C")
        case_c = _create_case(_create_client("가드내담C"), counselor_c, "C")
        _appointment(
            self.case_a,
            self.when,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CONFIRMED,
        )
        _appointment(
            self.case_b,
            self.when + timedelta(minutes=25),
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CONFIRMED,
        )
        pending_cancel = _appointment(
            case_c,
            self.when + timedelta(minutes=10),
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CANCEL_PENDING,
        )

        with self.assertRaises(AppointmentOperationError) as ctx:
            reject_appointment_cancel_request(pending_cancel, reason="정원 확인")

        self.assertEqual(str(ctx.exception), IN_PERSON_ROOM_CAPACITY_FULL_MESSAGE)
        pending_cancel.refresh_from_db()
        self.assertEqual(pending_cancel.status, AppointmentStatus.CANCEL_PENDING)

    def test_withdraw_confirms_when_the_campus_has_a_free_seat(self):
        _appointment(
            self.case_a,
            self.when,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CONFIRMED,
        )
        pending_cancel = _appointment(
            self.case_b,
            self.when,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CANCEL_PENDING,
        )

        restored = withdraw_appointment_cancel_request(pending_cancel)

        self.assertEqual(restored.status, AppointmentStatus.CONFIRMED)
        pending_cancel.refresh_from_db()
        self.assertEqual(pending_cancel.cancel_reason, "")
        self.assertIsNone(pending_cancel.cancel_requested_at)

    def test_full_guro_does_not_block_jongno_restore(self):
        _appointment(
            self.case_a,
            self.when,
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.CONFIRMED,
        )
        pending_cancel = _appointment(
            self.case_b,
            self.when,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CANCEL_PENDING,
        )

        restored = withdraw_appointment_cancel_request(pending_cancel)

        self.assertEqual(restored.status, AppointmentStatus.CONFIRMED)

    def test_ensure_locks_campus_before_counting(self):
        appointment = _appointment(
            self.case_a,
            self.when,
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.PENDING,
        )
        order: list[str] = []

        def lock(campus):
            order.append(f"lock:{campus}")

        def count(**kwargs):
            order.append("count")
            return 0

        with (
            patch(
                "apps.scheduling.in_person_room_capacity.lock_in_person_campus_capacity",
                side_effect=lock,
            ),
            patch(
                "apps.scheduling.in_person_room_capacity.count_overlapping_confirmed_in_person",
                side_effect=count,
            ),
        ):
            ensure_in_person_room_capacity(appointment)

        self.assertEqual(order, [f"lock:{IN_PERSON_CAMPUS_GURO}", "count"])

    def test_postgresql_lock_uses_transaction_advisory_lock(self):
        with (
            patch("django.db.connection.cursor") as cursor,
            patch("django.db.connection.vendor", "postgresql"),
        ):
            entered = cursor.return_value.__enter__.return_value
            lock_in_person_campus_capacity(IN_PERSON_CAMPUS_GURO)
            sql, params = entered.execute.call_args[0]

        self.assertIn("pg_advisory_xact_lock", sql)
        self.assertEqual(params[1], 2)

    def test_admin_save_keeps_pending_when_guro_is_full(self):
        _appointment(
            self.case_a,
            self.when,
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.CONFIRMED,
        )
        pending = _appointment(
            self.case_b,
            self.when + timedelta(minutes=15),
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.PENDING,
        )
        request = RequestFactory().post("/admin/scheduling/appointment/add/")
        setattr(request, "session", "session")
        setattr(request, "_messages", FallbackStorage(request))
        pending.status = AppointmentStatus.CONFIRMED
        AppointmentAdmin(Appointment, AdminSite()).save_model(
            request,
            pending,
            None,
            change=True,
        )

        pending.refresh_from_db()
        self.assertEqual(pending.status, AppointmentStatus.PENDING)
        stored = list(messages.get_messages(request))
        self.assertTrue(stored)
        self.assertIn("기존 상태는 유지됩니다", stored[0].message)
        self.assertTrue(getattr(request, "_appointment_admin_room_save_failed", False))

    def test_reschedule_keeps_the_original_time_when_the_new_slot_is_full(self):
        _appointment(
            self.case_a,
            self.when,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CONFIRMED,
        )
        _appointment(
            self.case_b,
            self.when + timedelta(minutes=20),
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CONFIRMED,
        )
        counselor_c = _create_counselor("가드상담변경")
        case_c = _create_case(_create_client("가드내담변경"), counselor_c, "MOVE")
        original = self.when + timedelta(hours=4)
        moving = _appointment(
            case_c,
            original,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CONFIRMED,
        )

        with self.assertRaises(AppointmentServiceError) as ctx:
            reschedule_confirmed_appointment(
                moving,
                new_scheduled_at=self.when + timedelta(minutes=10),
            )

        self.assertEqual(str(ctx.exception), IN_PERSON_ROOM_CAPACITY_FULL_MESSAGE)
        moving.refresh_from_db()
        self.assertEqual(moving.scheduled_at, original)
        self.assertEqual(moving.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(moving.in_person_campus, InPersonCampus.JONGNO)

    def test_remote_confirmation_does_not_take_the_in_person_lock(self):
        application = CounselingApplication.objects.create(
            client=self.case_a.client,
            counseling_types=["진로상담"],
            reason="remote-lock",
            counseling_method=CounselingMethod.REMOTE,
            status=ApplicationStatus.IN_PROGRESS,
        )
        remote_case = Case.objects.create(
            application=application,
            client=self.case_a.client,
            counselor=self.counselor_a,
            case_number="CASE-GUARD-REMOTE",
            status=CaseStatus.ACTIVE,
            counseling_method=CounselingMethod.REMOTE,
        )
        pending = _appointment(
            remote_case,
            self.when + timedelta(hours=6),
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.PENDING,
        )
        with (
            patch(
                "apps.scheduling.in_person_room_capacity.lock_in_person_campus_capacity"
            ) as lock,
            patch(
                "apps.scheduling.services._create_zoom_meeting_for_appointment",
                side_effect=AppointmentServiceError("zoom-not-under-test"),
            ),
        ):
            with self.assertRaises(AppointmentServiceError):
                confirm_appointment_with_zoom(pending, notify=False)
        lock.assert_not_called()
        pending.refresh_from_db()
        self.assertEqual(pending.status, AppointmentStatus.PENDING)


class InPersonCapacitySerializationTests(TransactionTestCase):
    def test_two_counselors_cannot_take_the_last_guro_seat_together(self):
        if connection.vendor != "postgresql":
            self.skipTest(
                "PostgreSQL pg_advisory_xact_lock 직렬화는 PostgreSQL에서만 검증한다."
            )

        when = timezone.now().replace(
            hour=15, minute=0, second=0, microsecond=0
        ) + timedelta(days=11)
        counselor_a = _create_counselor("동시상담A")
        counselor_b = _create_counselor("동시상담B")
        case_a = _create_case(_create_client("동시내담A"), counselor_a, "RACE-A")
        case_b = _create_case(_create_client("동시내담B"), counselor_b, "RACE-B")
        first = _appointment(
            case_a,
            when,
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.PENDING,
        )
        second = _appointment(
            case_b,
            when + timedelta(minutes=30),
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.PENDING,
        )
        barrier = Barrier(2)
        results: list[tuple[str, str]] = []

        def confirm(appointment_id: str) -> None:
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                appointment = Appointment.objects.get(pk=appointment_id)
                confirm_appointment_with_zoom(appointment, notify=False)
                results.append((str(appointment_id), "confirmed"))
            except AppointmentServiceError as exc:
                results.append((str(appointment_id), str(exc)))
            finally:
                close_old_connections()

        threads = [
            Thread(target=confirm, args=(str(first.pk),)),
            Thread(target=confirm, args=(str(second.pk),)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(len(results), 2)
        confirmed = [item for item in results if item[1] == "confirmed"]
        rejected = [
            item
            for item in results
            if item[1] == IN_PERSON_GURO_ROOM_CAPACITY_FULL_MESSAGE
        ]
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(len(rejected), 1)
        self.assertEqual(
            Appointment.objects.filter(
                pk__in=[first.pk, second.pk],
                status=AppointmentStatus.CONFIRMED,
                in_person_campus=InPersonCampus.GURO,
            ).count(),
            1,
        )
        self.assertEqual(
            Appointment.objects.filter(
                pk__in=[first.pk, second.pk],
                status=AppointmentStatus.PENDING,
            ).count(),
            1,
        )
        pending = Appointment.objects.get(
            pk__in=[first.pk, second.pk],
            status=AppointmentStatus.PENDING,
        )
        self.assertEqual(pending.in_person_campus, InPersonCampus.GURO)
        self.assertIn(
            pending.scheduled_at,
            {first.scheduled_at, second.scheduled_at},
        )

    def test_two_counselors_cannot_confirm_the_same_guro_start(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL에서만 동시 확정을 검증한다.")
        when = timezone.now().replace(hour=16, minute=0, second=0, microsecond=0) + timedelta(days=12)
        results, appointments = self._confirm_together(
            [
                ("동시같은A", "동시같은내담A", "SAME-A", when, InPersonCampus.GURO),
                ("동시같은B", "동시같은내담B", "SAME-B", when, InPersonCampus.GURO),
            ]
        )
        self._assert_confirm_race(
            results,
            appointments,
            confirmed_limit=1,
            full_message=IN_PERSON_GURO_ROOM_CAPACITY_FULL_MESSAGE,
        )

    def test_jongno_confirms_only_two_of_three_overlapping_requests(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL에서만 동시 확정을 검증한다.")
        when = timezone.now().replace(hour=17, minute=0, second=0, microsecond=0) + timedelta(days=13)
        results, appointments = self._confirm_together(
            [
                ("종로동시A", "종로내담A", "JONG-A", when, InPersonCampus.JONGNO),
                ("종로동시B", "종로내담B", "JONG-B", when + timedelta(minutes=20), InPersonCampus.JONGNO),
                ("종로동시C", "종로내담C", "JONG-C", when + timedelta(minutes=40), InPersonCampus.JONGNO),
            ]
        )
        self._assert_confirm_race(
            results,
            appointments,
            confirmed_limit=2,
            full_message=IN_PERSON_ROOM_CAPACITY_FULL_MESSAGE,
        )

    def test_guro_lock_does_not_block_jongno_confirmation(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL에서만 캠퍼스 잠금 분리를 검증한다.")
        when = timezone.now().replace(hour=18, minute=0, second=0, microsecond=0) + timedelta(days=14)
        counselor = _create_counselor("잠금분리상담")
        case = _create_case(_create_client("잠금분리내담"), counselor, "SPLIT")
        jongno = _appointment(
            case,
            when,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.PENDING,
        )
        hold_ready = Event()
        release = Event()

        def hold_guro() -> None:
            close_old_connections()
            try:
                with transaction.atomic():
                    lock_in_person_campus_capacity(IN_PERSON_CAMPUS_GURO)
                    hold_ready.set()
                    release.wait(timeout=20)
            finally:
                close_old_connections()

        holder = Thread(target=hold_guro)
        holder.start()
        self.assertTrue(hold_ready.wait(timeout=10))
        confirm_appointment_with_zoom(jongno, notify=False)
        release.set()
        holder.join(timeout=10)

        self.assertFalse(holder.is_alive())
        jongno.refresh_from_db()
        self.assertEqual(jongno.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(jongno.in_person_campus, InPersonCampus.JONGNO)

    def test_confirm_holds_the_advisory_lock_until_the_status_is_saved(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL에서만 트랜잭션 잠금을 검증한다.")
        when = timezone.now().replace(hour=19, minute=0, second=0, microsecond=0) + timedelta(days=15)
        counselor = _create_counselor("잠금확인상담")
        case = _create_case(_create_client("잠금확인내담"), counselor, "LOCK")
        pending = _appointment(
            case,
            when,
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.PENDING,
        )
        observed = self._observe_confirmation_transaction(
            lambda: confirm_appointment_with_zoom(pending, notify=False)
        )
        self.assertEqual(observed["lock_xid"], observed["save_xid"])
        self.assertIn(
            (_IN_PERSON_CAPACITY_LOCK_NAMESPACE, 2),
            observed["locks_at_save"],
        )
        self.assertEqual(self._advisory_lock_count(), 0)
        pending.refresh_from_db()
        self.assertEqual(pending.status, AppointmentStatus.CONFIRMED)

    def test_restore_and_reschedule_and_admin_use_the_same_transaction_lock(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL에서만 트랜잭션 잠금을 검증한다.")
        when = timezone.now().replace(hour=11, minute=0, second=0, microsecond=0) + timedelta(days=16)
        counselor_a = _create_counselor("경로상담A")
        counselor_b = _create_counselor("경로상담B")
        case_a = _create_case(_create_client("경로내담A"), counselor_a, "PATH-A")
        case_b = _create_case(_create_client("경로내담B"), counselor_b, "PATH-B")
        cancel_pending = _appointment(
            case_a,
            when,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CANCEL_PENDING,
        )
        moving = _appointment(
            case_b,
            when + timedelta(hours=5),
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CONFIRMED,
        )

        withdraw_observed = self._observe_confirmation_transaction(
            lambda: withdraw_appointment_cancel_request(cancel_pending)
        )
        self.assertEqual(withdraw_observed["lock_xid"], withdraw_observed["save_xid"])
        self.assertIn(
            (_IN_PERSON_CAPACITY_LOCK_NAMESPACE, 1),
            withdraw_observed["locks_at_save"],
        )
        self.assertEqual(self._advisory_lock_count(), 0)

        reschedule_observed = self._observe_confirmation_transaction(
            lambda: reschedule_confirmed_appointment(
                moving,
                new_scheduled_at=when + timedelta(hours=6),
            )
        )
        self.assertEqual(reschedule_observed["lock_xid"], reschedule_observed["save_xid"])
        self.assertEqual(self._advisory_lock_count(), 0)
        moving.refresh_from_db()
        self.assertEqual(moving.scheduled_at, when + timedelta(hours=6))

        counselor_c = _create_counselor("경로상담C")
        case_c = _create_case(_create_client("경로내담C"), counselor_c, "PATH-C")
        reject_target = _appointment(
            case_c,
            when + timedelta(hours=7),
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.CANCEL_PENDING,
        )
        reject_observed = self._observe_confirmation_transaction(
            lambda: reject_appointment_cancel_request(reject_target, reason="자리 있음")
        )
        self.assertEqual(reject_observed["lock_xid"], reject_observed["save_xid"])
        self.assertIn(
            (_IN_PERSON_CAPACITY_LOCK_NAMESPACE, 2),
            reject_observed["locks_at_save"],
        )

        admin_target = _appointment(
            case_b,
            when + timedelta(days=1),
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.PENDING,
        )
        request = RequestFactory().post("/admin/scheduling/appointment/add/")
        setattr(request, "session", "session")
        setattr(request, "_messages", FallbackStorage(request))
        admin_target.status = AppointmentStatus.CONFIRMED
        admin_observed = self._observe_confirmation_transaction(
            lambda: AppointmentAdmin(Appointment, AdminSite()).save_model(
                request,
                admin_target,
                None,
                change=True,
            )
        )
        self.assertEqual(admin_observed["lock_xid"], admin_observed["save_xid"])
        self.assertEqual(admin_observed["lock_xid"], admin_observed["ensure_xid"])
        self.assertEqual(self._advisory_lock_count(), 0)
        admin_target.refresh_from_db()
        self.assertEqual(admin_target.status, AppointmentStatus.CONFIRMED)

    def test_new_counselor_booking_holds_the_lock_until_confirm(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL에서만 트랜잭션 잠금을 검증한다.")
        when = timezone.now().replace(hour=10, minute=0, second=0, microsecond=0) + timedelta(days=17)
        counselor = _create_counselor("신규확정상담")
        case = _create_case(_create_client("신규확정내담"), counselor, "NCF")
        case.default_in_person_campus = IN_PERSON_CAMPUS_GURO
        case.save(update_fields=["default_in_person_campus"])
        observed = self._observe_confirmation_transaction(
            lambda: create_and_confirm_appointment_by_counselor(
                case=case,
                session_number=1,
                scheduled_at=when,
                notify=False,
            )
        )
        self.assertEqual(observed["lock_xid"], observed["save_xid"])
        self.assertIn(
            (_IN_PERSON_CAPACITY_LOCK_NAMESPACE, 2),
            observed["locks_at_save"],
        )
        self.assertEqual(self._advisory_lock_count(), 0)
        saved = Appointment.objects.get(case=case, session_number=1)
        self.assertEqual(saved.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(saved.in_person_campus, InPersonCampus.GURO)

    def test_new_pending_request_locks_before_save(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL에서만 트랜잭션 잠금을 검증한다.")
        when = timezone.now().replace(hour=10, minute=30, second=0, microsecond=0) + timedelta(days=18)
        counselor = _create_counselor("신규대기상담")
        case = _create_case(_create_client("신규대기내담"), counselor, "NPD")
        case.default_in_person_campus = IN_PERSON_CAMPUS_GURO
        case.save(update_fields=["default_in_person_campus"])
        observed = {}
        original_lock = lock_in_person_campus_capacity
        original_save = Appointment.save

        def lock(campus):
            original_lock(campus)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_current_xact_id()::text")
                observed["lock_xid"] = cursor.fetchone()[0]

        def save(appointment, *args, **kwargs):
            if appointment.status == AppointmentStatus.PENDING:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_current_xact_id()::text")
                    observed["save_xid"] = cursor.fetchone()[0]
            return original_save(appointment, *args, **kwargs)

        with (
            patch(
                "apps.scheduling.in_person_room_capacity.lock_in_person_campus_capacity",
                side_effect=lock,
            ),
            patch.object(Appointment, "save", save),
        ):
            create_appointment_request(
                case=case,
                client=case.client,
                scheduled_at=when,
                session_number=1,
                notify=False,
            )
        self.assertEqual(observed["lock_xid"], observed["save_xid"])
        self.assertEqual(self._advisory_lock_count(), 0)

    def test_session_campus_change_holds_the_lock_until_save(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL에서만 트랜잭션 잠금을 검증한다.")
        when = timezone.now().replace(hour=11, minute=0, second=0, microsecond=0) + timedelta(days=19)
        counselor = _create_counselor("장소변경상담")
        case = _create_case(_create_client("장소변경내담"), counselor, "MOVE-LOCK")
        appointment = _appointment(
            case,
            when,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CONFIRMED,
            session_number=1,
        )
        observed = {}
        original_lock = lock_in_person_campus_capacity
        original_save = Appointment.save

        def lock(campus):
            original_lock(campus)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_current_xact_id()::text")
                observed["lock_xid"] = cursor.fetchone()[0]
                cursor.execute(
                    """
                    SELECT classid, objid
                    FROM pg_locks
                    WHERE locktype = 'advisory' AND granted AND pid = pg_backend_pid()
                    """
                )
                observed["locks"] = cursor.fetchall()

        def save(appointment, *args, **kwargs):
            update_fields = kwargs.get("update_fields") or []
            if "in_person_campus" in update_fields:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_current_xact_id()::text")
                    observed["save_xid"] = cursor.fetchone()[0]
            return original_save(appointment, *args, **kwargs)

        with (
            patch(
                "apps.scheduling.in_person_room_capacity.lock_in_person_campus_capacity",
                side_effect=lock,
            ),
            patch.object(Appointment, "save", save),
        ):
            set_session_in_person_campus(
                case,
                1,
                IN_PERSON_CAMPUS_GURO,
            )
        self.assertEqual(observed["lock_xid"], observed["save_xid"])
        self.assertIn((_IN_PERSON_CAPACITY_LOCK_NAMESPACE, 2), observed["locks"])
        self.assertEqual(self._advisory_lock_count(), 0)
        appointment.refresh_from_db()
        self.assertEqual(appointment.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(appointment.scheduled_at, when)

    def test_two_admins_cannot_move_two_appointments_onto_the_last_guro_seat(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL에서만 동시 장소 변경을 검증한다.")
        when = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0) + timedelta(days=20)
        counselor_a = _create_counselor("이동상담A")
        counselor_b = _create_counselor("이동상담B")
        case_a = _create_case(_create_client("이동내담A"), counselor_a, "MOVE-A")
        case_b = _create_case(_create_client("이동내담B"), counselor_b, "MOVE-B")
        first = _appointment(
            case_a,
            when,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CONFIRMED,
            session_number=1,
        )
        second = _appointment(
            case_b,
            when + timedelta(minutes=20),
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.CONFIRMED,
            session_number=1,
        )
        barrier = Barrier(2)
        results: list[tuple[str, str]] = []

        def move(case_id: str, appointment_id: str) -> None:
            close_old_connections()
            try:
                barrier.wait(timeout=15)
                case = Case.objects.get(pk=case_id)
                set_session_in_person_campus(case, 1, IN_PERSON_CAMPUS_GURO)
                results.append((appointment_id, "moved"))
            except AppointmentServiceError as exc:
                results.append((appointment_id, str(exc)))
            except Exception as exc:
                results.append((appointment_id, f"error:{exc}"))
            finally:
                close_old_connections()

        threads = [
            Thread(target=move, args=(str(case_a.pk), str(first.pk))),
            Thread(target=move, args=(str(case_b.pk), str(second.pk))),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(len(results), 2, results)
        self.assertFalse(any(item[1].startswith("error:") for item in results), results)
        self.assertEqual(len([item for item in results if item[1] == "moved"]), 1)
        self.assertEqual(
            len([item for item in results if item[1] == IN_PERSON_GURO_ROOM_CAPACITY_FULL_MESSAGE]),
            1,
        )
        self.assertEqual(
            Appointment.objects.filter(
                pk__in=[first.pk, second.pk],
                in_person_campus=InPersonCampus.GURO,
                status=AppointmentStatus.CONFIRMED,
            ).count(),
            1,
        )
        kept = Appointment.objects.get(
            pk__in=[first.pk, second.pk],
            in_person_campus=InPersonCampus.JONGNO,
        )
        self.assertEqual(kept.status, AppointmentStatus.CONFIRMED)
        self.assertIn(kept.scheduled_at, {first.scheduled_at, second.scheduled_at})
        from apps.counseling.models import SessionCampusException

        self.assertEqual(
            SessionCampusException.objects.filter(in_person_campus=InPersonCampus.GURO).count(),
            1,
        )
        self.assertFalse(
            SessionCampusException.objects.filter(case=kept.case, session_number=1).exists()
        )

    def test_two_counselors_cannot_book_the_last_guro_seat_together(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL에서만 동시 신규 예약을 검증한다.")
        when = timezone.now().replace(hour=13, minute=0, second=0, microsecond=0) + timedelta(days=21)
        specs = []
        for label in ("BOOK-A", "BOOK-B"):
            counselor = _create_counselor(f"직접{label}")
            case = _create_case(_create_client(f"직접내담{label}"), counselor, label)
            case.default_in_person_campus = IN_PERSON_CAMPUS_GURO
            case.save(update_fields=["default_in_person_campus"])
            specs.append(case)
        barrier = Barrier(2)
        results: list[tuple[str, str]] = []

        def book(case_id: str) -> None:
            close_old_connections()
            try:
                barrier.wait(timeout=15)
                case = Case.objects.get(pk=case_id)
                create_and_confirm_appointment_by_counselor(
                    case=case,
                    session_number=1,
                    scheduled_at=when + timedelta(minutes=15),
                    notify=False,
                    in_person_campus=IN_PERSON_CAMPUS_JONGNO,
                )
                results.append((case_id, "confirmed"))
            except AppointmentServiceError as exc:
                results.append((case_id, str(exc)))
            except Exception as exc:
                results.append((case_id, f"error:{exc}"))
            finally:
                close_old_connections()

        threads = [Thread(target=book, args=(str(case.pk),)) for case in specs]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(len(results), 2, results)
        self.assertFalse(any(item[1].startswith("error:") for item in results), results)
        self.assertEqual(len([item for item in results if item[1] == "confirmed"]), 1)
        self.assertEqual(
            len([item for item in results if item[1] == IN_PERSON_GURO_ROOM_CAPACITY_FULL_MESSAGE]),
            1,
        )
        saved = list(Appointment.objects.filter(case__in=specs))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].status, AppointmentStatus.CONFIRMED)
        self.assertEqual(saved[0].in_person_campus, InPersonCampus.GURO)
        self.assertNotEqual(saved[0].in_person_campus, InPersonCampus.JONGNO)

    def _confirm_together(self, specs):
        appointments = []
        for counselor_name, client_name, label, when, campus in specs:
            counselor = _create_counselor(counselor_name)
            case = _create_case(_create_client(client_name), counselor, label)
            appointments.append(
                _appointment(
                    case,
                    when,
                    campus=campus,
                    status=AppointmentStatus.PENDING,
                )
            )
        barrier = Barrier(len(appointments))
        results: list[tuple[str, str]] = []

        def confirm(appointment_id: str) -> None:
            close_old_connections()
            try:
                barrier.wait(timeout=15)
                appointment = Appointment.objects.get(pk=appointment_id)
                confirm_appointment_with_zoom(appointment, notify=False)
                results.append((str(appointment_id), "confirmed"))
            except AppointmentServiceError as exc:
                results.append((str(appointment_id), str(exc)))
            except Exception as exc:
                results.append((str(appointment_id), f"error:{exc}"))
            finally:
                close_old_connections()

        threads = [Thread(target=confirm, args=(str(item.pk),)) for item in appointments]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        return results, appointments

    def _assert_confirm_race(self, results, appointments, *, confirmed_limit, full_message):
        self.assertEqual(len(results), len(appointments))
        self.assertFalse(any(item[1].startswith("error:") for item in results), results)
        confirmed = [item for item in results if item[1] == "confirmed"]
        rejected = [item for item in results if item[1] == full_message]
        self.assertEqual(len(confirmed), confirmed_limit)
        self.assertEqual(len(rejected), len(appointments) - confirmed_limit)
        ids = [item.pk for item in appointments]
        self.assertEqual(
            Appointment.objects.filter(pk__in=ids, status=AppointmentStatus.CONFIRMED).count(),
            confirmed_limit,
        )
        self.assertEqual(
            Appointment.objects.filter(pk__in=ids, status=AppointmentStatus.PENDING).count(),
            len(appointments) - confirmed_limit,
        )

    def _advisory_lock_count(self) -> int:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM pg_locks
                WHERE locktype = 'advisory' AND granted AND pid = pg_backend_pid()
                """
            )
            return cursor.fetchone()[0]

    def _observe_confirmation_transaction(self, operation) -> dict:
        observed: dict = {}
        original_lock = lock_in_person_campus_capacity
        original_save = Appointment.save

        def lock(campus):
            original_lock(campus)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_current_xact_id()::text")
                observed["lock_xid"] = cursor.fetchone()[0]
                observed["ensure_xid"] = observed["lock_xid"]

        def save(appointment, *args, **kwargs):
            update_fields = kwargs.get("update_fields")
            writes_schedule = appointment.status == AppointmentStatus.CONFIRMED and (
                update_fields is None
                or "status" in update_fields
                or "scheduled_at" in update_fields
            )
            if writes_schedule:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_current_xact_id()::text")
                    observed["save_xid"] = cursor.fetchone()[0]
                    cursor.execute(
                        """
                        SELECT classid, objid
                        FROM pg_locks
                        WHERE locktype = 'advisory' AND granted AND pid = pg_backend_pid()
                        """
                    )
                    observed["locks_at_save"] = cursor.fetchall()
            return original_save(appointment, *args, **kwargs)

        with (
            patch(
                "apps.scheduling.in_person_room_capacity.lock_in_person_campus_capacity",
                side_effect=lock,
            ),
            patch.object(Appointment, "save", save),
        ):
            operation()
        self.assertIn("lock_xid", observed)
        self.assertIn("save_xid", observed)
        return observed
