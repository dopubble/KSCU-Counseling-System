"""1~4단계 대면 장소 흐름을 매칭부터 예약·예외·알림까지 이어서 확인한다."""

from datetime import timedelta

from django.core import mail
from django.test import Client as HttpClient, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CounselorProfile, User, UserRole, UserStatus
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CounselingApplication,
    CounselingMethod,
    SessionCampusException,
    TrainingEnrollment,
    TrainingEnrollmentStatus,
)
from apps.counseling.services import (
    build_case_session_cards,
    cancel_confirmed_appointment_by_counselor,
)
from apps.reports.appointment_calendar import build_calendar_events
from apps.scheduling.constants import IN_PERSON_CAMPUS_GURO, IN_PERSON_CAMPUS_JONGNO
from apps.scheduling.models import Appointment, AppointmentStatus, InPersonCampus
from apps.scheduling.services import create_and_confirm_appointment_by_counselor
from apps.sessions_app.models import CounselingJournal, ZoomMeeting


def _user(name, role):
    user = User.objects.create_user(
        email=f"{name}@campus-flow.example.com",
        password="pass12345",
        name=name,
        role=role,
        status=UserStatus.ACTIVE,
    )
    if role == UserRole.COUNSELOR:
        CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
        TrainingEnrollment.objects.create(
            counselor=user,
            cohort=1,
            status=TrainingEnrollmentStatus.ACTIVE,
        )
    return user


def _future(days, hour):
    return timezone.localtime(timezone.now() + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


@override_settings(EMAIL_ASYNC=False)
class CampusIntegrationFlowTests(TestCase):
    def setUp(self):
        self.admin = _user("흐름관리자", UserRole.ADMIN)
        self.client_user = _user("흐름내담", UserRole.CLIENT)
        self.counselor = _user("흐름상담", UserRole.COUNSELOR)
        self.admin_http = HttpClient()
        self.admin_http.force_login(self.admin)
        self.client_http = HttpClient()
        self.client_http.force_login(self.client_user)
        self.counselor_http = HttpClient()
        self.counselor_http.force_login(self.counselor)

    def _application(self, reason):
        return CounselingApplication.objects.create(
            client=self.client_user,
            counseling_types=["진로상담"],
            reason=reason,
            counseling_method=CounselingMethod.IN_PERSON,
            status=ApplicationStatus.WAITING_MATCH,
        )

    def _match(self, application, campus):
        response = self.admin_http.post(
            reverse("counseling:application_detail", args=[application.pk]),
            {
                "counselor": str(self.counselor.pk),
                "total_sessions": 4,
                "default_in_person_campus": campus,
            },
        )
        self.assertEqual(response.status_code, 302)
        return Case.objects.get(application=application)

    def test_guro_match_books_guro_and_shows_the_same_place_everywhere(self):
        application = self._application("구로흐름")
        case = self._match(application, IN_PERSON_CAMPUS_GURO)
        self.assertEqual(case.default_in_person_campus, IN_PERSON_CAMPUS_GURO)
        self.assertEqual(case.counseling_method, CounselingMethod.IN_PERSON)

        when = _future(12, 15)
        for role_http, url_name in (
            (self.client_http, "client:session_booking_calendar"),
            (self.counselor_http, "counselor:session_appointment_book"),
        ):
            page = role_http.get(
                reverse(url_name, kwargs={"case_pk": case.pk, "session_number": 1})
            )
            html = page.content.decode()
            self.assertEqual(page.status_code, 200)
            self.assertNotIn("따로 계산", html)
            self.assertNotIn("종로캠퍼스(2석)", html)
            self.assertRegex(html, r'value="GURO"\s+checked\s+disabled')
            self.assertNotRegex(html, r'value="JONGNO"\s+checked')

        slots = self.client_http.get(
            reverse("scheduling:booking_slots"),
            {
                "case_id": str(case.pk),
                "date": when.date().isoformat(),
                "session_number": "1",
                "campus": "JONGNO",
            },
        ).json()
        slot = next(item for item in slots["slots"] if "T15:00" in item["start"])
        self.assertEqual(slots["campus"], "GURO")
        self.assertEqual(slots["room_capacity"], 1)
        self.assertEqual(slot["room_remainings"]["JONGNO"], 2)
        self.assertEqual(slot["room_remainings"]["GURO"], 1)
        self.assertEqual(slot["state"], "available")

        self.client_http.post(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": case.pk, "session_number": 1},
            ),
            {
                "preferred_datetime": when.strftime("%Y-%m-%d %H:%M"),
                "in_person_campus": "JONGNO",
            },
        )
        pending = Appointment.objects.get(case=case, session_number=1)
        self.assertEqual(pending.status, AppointmentStatus.PENDING)
        self.assertEqual(pending.in_person_campus, InPersonCampus.GURO)

        self.counselor_http.post(
            reverse(
                "counselor:session_appointment_confirm",
                kwargs={"case_pk": case.pk, "appointment_pk": pending.pk},
            )
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(pending.in_person_campus, InPersonCampus.GURO)

        card = build_case_session_cards(case)[0]
        self.assertEqual(card.in_person_location_label, "구로캠퍼스")
        events = build_calendar_events(
            start=when - timedelta(hours=1),
            end=when + timedelta(hours=2),
            include_campus_in_title=True,
        )
        matched = [event for event in events if event["id"] == str(pending.pk)]
        self.assertEqual(len(matched), 1)
        self.assertIn("/구로", matched[0]["title"])
        self.assertEqual(matched[0]["extendedProps"]["location_label"], "구로캠퍼스")
        self.assertEqual(ZoomMeeting.objects.filter(appointment=pending).count(), 0)

    def test_session_exception_does_not_linger_after_revert_cancel_and_rebook(self):
        application = self._application("예외흐름")
        case = self._match(application, IN_PERSON_CAMPUS_JONGNO)
        detail = reverse("counseling:application_detail", args=[application.pk])
        self.admin_http.post(
            detail,
            {
                "action": "update_session_campus",
                "session_number": "2",
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        session_two_page = self.client_http.get(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": case.pk, "session_number": 2},
            )
        )
        session_one_page = self.client_http.get(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": case.pk, "session_number": 1},
            )
        )
        self.assertRegex(session_two_page.content.decode(), r'value="GURO"\s+checked\s+disabled')
        self.assertRegex(session_one_page.content.decode(), r'value="JONGNO"\s+checked\s+disabled')

        when = _future(13, 14)
        self.client_http.post(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": case.pk, "session_number": 2},
            ),
            {"preferred_datetime": when.strftime("%Y-%m-%d %H:%M"), "in_person_campus": "JONGNO"},
        )
        self.client_http.post(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": case.pk, "session_number": 1},
            ),
            {
                "preferred_datetime": _future(14, 16).strftime("%Y-%m-%d %H:%M"),
                "in_person_campus": "GURO",
            },
        )
        session_two = Appointment.objects.get(case=case, session_number=2)
        session_one = Appointment.objects.get(case=case, session_number=1)
        self.assertEqual(session_two.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(session_one.in_person_campus, InPersonCampus.JONGNO)
        self.counselor_http.post(
            reverse(
                "counselor:session_appointment_confirm",
                kwargs={"case_pk": case.pk, "appointment_pk": session_two.pk},
            )
        )
        self.counselor_http.post(
            reverse(
                "counselor:session_appointment_confirm",
                kwargs={"case_pk": case.pk, "appointment_pk": session_one.pk},
            )
        )
        session_two.refresh_from_db()
        session_one.refresh_from_db()
        self.assertEqual(
            SessionCampusException.objects.get(case=case, session_number=2).in_person_campus,
            session_two.in_person_campus,
        )

        mail.outbox.clear()
        self.admin_http.post(
            detail,
            {
                "action": "update_session_campus",
                "session_number": "2",
                "in_person_campus": IN_PERSON_CAMPUS_JONGNO,
                "clear": "1",
            },
        )
        session_two.refresh_from_db()
        self.assertEqual(session_two.in_person_campus, InPersonCampus.JONGNO)
        self.assertEqual(session_two.scheduled_at, when)
        self.assertFalse(SessionCampusException.objects.filter(case=case, session_number=2).exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(set(mail.outbox[0].to), {self.client_user.email, self.counselor.email})
        self.assertIn("종로캠퍼스", mail.outbox[0].body)
        self.assertEqual(session_one.in_person_campus, InPersonCampus.JONGNO)

        later = _future(16, 11)
        self.counselor_http.post(
            reverse(
                "counselor:session_appointment_reschedule",
                kwargs={"case_pk": case.pk, "session_number": 2},
            ),
            {
                "scheduled_at": later.strftime("%Y-%m-%d %H:%M"),
                "duration_minutes": "50",
                "in_person_campus": "GURO",
            },
        )
        session_two.refresh_from_db()
        self.assertEqual(session_two.scheduled_at, later)
        self.assertEqual(session_two.in_person_campus, InPersonCampus.JONGNO)

        cancel_confirmed_appointment_by_counselor(session_two, cancel_reason="내담자 요청으로 취소")
        session_two.refresh_from_db()
        self.assertEqual(session_two.status, AppointmentStatus.CANCELLED)
        self.assertEqual(session_two.in_person_campus, InPersonCampus.JONGNO)
        self.assertFalse(SessionCampusException.objects.filter(case=case).exists())

        rebooked, _zoom = create_and_confirm_appointment_by_counselor(
            case=case,
            session_number=2,
            scheduled_at=_future(18, 15),
            notify=False,
            in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        self.assertEqual(rebooked.in_person_campus, InPersonCampus.JONGNO)
        self.assertFalse(SessionCampusException.objects.filter(case=case, session_number=2).exists())

        self.admin_http.post(
            detail,
            {
                "action": "update_default_campus",
                "default_in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        case.refresh_from_db()
        session_one.refresh_from_db()
        rebooked.refresh_from_db()
        self.assertEqual(case.default_in_person_campus, IN_PERSON_CAMPUS_GURO)
        self.assertEqual(session_one.in_person_campus, InPersonCampus.JONGNO)
        self.assertEqual(rebooked.in_person_campus, InPersonCampus.JONGNO)
        self.assertEqual(CounselingJournal.objects.filter(case=case).count(), 0)

    def test_failed_campus_change_sends_no_mail_and_keeps_the_booking(self):
        application = self._application("만석흐름")
        case = self._match(application, IN_PERSON_CAMPUS_JONGNO)
        appointment, _zoom = create_and_confirm_appointment_by_counselor(
            case=case,
            session_number=1,
            scheduled_at=_future(19, 15),
            notify=False,
        )
        other_client = _user("만석흐름내담", UserRole.CLIENT)
        other_counselor = _user("만석흐름상담", UserRole.COUNSELOR)
        other_application = CounselingApplication.objects.create(
            client=other_client,
            counseling_types=["진로상담"],
            reason="만석",
            counseling_method=CounselingMethod.IN_PERSON,
            status=ApplicationStatus.IN_PROGRESS,
        )
        other_case = Case.objects.create(
            application=other_application,
            client=other_client,
            counselor=other_counselor,
            case_number="EX-FLOW-FULL",
            counseling_method=CounselingMethod.IN_PERSON,
            total_sessions=4,
            default_in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        Appointment.objects.create(
            case=other_case,
            counselor=other_counselor,
            client=other_client,
            scheduled_at=appointment.scheduled_at,
            duration_minutes=50,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            session_number=1,
            in_person_campus=InPersonCampus.GURO,
        )
        mail.outbox.clear()
        self.admin_http.post(
            reverse("counseling:application_detail", args=[application.pk]),
            {
                "action": "update_session_campus",
                "session_number": "1",
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        appointment.refresh_from_db()
        self.assertEqual(appointment.in_person_campus, InPersonCampus.JONGNO)
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertFalse(SessionCampusException.objects.filter(case=case).exists())
        self.assertEqual(len(mail.outbox), 0)
