"""2단계: 관리자 비대면 지정, 화면·일지·메일·통계가 회기 방식을 따른다."""

from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.test import Client as HttpClient, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CounselorProfile, User, UserRole, UserStatus
from apps.counseling.emailing import send_appointment_confirmation_notification
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CaseStatus,
    CounselingApplication,
    CounselingMethod,
    SessionCampusException,
)
from apps.counseling.services import (
    describe_session_campuses,
    set_session_remote_method_exception,
)
from apps.counseling.session_counseling_method import appointment_counseling_method
from apps.counseling.training_progress import get_counselor_training_progress
from apps.reports.appointment_calendar import build_calendar_events
from apps.reports.views import build_cohort_confirmed_method_stats
from apps.scheduling.constants import IN_PERSON_CAMPUS_GURO, IN_PERSON_CAMPUS_JONGNO
from apps.scheduling.models import Appointment, AppointmentStatus
from apps.scheduling.services import confirm_appointment_with_zoom, create_appointment_request
from apps.sessions_app.forms import CounselingJournalForm
from apps.sessions_app.models import CounselingJournal, ZoomMeeting


def _user(name, role):
    user = User.objects.create_user(
        email=f"{name}@session-remote-p2.example.com",
        password="pass12345",
        name=name,
        role=role,
        status=UserStatus.ACTIVE,
    )
    if role == UserRole.COUNSELOR:
        CounselorProfile.objects.get_or_create(
            user=user,
            defaults={"cohort": 1, "is_approved": True},
        )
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
        case_number=f"P2-{label}",
        status=CaseStatus.ACTIVE,
        counseling_method=method,
        total_sessions=4,
        default_in_person_campus="" if method == CounselingMethod.REMOTE else IN_PERSON_CAMPUS_JONGNO,
    )


def _future(days=12, hour=15):
    return timezone.localtime(timezone.now() + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_ASYNC=False,
    ZOOM_LICENSED_USERS="host1@example.com,host2@example.com",
)
class SessionRemoteMethodPhase2Tests(TestCase):
    def setUp(self):
        self.admin = _user("단계관리자", UserRole.ADMIN)
        self.client_user = _user("단계내담", UserRole.CLIENT)
        self.counselor = _user("단계상담", UserRole.COUNSELOR)
        self.case = _case(self.client_user, self.counselor, "MAIN")
        self.admin_http = HttpClient()
        self.admin_http.force_login(self.admin)
        self.counselor_http = HttpClient()
        self.counselor_http.force_login(self.counselor)
        self.client_http = HttpClient()
        self.client_http.force_login(self.client_user)
        self.url = reverse("counseling:application_detail", args=[self.case.application_id])
        self.when = _future()

    def _post_session(self, session_number, value, http=None):
        client = http or self.admin_http
        return client.post(
            self.url,
            {
                "action": "update_session_campus",
                "session_number": str(session_number),
                "in_person_campus": value,
            },
        )

    def test_admin_page_offers_remote_beside_campuses(self):
        page = self.admin_http.get(self.url)
        self.assertContains(page, "회기별 상담 장소")
        self.assertContains(page, "종로캠퍼스")
        self.assertContains(page, "구로캠퍼스")
        self.assertContains(page, "비대면")
        self.assertContains(page, "이 회기만 저장")

    def test_non_admin_cannot_change_session_method(self):
        for http in (self.counselor_http, self.client_http):
            response = self._post_session(2, CounselingMethod.REMOTE, http=http)
            self.assertIn(response.status_code, (302, 403))
        self.assertFalse(
            SessionCampusException.objects.filter(case=self.case, session_number=2).exists()
        )

    def test_admin_can_mark_one_unbooked_session_remote(self):
        response = self._post_session(2, CounselingMethod.REMOTE)
        self.assertEqual(response.status_code, 302)
        row = SessionCampusException.objects.get(case=self.case, session_number=2)
        self.assertEqual(row.counseling_method, CounselingMethod.REMOTE)
        self.assertEqual(row.in_person_campus, "")
        self.case.refresh_from_db()
        self.assertEqual(self.case.counseling_method, CounselingMethod.IN_PERSON)
        self.assertEqual(self.case.default_in_person_campus, IN_PERSON_CAMPUS_JONGNO)
        self.assertFalse(
            SessionCampusException.objects.filter(case=self.case, session_number=1).exists()
        )
        page = self.admin_http.get(self.url)
        self.assertContains(page, "예정 비대면")

    def test_booked_session_cannot_switch_to_remote(self):
        create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=1,
            notify=False,
        )
        self._post_session(1, CounselingMethod.REMOTE)
        self.assertFalse(
            SessionCampusException.objects.filter(
                case=self.case,
                session_number=1,
                counseling_method=CounselingMethod.REMOTE,
            ).exists()
        )
        rows = {row["session_number"]: row for row in describe_session_campuses(self.case)}
        self.assertFalse(rows[1]["method_editable"])
        self.assertTrue(rows[1]["editable"])
        self.assertNotIn(CounselingMethod.REMOTE, [value for value, _label in rows[1]["options"]])

    def test_remote_session_books_and_confirm_creates_own_zoom(self):
        self._post_session(2, CounselingMethod.REMOTE)
        pending = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=2,
            notify=False,
        )
        self.assertEqual(pending.counseling_method, CounselingMethod.REMOTE)
        other = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=_future(days=13, hour=11),
            session_number=1,
            notify=False,
        )
        self.assertEqual(other.counseling_method, "")
        self.assertEqual(appointment_counseling_method(other), CounselingMethod.IN_PERSON)

        client_page = self.client_http.get(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": self.case.pk, "session_number": 2},
            )
        )
        self.assertContains(client_page, "비대면")
        counselor_page = self.counselor_http.get(
            reverse("counselor:appointment_manage", args=[pending.pk])
        )
        self.assertContains(counselor_page, "비대면")

        def _fake_create(appointment, host_user_email=""):
            zoom = ZoomMeeting.objects.create(
                appointment=appointment,
                zoom_meeting_id="555",
                join_url="https://zoom.us/j/55555555555",
                zoom_host_email=host_user_email or "host1@example.com",
            )
            return zoom, zoom.join_url

        with patch(
            "apps.scheduling.services._create_zoom_meeting_for_appointment",
            side_effect=_fake_create,
        ):
            confirmed, meeting = confirm_appointment_with_zoom(pending, notify=True)
        confirmed.refresh_from_db()
        self.case.refresh_from_db()
        self.assertEqual(confirmed.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(confirmed.counseling_method, CounselingMethod.REMOTE)
        self.assertEqual(meeting.join_url, "https://zoom.us/j/55555555555")
        self.assertEqual(self.case.zoom_meeting_url, "")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("상담 방식: 비대면", mail.outbox[0].body)
        self.assertIn("https://zoom.us/j/55555555555", mail.outbox[0].body)

        events = build_calendar_events(
            start=self.when - timedelta(hours=1),
            end=self.when + timedelta(hours=2),
        )
        mixed = next(item for item in events if item["id"] == str(confirmed.pk))
        self.assertEqual(mixed["extendedProps"]["counseling_method"], CounselingMethod.REMOTE)
        self.assertEqual(mixed["extendedProps"]["counseling_method_label"], "비대면")
        self.assertEqual(mixed["extendedProps"]["zoom_url"], "https://zoom.us/j/55555555555")

        rows, totals = build_cohort_confirmed_method_stats()
        self.assertEqual(totals["remote_count"], 1)
        self.assertEqual(totals["in_person_count"], 0)

        form = CounselingJournalForm(case=self.case, initial={"session_number": 2})
        self.assertEqual(form.fields["counseling_method"].initial, CounselingMethod.REMOTE)
        other_form = CounselingJournalForm(case=self.case, initial={"session_number": 1})
        self.assertEqual(
            other_form.fields["counseling_method"].initial,
            CounselingMethod.IN_PERSON,
        )

    def test_cancel_then_return_to_in_person_and_rebook(self):
        self._post_session(2, CounselingMethod.REMOTE)
        pending = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=2,
            notify=False,
        )
        pending.status = AppointmentStatus.CANCELLED
        pending.cancelled_at = timezone.now()
        pending.save(update_fields=["status", "cancelled_at", "updated_at"])
        self.assertEqual(pending.counseling_method, CounselingMethod.REMOTE)

        self._post_session(2, IN_PERSON_CAMPUS_GURO)
        row = SessionCampusException.objects.get(case=self.case, session_number=2)
        self.assertEqual(row.counseling_method, "")
        self.assertEqual(row.in_person_campus, IN_PERSON_CAMPUS_GURO)
        pending.refresh_from_db()
        self.assertEqual(pending.counseling_method, CounselingMethod.REMOTE)

        rebooked = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=_future(days=14, hour=16),
            session_number=2,
            notify=False,
        )
        self.assertEqual(rebooked.counseling_method, "")
        self.assertEqual(appointment_counseling_method(rebooked), CounselingMethod.IN_PERSON)
        self.assertEqual(rebooked.in_person_campus, IN_PERSON_CAMPUS_GURO)
        self.case.refresh_from_db()
        self.assertEqual(self.case.counseling_method, CounselingMethod.IN_PERSON)

    def test_existing_journal_is_not_rewritten_and_training_prefers_journal_method(self):
        journal = CounselingJournal.objects.create(
            case=self.case,
            counselor=self.counselor,
            session_number=1,
            counseling_method=CounselingMethod.IN_PERSON,
        )
        self._post_session(1, CounselingMethod.REMOTE)
        journal.refresh_from_db()
        self.assertEqual(journal.counseling_method, CounselingMethod.IN_PERSON)
        self.assertFalse(
            SessionCampusException.objects.filter(case=self.case, session_number=1).exists()
        )

        CounselingJournal.objects.create(
            case=self.case,
            counselor=self.counselor,
            session_number=2,
            counseling_method=CounselingMethod.REMOTE,
            is_draft=False,
        )
        progress = get_counselor_training_progress(self.counselor)
        self.assertGreaterEqual(progress["counseling_remote_minutes"], 50)

    def test_ordinary_remote_case_booking_page_stays_remote(self):
        remote = _case(
            _user("일반비대면내담", UserRole.CLIENT),
            self.counselor,
            "PLAIN",
            CounselingMethod.REMOTE,
        )
        http = HttpClient()
        http.force_login(remote.client)
        page = http.get(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": remote.pk, "session_number": 1},
            )
        )
        self.assertContains(page, "비대면")
        appointment = create_appointment_request(
            case=remote,
            client=remote.client,
            scheduled_at=self.when,
            session_number=1,
            notify=False,
        )
        self.assertEqual(appointment.counseling_method, "")
        send_appointment_confirmation_notification(appointment)
        self.assertIn("상담 방식: 비대면", mail.outbox[-1].body)
