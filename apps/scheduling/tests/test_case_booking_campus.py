"""신규 예약은 사례 기본 장소를 쓰고, 기존 예약은 저장된 장소를 유지한다."""

from datetime import timedelta

from django.contrib.messages import get_messages
from django.test import Client as HttpClient, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CounselorProfile, User, UserRole, UserStatus
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CaseStatus,
    CounselingApplication,
    CounselingMethod,
)
from apps.scheduling.constants import (
    IN_PERSON_CAMPUS_GURO,
    IN_PERSON_CAMPUS_JONGNO,
)
from apps.scheduling.models import Appointment, AppointmentStatus, InPersonCampus
from apps.sessions_app.models import ZoomMeeting
from apps.scheduling.services import create_appointment_request


def _user(name: str, role: str) -> User:
    user = User.objects.create_user(
        email=f"{name}@booking-campus.example.com",
        password="pass12345",
        name=name,
        role=role,
        status=UserStatus.ACTIVE,
    )
    if role == UserRole.COUNSELOR:
        CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
    return user


def _case(client, counselor, label, method=CounselingMethod.IN_PERSON, campus=""):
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
        case_number=f"BOOK-{label}",
        status=CaseStatus.ACTIVE,
        counseling_method=method,
        total_sessions=4,
        default_in_person_campus=campus,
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
        hour=hour,
        minute=0,
        second=0,
        microsecond=0,
    )


def _messages(response):
    return [message.message for message in get_messages(response.wsgi_request)]


class BookingCampusPageTests(TestCase):
    def test_both_pages_show_the_fixed_campus_and_hide_the_top_picker(self):
        client_user = _user("화면내담", UserRole.CLIENT)
        counselor = _user("화면상담", UserRole.COUNSELOR)
        case = _case(client_user, counselor, "PAGE", campus=IN_PERSON_CAMPUS_GURO)
        http = HttpClient()

        http.force_login(client_user)
        client_page = http.get(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": case.pk, "session_number": 1},
            )
        )
        counselor_http = HttpClient()
        counselor_http.force_login(counselor)
        counselor_page = counselor_http.get(
            reverse(
                "counselor:session_appointment_book",
                kwargs={"case_pk": case.pk, "session_number": 1},
            )
        )

        for page in (client_page, counselor_page):
            self.assertEqual(page.status_code, 200)
            html = page.content.decode()
            self.assertNotIn("따로 계산", html)
            self.assertNotIn("종로캠퍼스(2석)", html)
            self.assertRegex(html, r'value="GURO"\s+checked\s+disabled')
            self.assertRegex(html, r'value="JONGNO"\s+disabled')
            self.assertNotRegex(html, r'value="JONGNO"\s+checked')

    def test_existing_appointment_page_shows_the_stored_campus(self):
        client_user = _user("유지내담", UserRole.CLIENT)
        counselor = _user("유지상담", UserRole.COUNSELOR)
        case = _case(client_user, counselor, "STORED", campus=IN_PERSON_CAMPUS_JONGNO)
        _appointment(case, _future(days=4, hour=11), campus=InPersonCampus.GURO)
        http = HttpClient()
        http.force_login(counselor)
        page = http.get(
            reverse(
                "counselor:session_appointment_reschedule",
                kwargs={"case_pk": case.pk, "session_number": 1},
            )
        )
        html = page.content.decode()
        self.assertRegex(html, r'value="GURO"\s+checked\s+disabled')
        self.assertNotRegex(html, r'value="JONGNO"\s+checked')

    def test_remote_booking_page_has_no_campus_radios(self):
        client_user = _user("원격내담", UserRole.CLIENT)
        counselor = _user("원격상담", UserRole.COUNSELOR)
        case = _case(client_user, counselor, "REMOTE", method=CounselingMethod.REMOTE)
        http = HttpClient()
        http.force_login(client_user)
        page = http.get(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": case.pk, "session_number": 1},
            )
        )
        html = page.content.decode()
        self.assertNotIn("상담 장소", html)
        self.assertNotIn('name="in_person_campus"', html)


class BookingCampusSaveTests(TestCase):
    def setUp(self):
        self.client_user = _user("저장내담", UserRole.CLIENT)
        self.counselor = _user("저장상담", UserRole.COUNSELOR)
        self.when = _future()
        self.when_text = self.when.strftime("%Y-%m-%d %H:%M")

    def _fill(self, campus, count, hour=15):
        for idx in range(count):
            client = _user(f"만석내담{campus}{idx}{hour}", UserRole.CLIENT)
            counselor = _user(f"만석상담{campus}{idx}{hour}", UserRole.COUNSELOR)
            case = _case(client, counselor, f"FULL-{campus}-{idx}-{hour}", campus=campus)
            _appointment(case, _future(hour=hour), campus=campus)

    def test_client_and_counselor_new_bookings_use_the_case_default(self):
        jongno = _case(
            self.client_user,
            self.counselor,
            "NEW-JN",
            campus=IN_PERSON_CAMPUS_JONGNO,
        )
        guro_client = _user("구로내담", UserRole.CLIENT)
        guro_counselor = _user("구로상담", UserRole.COUNSELOR)
        guro = _case(guro_client, guro_counselor, "NEW-GR", campus=IN_PERSON_CAMPUS_GURO)

        client_http = HttpClient()
        client_http.force_login(self.client_user)
        client_http.post(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": jongno.pk, "session_number": 1},
            ),
            {"preferred_datetime": self.when_text, "in_person_campus": "GURO"},
        )
        created = Appointment.objects.get(case=jongno, session_number=1)
        self.assertEqual(created.status, AppointmentStatus.PENDING)
        self.assertEqual(created.in_person_campus, InPersonCampus.JONGNO)

        counselor_http = HttpClient()
        counselor_http.force_login(guro_counselor)
        counselor_http.post(
            reverse(
                "counselor:session_appointment_book",
                kwargs={"case_pk": guro.pk, "session_number": 1},
            ),
            {
                "scheduled_at": self.when_text,
                "duration_minutes": "50",
                "in_person_campus": "JONGNO",
            },
        )
        confirmed = Appointment.objects.get(case=guro, session_number=1)
        self.assertEqual(confirmed.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(confirmed.in_person_campus, InPersonCampus.GURO)

    def test_missing_campus_field_still_saves_the_case_default(self):
        case = _case(self.client_user, self.counselor, "OMIT", campus=IN_PERSON_CAMPUS_GURO)
        created = create_appointment_request(
            case=case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=1,
            notify=False,
            in_person_campus=None,
        )
        self.assertEqual(created.in_person_campus, InPersonCampus.GURO)

    def test_full_assigned_campus_rejects_without_switching(self):
        case = _case(self.client_user, self.counselor, "FULL", campus=IN_PERSON_CAMPUS_JONGNO)
        self._fill(InPersonCampus.JONGNO, 2)
        http = HttpClient()
        http.force_login(self.client_user)
        response = http.post(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": case.pk, "session_number": 1},
            ),
            {"preferred_datetime": self.when_text, "in_person_campus": "GURO"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Appointment.objects.filter(case=case).exists())
        self.assertTrue(any("종로캠퍼스" in text for text in _messages(response)))
        self.assertFalse(any("구로" in text for text in _messages(response)))

    def test_pending_confirm_and_reschedule_keep_the_stored_campus(self):
        case = _case(self.client_user, self.counselor, "KEEP", campus=IN_PERSON_CAMPUS_JONGNO)
        pending = _appointment(
            case,
            self.when,
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.PENDING,
            session_number=1,
        )
        http = HttpClient()
        http.force_login(self.counselor)
        http.post(
            reverse(
                "counselor:session_appointment_confirm",
                kwargs={"case_pk": case.pk, "appointment_pk": pending.pk},
            )
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(pending.in_person_campus, InPersonCampus.GURO)

        case.default_in_person_campus = IN_PERSON_CAMPUS_JONGNO
        case.save(update_fields=["default_in_person_campus"])
        later = _future(days=20, hour=16)
        http.post(
            reverse(
                "counselor:session_appointment_reschedule",
                kwargs={"case_pk": case.pk, "session_number": 1},
            ),
            {
                "scheduled_at": later.strftime("%Y-%m-%d %H:%M"),
                "duration_minutes": "50",
                "in_person_campus": "JONGNO",
            },
        )
        pending.refresh_from_db()
        self.assertEqual(pending.scheduled_at, later)
        self.assertEqual(pending.in_person_campus, InPersonCampus.GURO)

        new_default = _future(days=21, hour=17)
        case.default_in_person_campus = IN_PERSON_CAMPUS_GURO
        case.save(update_fields=["default_in_person_campus"])
        client_http = HttpClient()
        client_http.force_login(self.client_user)
        client_http.post(
            reverse(
                "client:session_booking_calendar",
                kwargs={"case_pk": case.pk, "session_number": 2},
            ),
            {"preferred_datetime": new_default.strftime("%Y-%m-%d %H:%M")},
        )
        second = Appointment.objects.get(case=case, session_number=2)
        self.assertEqual(second.in_person_campus, InPersonCampus.GURO)
        pending.refresh_from_db()
        self.assertEqual(pending.in_person_campus, InPersonCampus.GURO)

    def test_remote_request_does_not_store_a_forged_campus_or_create_zoom(self):
        case = _case(
            self.client_user,
            self.counselor,
            "ZOOM",
            method=CounselingMethod.REMOTE,
        )
        created = create_appointment_request(
            case=case,
            client=self.client_user,
            scheduled_at=self.when,
            session_number=1,
            notify=False,
            in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        self.assertEqual(created.in_person_campus, InPersonCampus.JONGNO)
        self.assertFalse(ZoomMeeting.objects.filter(appointment=created).exists())

    def test_slot_remainings_count_a_partial_overlap_on_both_campuses(self):
        case = _case(self.client_user, self.counselor, "SLOT", campus=IN_PERSON_CAMPUS_JONGNO)
        _appointment(
            _case(_user("겹침내담", UserRole.CLIENT), _user("겹침상담", UserRole.COUNSELOR), "OVER"),
            self.when - timedelta(minutes=30),
            campus=InPersonCampus.JONGNO,
        )
        http = HttpClient()
        http.force_login(self.client_user)
        payload = http.get(
            reverse("scheduling:booking_slots"),
            {"case_id": str(case.pk), "date": self.when.date().isoformat(), "campus": "GURO"},
        ).json()
        slot = next(item for item in payload["slots"] if "T15:00" in item["start"])
        self.assertEqual(payload["campus"], "JONGNO")
        self.assertEqual(slot["room_remainings"]["JONGNO"], 1)
        self.assertEqual(slot["room_remainings"]["GURO"], 1)
        self.assertEqual(slot["state"], "available")
