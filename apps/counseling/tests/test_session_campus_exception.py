"""관리자는 특정 회기만 기본 장소와 다르게 지정할 수 있다."""

from datetime import timedelta

from django.core import mail
from django.template.loader import render_to_string
from django.test import Client as HttpClient, RequestFactory, TestCase, override_settings
from django.urls import reverse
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
    build_case_session_cards,
    update_case_default_in_person_campus,
)
from apps.reports.appointment_calendar import _serialize_event_row
from apps.scheduling.constants import IN_PERSON_CAMPUS_GURO, IN_PERSON_CAMPUS_JONGNO
from apps.scheduling.models import Appointment, AppointmentStatus, InPersonCampus
from apps.sessions_app.models import CounselingJournal, ZoomMeeting


def _user(name, role):
    user = User.objects.create_user(
        email=f"{name}@session-campus.example.com",
        password="pass12345",
        name=name,
        role=role,
        status=UserStatus.ACTIVE,
    )
    if role == UserRole.COUNSELOR:
        CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
    return user


def _case(client, counselor, label, campus=IN_PERSON_CAMPUS_JONGNO, method=CounselingMethod.IN_PERSON):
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
        case_number=f"EX-{label}",
        status=CaseStatus.ACTIVE,
        counseling_method=method,
        total_sessions=4,
        default_in_person_campus="" if method == CounselingMethod.REMOTE else campus,
    )


def _appointment(case, when, *, campus, status=AppointmentStatus.CONFIRMED, session_number=1):
    return Appointment.objects.create(
        case=case,
        counselor=case.counselor,
        client=case.client,
        scheduled_at=when,
        duration_minutes=50,
        status=status,
        confirmed_at=timezone.now() if status == AppointmentStatus.CONFIRMED else None,
        session_number=session_number,
        in_person_campus=campus,
    )


def _future(days=12, hour=15):
    return timezone.localtime(timezone.now() + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


class SessionCampusExceptionTests(TestCase):
    def setUp(self):
        self.admin = _user("회기관리자", UserRole.ADMIN)
        self.client_user = _user("회기내담", UserRole.CLIENT)
        self.counselor = _user("회기상담", UserRole.COUNSELOR)
        self.case = _case(self.client_user, self.counselor, "MAIN")
        self.http = HttpClient()
        self.http.force_login(self.admin)
        self.url = reverse("counseling:application_detail", args=[self.case.application_id])
        self.when = _future()

    def _post(self, session_number, campus, clear=False):
        payload = {
            "action": "update_session_campus",
            "session_number": str(session_number),
            "in_person_campus": campus,
        }
        if clear:
            payload["clear"] = "1"
        return self.http.post(self.url, payload)

    def test_admin_page_shows_default_and_per_session_places(self):
        self._post(2, IN_PERSON_CAMPUS_GURO)
        page = self.http.get(self.url)
        self.assertContains(page, "회기별 상담 장소")
        self.assertContains(page, "기본 장소는")
        self.assertContains(page, "종로캠퍼스")
        self.assertContains(page, "예정 구로캠퍼스")
        self.assertContains(page, "예외")
        self.assertEqual(
            SessionCampusException.objects.filter(case=self.case).count(),
            1,
        )

    def test_one_session_exception_does_not_change_the_others_or_the_default(self):
        self._post(2, IN_PERSON_CAMPUS_GURO)
        self.case.refresh_from_db()
        self.assertEqual(self.case.default_in_person_campus, IN_PERSON_CAMPUS_JONGNO)
        self.assertFalse(
            SessionCampusException.objects.filter(case=self.case, session_number=1).exists()
        )
        self.assertFalse(
            SessionCampusException.objects.filter(case=self.case, session_number=3).exists()
        )
        self._post(2, IN_PERSON_CAMPUS_GURO)
        self.assertEqual(
            SessionCampusException.objects.filter(case=self.case, session_number=2).count(),
            1,
        )

    def test_guro_default_can_mark_one_session_as_jongno(self):
        guro_case = _case(
            _user("구로기본내담", UserRole.CLIENT),
            _user("구로기본상담", UserRole.COUNSELOR),
            "GUROBASE",
            campus=IN_PERSON_CAMPUS_GURO,
        )
        self.http.post(
            reverse("counseling:application_detail", args=[guro_case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "3",
                "in_person_campus": IN_PERSON_CAMPUS_JONGNO,
            },
        )
        row = SessionCampusException.objects.get(case=guro_case)
        self.assertEqual(row.session_number, 3)
        self.assertEqual(row.in_person_campus, InPersonCampus.JONGNO)
        guro_case.refresh_from_db()
        self.assertEqual(guro_case.default_in_person_campus, IN_PERSON_CAMPUS_GURO)

    def test_out_of_range_session_is_rejected(self):
        self._post(9, IN_PERSON_CAMPUS_GURO)
        self.assertFalse(SessionCampusException.objects.filter(case=self.case).exists())

    def test_clearing_an_unbooked_exception_returns_to_the_default(self):
        self._post(2, IN_PERSON_CAMPUS_GURO)
        self._post(2, IN_PERSON_CAMPUS_JONGNO, clear=True)
        self.assertFalse(SessionCampusException.objects.filter(case=self.case).exists())


@override_settings(EMAIL_ASYNC=False)
class SessionCampusBookingTests(TestCase):
    def setUp(self):
        self.admin = _user("예약관리자", UserRole.ADMIN)
        self.client_user = _user("예약내담", UserRole.CLIENT)
        self.counselor = _user("예약상담", UserRole.COUNSELOR)
        self.case = _case(self.client_user, self.counselor, "BOOK")
        self.when = _future()
        self.when_text = self.when.strftime("%Y-%m-%d %H:%M")
        self.admin_http = HttpClient()
        self.admin_http.force_login(self.admin)
        self.admin_http.post(
            reverse("counseling:application_detail", args=[self.case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "2",
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )

    def test_new_client_and_counselor_bookings_use_the_session_exception(self):
        client_http = HttpClient()
        client_http.force_login(self.client_user)
        client_http.post(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": self.case.pk, "session_number": 2},
            ),
            {"preferred_datetime": self.when_text, "in_person_campus": "JONGNO"},
        )
        session_two = Appointment.objects.get(case=self.case, session_number=2)
        self.assertEqual(session_two.in_person_campus, InPersonCampus.GURO)

        client_http.post(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": self.case.pk, "session_number": 1},
            ),
            {"preferred_datetime": _future(days=13, hour=16).strftime("%Y-%m-%d %H:%M"), "in_person_campus": "GURO"},
        )
        session_one = Appointment.objects.get(case=self.case, session_number=1)
        self.assertEqual(session_one.in_person_campus, InPersonCampus.JONGNO)

        guro_case = _case(
            _user("구로예약내담", UserRole.CLIENT),
            self.counselor,
            "GUROBOOK",
            campus=IN_PERSON_CAMPUS_GURO,
        )
        SessionCampusException.objects.create(
            case=guro_case,
            session_number=3,
            in_person_campus=InPersonCampus.JONGNO,
        )
        counselor_http = HttpClient()
        counselor_http.force_login(self.counselor)
        counselor_http.post(
            reverse(
                "counselor:session_appointment_book",
                kwargs={"case_pk": guro_case.pk, "session_number": 3},
            ),
            {
                "scheduled_at": _future(days=14, hour=11).strftime("%Y-%m-%d %H:%M"),
                "duration_minutes": "50",
                "in_person_campus": "GURO",
            },
        )
        booked = Appointment.objects.get(case=guro_case, session_number=3)
        self.assertEqual(booked.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(booked.in_person_campus, InPersonCampus.JONGNO)
        page = client_http.get(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": self.case.pk, "session_number": 4},
            )
        )
        self.assertRegex(page.content.decode(), r'value="JONGNO"\s+checked\s+disabled')

    def test_clearing_before_booking_uses_the_case_default_again(self):
        self.admin_http.post(
            reverse("counseling:application_detail", args=[self.case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "2",
                "in_person_campus": IN_PERSON_CAMPUS_JONGNO,
                "clear": "1",
            },
        )
        from apps.scheduling.services import create_appointment_request

        created = create_appointment_request(
            case=self.case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=2,
            notify=False,
            in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        self.assertEqual(created.in_person_campus, InPersonCampus.JONGNO)

    def test_confirmed_campus_change_keeps_time_and_rejects_a_full_room(self):
        original = _appointment(
            self.case,
            self.when,
            campus=InPersonCampus.JONGNO,
            session_number=1,
        )
        original_time = original.scheduled_at
        self.admin_http.post(
            reverse("counseling:application_detail", args=[self.case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "1",
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        original.refresh_from_db()
        self.assertEqual(original.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(original.scheduled_at, original_time)
        self.assertEqual(original.counselor_id, self.counselor.pk)
        self.assertEqual(original.client_id, self.client_user.pk)
        self.assertEqual(original.status, AppointmentStatus.CONFIRMED)
        self.case.refresh_from_db()
        self.assertEqual(self.case.default_in_person_campus, IN_PERSON_CAMPUS_JONGNO)
        session_two = SessionCampusException.objects.get(case=self.case, session_number=2)
        self.assertEqual(session_two.in_person_campus, InPersonCampus.GURO)

        blocker = _appointment(
            _case(_user("만석내담", UserRole.CLIENT), _user("만석상담", UserRole.COUNSELOR), "FULL"),
            original.scheduled_at,
            campus=InPersonCampus.JONGNO,
        )
        other = _appointment(
            _case(_user("만석내담2", UserRole.CLIENT), _user("만석상담2", UserRole.COUNSELOR), "FULL2"),
            original.scheduled_at,
            campus=InPersonCampus.JONGNO,
        )
        self.assertNotEqual(blocker.pk, other.pk)
        response = self.admin_http.post(
            reverse("counseling:application_detail", args=[self.case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "1",
                "in_person_campus": IN_PERSON_CAMPUS_JONGNO,
                "clear": "1",
            },
        )
        self.assertEqual(response.status_code, 302)
        original.refresh_from_db()
        self.assertEqual(original.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(original.scheduled_at, original_time)
        self.assertTrue(
            SessionCampusException.objects.filter(
                case=self.case, session_number=1, in_person_campus=InPersonCampus.GURO
            ).exists()
        )

    def test_failed_first_change_does_not_create_an_exception(self):
        original = _appointment(self.case, self.when, campus=InPersonCampus.JONGNO, session_number=3)
        _appointment(
            _case(_user("구로만석내담", UserRole.CLIENT), _user("구로만석상담", UserRole.COUNSELOR), "GRFULL"),
            original.scheduled_at,
            campus=InPersonCampus.GURO,
        )
        self.admin_http.post(
            reverse("counseling:application_detail", args=[self.case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "3",
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        original.refresh_from_db()
        self.assertEqual(original.in_person_campus, InPersonCampus.JONGNO)
        self.assertFalse(
            SessionCampusException.objects.filter(case=self.case, session_number=3).exists()
        )
        self.assertTrue(
            SessionCampusException.objects.filter(case=self.case, session_number=2).exists()
        )

    def test_pending_campus_can_change_without_status_or_email(self):
        pending = _appointment(
            self.case,
            self.when,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.PENDING,
            session_number=4,
        )
        self.admin_http.post(
            reverse("counseling:application_detail", args=[self.case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "4",
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, AppointmentStatus.PENDING)
        self.assertEqual(pending.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(len(mail.outbox), 0)

    def test_completed_and_cancel_pending_rows_stay_unchanged(self):
        completed = _appointment(
            self.case,
            self.when,
            campus=InPersonCampus.JONGNO,
            status=AppointmentStatus.COMPLETED,
            session_number=3,
        )
        waiting = _appointment(
            self.case,
            _future(days=18, hour=10),
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.CANCEL_PENDING,
            session_number=4,
        )
        self.admin_http.post(
            reverse("counseling:application_detail", args=[self.case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "3",
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        self.admin_http.post(
            reverse("counseling:application_detail", args=[self.case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "4",
                "in_person_campus": IN_PERSON_CAMPUS_JONGNO,
            },
        )
        completed.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(completed.in_person_campus, InPersonCampus.JONGNO)
        self.assertEqual(completed.status, AppointmentStatus.COMPLETED)
        self.assertEqual(waiting.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(waiting.status, AppointmentStatus.CANCEL_PENDING)
        self.assertFalse(
            SessionCampusException.objects.filter(case=self.case, session_number__in=[3, 4]).exists()
        )

    def test_existing_booking_and_reschedule_keep_the_stored_campus(self):
        stored = _appointment(self.case, self.when, campus=InPersonCampus.GURO, session_number=1)
        update_case_default_in_person_campus(self.case, IN_PERSON_CAMPUS_JONGNO)
        stored.refresh_from_db()
        self.assertEqual(stored.in_person_campus, InPersonCampus.GURO)
        counselor_http = HttpClient()
        counselor_http.force_login(self.counselor)
        later = _future(days=20, hour=17)
        counselor_http.post(
            reverse(
                "counselor:session_appointment_reschedule",
                kwargs={"case_pk": self.case.pk, "session_number": 1},
            ),
            {
                "scheduled_at": later.strftime("%Y-%m-%d %H:%M"),
                "duration_minutes": "50",
                "in_person_campus": "JONGNO",
            },
        )
        stored.refresh_from_db()
        self.assertEqual(stored.scheduled_at, later)
        self.assertEqual(stored.in_person_campus, InPersonCampus.GURO)

    def test_cards_and_calendar_show_the_changed_campus(self):
        appointment = _appointment(self.case, self.when, campus=InPersonCampus.JONGNO, session_number=1)
        self.admin_http.post(
            reverse("counseling:application_detail", args=[self.case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "1",
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        appointment.refresh_from_db()
        card = build_case_session_cards(self.case)[0]
        self.assertEqual(card.in_person_location_label, "구로캠퍼스")
        request = RequestFactory().get("/")
        client_html = render_to_string(
            "client/partials/session_card.html",
            {"session": card, "case": self.case, "request": request},
        )
        counselor_html = render_to_string(
            "counselor/partials/session_card.html",
            {"session": card, "case": self.case, "request": request},
        )
        self.assertIn("구로캠퍼스", client_html)
        self.assertIn("구로캠퍼스", counselor_html)
        event = _serialize_event_row(
            {
                "id": str(appointment.pk),
                "title": "내담자 (1회차)",
                "start": appointment.scheduled_at.isoformat(),
                "end": (appointment.scheduled_at + timedelta(minutes=50)).isoformat(),
                "counseling_method": CounselingMethod.IN_PERSON,
                "in_person_campus": appointment.in_person_campus,
                "status": AppointmentStatus.CONFIRMED,
            }
        )
        self.assertEqual(event["extendedProps"]["location_label"], "구로캠퍼스")

    def test_confirmed_change_sends_one_notice_and_not_again(self):
        appointment = _appointment(self.case, self.when, campus=InPersonCampus.JONGNO, session_number=1)
        self.admin_http.post(
            reverse("counseling:application_detail", args=[self.case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "1",
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        self.assertEqual(len(mail.outbox), 1)
        notice = mail.outbox[0]
        self.assertEqual(set(notice.to), {self.client_user.email, self.counselor.email})
        self.assertIn("구로캠퍼스", notice.body)
        self.assertIn(
            f"{timezone.localtime(appointment.scheduled_at):%Y-%m-%d %H:%M}",
            notice.body,
        )
        self.admin_http.post(
            reverse("counseling:application_detail", args=[self.case.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "1",
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        self.assertEqual(len(mail.outbox), 1)

    def test_slot_bookability_follows_the_session_exception_only(self):
        _appointment(
            _case(_user("종로채움1", UserRole.CLIENT), _user("종로상담1", UserRole.COUNSELOR), "JN1"),
            self.when,
            campus=InPersonCampus.JONGNO,
        )
        _appointment(
            _case(_user("종로채움2", UserRole.CLIENT), _user("종로상담2", UserRole.COUNSELOR), "JN2"),
            self.when,
            campus=InPersonCampus.JONGNO,
        )
        client_http = HttpClient()
        client_http.force_login(self.client_user)
        url = reverse("scheduling:booking_slots")
        guro_session = client_http.get(
            url,
            {
                "case_id": str(self.case.pk),
                "date": self.when.date().isoformat(),
                "session_number": "2",
                "campus": "JONGNO",
            },
        ).json()
        slot = next(item for item in guro_session["slots"] if "T15:00" in item["start"])
        self.assertEqual(guro_session["campus"], "GURO")
        self.assertEqual(slot["state"], "available")
        self.assertEqual(slot["room_remainings"]["JONGNO"], 0)
        self.assertEqual(slot["room_remainings"]["GURO"], 1)

        default_session = client_http.get(
            url,
            {
                "case_id": str(self.case.pk),
                "date": self.when.date().isoformat(),
                "session_number": "1",
                "campus": "GURO",
            },
        ).json()
        full_slot = next(item for item in default_session["slots"] if "T15:00" in item["start"])
        self.assertEqual(default_session["campus"], "JONGNO")
        self.assertEqual(full_slot["state"], "room_full")

    def test_remote_case_is_unchanged_and_records_are_not_rewritten(self):
        remote = _case(
            _user("원격내담자", UserRole.CLIENT),
            self.counselor,
            "REMOTE",
            method=CounselingMethod.REMOTE,
        )
        response = self.admin_http.post(
            reverse("counseling:application_detail", args=[remote.application_id]),
            {
                "action": "update_session_campus",
                "session_number": "1",
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(SessionCampusException.objects.filter(case=remote).exists())
        self.assertEqual(CounselingJournal.objects.count(), 0)
        self.assertEqual(ZoomMeeting.objects.count(), 0)
        remote.refresh_from_db()
        self.assertEqual(remote.counseling_method, CounselingMethod.REMOTE)
