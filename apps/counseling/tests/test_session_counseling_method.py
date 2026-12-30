"""회기별 비대면 예외는 해당 예약에만 상담방식을 저장한다."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import CounselorProfile, User, UserRole, UserStatus
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CaseStatus,
    CounselingApplication,
    CounselingMethod,
    SessionCampusException,
)
from apps.counseling.services import (
    set_session_in_person_campus,
    set_session_remote_method_exception,
    sync_case_counseling_method_from_application,
)
from apps.counseling.session_counseling_method import (
    appointment_counseling_method,
    session_counseling_method_for_booking,
)
from apps.scheduling.constants import IN_PERSON_CAMPUS_GURO, IN_PERSON_CAMPUS_JONGNO
from apps.scheduling.models import Appointment, AppointmentStatus
from apps.scheduling.services import create_appointment_request
from apps.sessions_app.models import CounselingJournal


def _user(name, role):
    user = User.objects.create_user(
        email=f"{name}@session-method.example.com",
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
        case_number=f"SM-{label}",
        status=CaseStatus.ACTIVE,
        counseling_method=method,
        total_sessions=4,
        default_in_person_campus="" if method == CounselingMethod.REMOTE else IN_PERSON_CAMPUS_JONGNO,
    )


def _future(days=12, hour=15):
    return timezone.localtime(timezone.now() + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


class SessionCounselingMethodStorageTests(TestCase):
    def setUp(self):
        self.client_user = _user("방식내담", UserRole.CLIENT)
        self.counselor = _user("방식상담", UserRole.COUNSELOR)
        self.case = _case(self.client_user, self.counselor, "MAIN")
        self.when = _future()

    def test_ordinary_and_campus_exception_bookings_leave_method_empty(self):
        ordinary = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=1,
            notify=False,
        )
        self.assertEqual(ordinary.counseling_method, "")
        self.assertEqual(appointment_counseling_method(ordinary), CounselingMethod.IN_PERSON)

        set_session_in_person_campus(self.case, 2, IN_PERSON_CAMPUS_GURO)
        campus_booking = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when + timedelta(hours=2),
            session_number=2,
            notify=False,
        )
        self.assertEqual(campus_booking.counseling_method, "")
        self.assertEqual(campus_booking.in_person_campus, IN_PERSON_CAMPUS_GURO)
        self.assertEqual(
            appointment_counseling_method(campus_booking),
            CounselingMethod.IN_PERSON,
        )

    def test_remote_exception_booking_stores_remote_only_for_that_session(self):
        set_session_remote_method_exception(self.case, 3)
        remote = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=3,
            notify=False,
        )
        other = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when + timedelta(hours=2),
            session_number=1,
            notify=False,
        )
        self.assertEqual(remote.counseling_method, CounselingMethod.REMOTE)
        self.assertEqual(other.counseling_method, "")
        self.assertEqual(
            session_counseling_method_for_booking(self.case, 3),
            CounselingMethod.REMOTE,
        )

    def test_ordinary_remote_case_booking_does_not_store_method(self):
        remote_case = _case(
            _user("비대면내담", UserRole.CLIENT),
            _user("비대면상담", UserRole.COUNSELOR),
            "REMOTE",
            CounselingMethod.REMOTE,
        )
        created = create_appointment_request(
            case=remote_case,
            client=remote_case.client,
            scheduled_at=self.when,
            session_number=1,
            notify=False,
        )
        self.assertEqual(created.counseling_method, "")
        self.assertEqual(appointment_counseling_method(created), CounselingMethod.REMOTE)

    def test_case_method_change_keeps_stored_exception_and_updates_empty_rows(self):
        set_session_remote_method_exception(self.case, 3)
        ordinary = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=1,
            notify=False,
        )
        remote = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when + timedelta(hours=2),
            session_number=3,
            notify=False,
        )
        self.case.counseling_method = CounselingMethod.REMOTE
        self.case.save(update_fields=["counseling_method"])
        ordinary.refresh_from_db()
        remote.refresh_from_db()
        self.assertEqual(ordinary.counseling_method, "")
        self.assertEqual(appointment_counseling_method(ordinary), CounselingMethod.REMOTE)
        self.assertEqual(remote.counseling_method, CounselingMethod.REMOTE)
        self.assertEqual(appointment_counseling_method(remote), CounselingMethod.REMOTE)

    def test_application_sync_still_changes_the_case_default(self):
        ordinary = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=1,
            notify=False,
        )
        application = self.case.application
        application.counseling_method = CounselingMethod.REMOTE
        application.save(update_fields=["counseling_method"])
        sync_case_counseling_method_from_application(application)
        self.case.refresh_from_db()
        ordinary.refresh_from_db()
        self.assertEqual(self.case.counseling_method, CounselingMethod.REMOTE)
        self.assertEqual(ordinary.counseling_method, "")
        self.assertEqual(appointment_counseling_method(ordinary), CounselingMethod.REMOTE)

    def test_cancelled_exception_keeps_stored_method_after_exception_changes(self):
        set_session_remote_method_exception(self.case, 3)
        remote = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=3,
            notify=False,
        )
        remote.status = AppointmentStatus.CANCELLED
        remote.cancelled_at = timezone.now()
        remote.save(update_fields=["status", "cancelled_at", "updated_at"])
        SessionCampusException.objects.filter(case=self.case, session_number=3).delete()
        remote.refresh_from_db()
        self.assertEqual(remote.counseling_method, CounselingMethod.REMOTE)
        self.assertEqual(appointment_counseling_method(remote), CounselingMethod.REMOTE)
        self.assertEqual(
            session_counseling_method_for_booking(self.case, 3),
            CounselingMethod.IN_PERSON,
        )

    def test_cancelled_empty_method_follows_case_not_later_exception(self):
        ordinary = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=2,
            notify=False,
        )
        ordinary.status = AppointmentStatus.CANCELLED
        ordinary.cancelled_at = timezone.now()
        ordinary.save(update_fields=["status", "cancelled_at", "updated_at"])
        set_session_remote_method_exception(self.case, 2)
        ordinary.refresh_from_db()
        self.assertEqual(ordinary.counseling_method, "")
        self.assertEqual(appointment_counseling_method(ordinary), CounselingMethod.IN_PERSON)

    def test_remote_exception_requires_an_unbooked_session_without_journal(self):
        pending = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=1,
            notify=False,
        )
        with self.assertRaises(ValueError):
            set_session_remote_method_exception(self.case, 1)
        pending.status = AppointmentStatus.CANCELLED
        pending.cancelled_at = timezone.now()
        pending.save(update_fields=["status", "cancelled_at", "updated_at"])
        CounselingJournal.objects.create(
            case=self.case,
            counselor=self.counselor,
            session_number=2,
        )
        with self.assertRaises(ValueError):
            set_session_remote_method_exception(self.case, 2)
        set_session_remote_method_exception(self.case, 1)
        self.assertTrue(
            SessionCampusException.objects.filter(
                case=self.case,
                session_number=1,
                counseling_method=CounselingMethod.REMOTE,
            ).exists()
        )

    def test_unbooked_remote_exception_can_return_to_campus(self):
        set_session_remote_method_exception(self.case, 4)
        set_session_in_person_campus(self.case, 4, IN_PERSON_CAMPUS_GURO)
        row = SessionCampusException.objects.get(case=self.case, session_number=4)
        self.assertEqual(row.counseling_method, "")
        self.assertEqual(row.in_person_campus, IN_PERSON_CAMPUS_GURO)

    def test_booked_remote_session_campus_save_is_rejected(self):
        set_session_remote_method_exception(self.case, 3)
        create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=3,
            notify=False,
        )
        with self.assertRaises(ValueError):
            set_session_in_person_campus(self.case, 3, IN_PERSON_CAMPUS_GURO)
        row = SessionCampusException.objects.get(case=self.case, session_number=3)
        self.assertEqual(row.counseling_method, CounselingMethod.REMOTE)
