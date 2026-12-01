"""종로·구로 대면 상담실을 따로 제한하고, 빈 장소는 종로로 유지한다."""

from datetime import datetime, time, timedelta

from django.template.loader import render_to_string
from django.test import Client as HttpClient, RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CounselorProfile, User, UserRole, UserStatus
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CaseStatus,
    CounselingApplication,
    CounselingMethod,
    SessionScheduleChangeRequest,
)
from apps.counseling.services import (
    approve_session_schedule_change_request,
    build_case_session_cards,
    cancel_confirmed_appointment_by_counselor,
)
from apps.reports.appointment_calendar import _serialize_event_row
from apps.scheduling.availability import local_timezone
from apps.scheduling.booking_calendar import build_booking_calendar_context
from apps.scheduling.constants import (
    DEFAULT_APPOINTMENT_DURATION_MINUTES,
    IN_PERSON_CAMPUS_GURO,
    IN_PERSON_CAMPUS_JONGNO,
)
from apps.scheduling.in_person_room_capacity import (
    IN_PERSON_GURO_ROOM_CAPACITY_FULL_MESSAGE,
    IN_PERSON_ROOM_CAPACITY_FULL_MESSAGE,
    count_overlapping_confirmed_in_person,
)
from apps.scheduling.models import Appointment, AppointmentStatus, InPersonCampus
from apps.scheduling.services import (
    AppointmentServiceError,
    confirm_appointment_with_zoom,
    reschedule_confirmed_appointment,
)


def _user(name: str, role: str) -> User:
    user = User.objects.create_user(
        email=f"{name}@campus.example.com",
        password="pass12345",
        name=name,
        role=role,
        status=UserStatus.ACTIVE,
    )
    if role == UserRole.COUNSELOR:
        CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
    return user


def _case(client: User, counselor: User, label: str, method=CounselingMethod.IN_PERSON) -> Case:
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
        case_number=f"CASE-{label}",
        status=CaseStatus.ACTIVE,
        counseling_method=method,
        total_sessions=4,
    )


def _appointment(case: Case, when, *, campus="", status=AppointmentStatus.CONFIRMED, session_number=1):
    return Appointment.objects.create(
        case=case,
        counselor=case.counselor,
        client=case.client,
        scheduled_at=when,
        duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
        status=status,
        confirmed_at=timezone.now() if status == AppointmentStatus.CONFIRMED else None,
        session_number=session_number,
        in_person_campus=campus,
    )


class InPersonCampusCapacityTests(TestCase):
    def setUp(self):
        self.when = timezone.now().replace(hour=14, minute=0, second=0, microsecond=0) + timedelta(days=8)
        self.counselors = [_user(f"상담사{idx}", UserRole.COUNSELOR) for idx in range(4)]
        self.clients = [_user(f"내담자{idx}", UserRole.CLIENT) for idx in range(4)]

    def test_blank_campus_counts_as_jongno_not_guro(self):
        case = _case(self.clients[0], self.counselors[0], "BLANK")
        _appointment(case, self.when, campus="")
        self.assertEqual(
            count_overlapping_confirmed_in_person(
                scheduled_at=self.when,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
                campus=IN_PERSON_CAMPUS_JONGNO,
            ),
            1,
        )
        self.assertEqual(
            count_overlapping_confirmed_in_person(
                scheduled_at=self.when,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
                campus=IN_PERSON_CAMPUS_GURO,
            ),
            0,
        )

    def test_campuses_are_independent_and_guro_allows_only_one(self):
        jongno_cases = [
            _case(self.clients[idx], self.counselors[idx], f"JN{idx}") for idx in range(2)
        ]
        for case in jongno_cases:
            _appointment(case, self.when, campus=InPersonCampus.JONGNO)

        guro_case = _case(self.clients[2], self.counselors[2], "GR")
        pending = _appointment(
            guro_case,
            self.when,
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.PENDING,
        )
        confirm_appointment_with_zoom(pending, notify=False)
        pending.refresh_from_db()
        self.assertEqual(pending.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(pending.in_person_campus, InPersonCampus.GURO)

        second = _appointment(
            _case(self.clients[3], self.counselors[3], "GR2"),
            self.when,
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.PENDING,
        )
        with self.assertRaises(AppointmentServiceError) as ctx:
            confirm_appointment_with_zoom(second, notify=False)
        self.assertEqual(str(ctx.exception), IN_PERSON_GURO_ROOM_CAPACITY_FULL_MESSAGE)

        third_jongno = _appointment(
            _case(_user("내담자추가", UserRole.CLIENT), _user("상담사추가", UserRole.COUNSELOR), "JN3"),
            self.when,
            campus="",
            status=AppointmentStatus.PENDING,
        )
        with self.assertRaises(AppointmentServiceError) as jongno_ctx:
            confirm_appointment_with_zoom(third_jongno, notify=False)
        self.assertEqual(str(jongno_ctx.exception), IN_PERSON_ROOM_CAPACITY_FULL_MESSAGE)

    def test_reschedule_without_campus_keeps_jongno_and_does_not_use_guro(self):
        case = _case(self.clients[0], self.counselors[0], "KEEP")
        appointment = _appointment(case, self.when, campus="")
        guro = _appointment(
            _case(self.clients[1], self.counselors[1], "GUROFULL"),
            self.when + timedelta(hours=3),
            campus=InPersonCampus.GURO,
        )
        moved, _warning = reschedule_confirmed_appointment(
            appointment,
            new_scheduled_at=guro.scheduled_at,
            skip_availability=True,
        )
        moved.refresh_from_db()
        self.assertEqual(moved.in_person_campus, "")
        self.assertNotEqual(moved.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(
            count_overlapping_confirmed_in_person(
                scheduled_at=guro.scheduled_at,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
                campus=IN_PERSON_CAMPUS_GURO,
            ),
            1,
        )

    def test_reschedule_can_switch_campus_and_failed_switch_keeps_original(self):
        case = _case(self.clients[0], self.counselors[0], "SWITCH")
        appointment = _appointment(case, self.when, campus=InPersonCampus.JONGNO)
        later = self.when + timedelta(hours=4)
        moved, _warning = reschedule_confirmed_appointment(
            appointment,
            new_scheduled_at=later,
            skip_availability=True,
            in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        self.assertEqual(moved.in_person_campus, InPersonCampus.GURO)

        blocker = _appointment(
            _case(self.clients[1], self.counselors[1], "BLOCK"),
            self.when,
            campus=InPersonCampus.GURO,
        )
        with self.assertRaises(AppointmentServiceError):
            reschedule_confirmed_appointment(
                moved,
                new_scheduled_at=blocker.scheduled_at,
                skip_availability=True,
                in_person_campus=IN_PERSON_CAMPUS_GURO,
            )
        moved.refresh_from_db()
        self.assertEqual(moved.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(moved.scheduled_at, later)

        staying = _appointment(
            _case(self.clients[2], self.counselors[2], "STAY"),
            self.when + timedelta(hours=1),
            campus="",
        )
        with self.assertRaises(AppointmentServiceError):
            reschedule_confirmed_appointment(
                staying,
                new_scheduled_at=blocker.scheduled_at,
                skip_availability=True,
                in_person_campus=IN_PERSON_CAMPUS_GURO,
            )
        staying.refresh_from_db()
        self.assertEqual(staying.in_person_campus, "")
        self.assertNotEqual(staying.scheduled_at, blocker.scheduled_at)

    def test_cancel_frees_the_campus_seat(self):
        case = _case(self.clients[0], self.counselors[0], "CANCEL")
        appointment = _appointment(case, self.when, campus=InPersonCampus.GURO)
        cancel_confirmed_appointment_by_counselor(appointment, cancel_reason="내담자 요청으로 취소")
        pending = _appointment(
            _case(self.clients[1], self.counselors[1], "NEXT"),
            self.when,
            campus=InPersonCampus.GURO,
            status=AppointmentStatus.PENDING,
        )
        confirm_appointment_with_zoom(pending, notify=False)
        pending.refresh_from_db()
        self.assertEqual(pending.status, AppointmentStatus.CONFIRMED)

    def test_blank_schedule_change_keeps_campus_until_explicit_guro(self):
        case = _case(self.clients[0], self.counselors[0], "CHANGE")
        appointment = _appointment(case, self.when, campus="")
        later = self.when + timedelta(days=1)
        request = SessionScheduleChangeRequest.objects.create(
            case=case,
            session_number=1,
            appointment=appointment,
            client=case.client,
            preferred_datetime=later,
            preferred_in_person_campus="",
        )
        updated, _old, _warning = approve_session_schedule_change_request(request)
        self.assertEqual(updated.in_person_campus, "")
        self.assertNotEqual(updated.in_person_campus, InPersonCampus.GURO)

        guro_time = later + timedelta(days=1)
        second = SessionScheduleChangeRequest.objects.create(
            case=case,
            session_number=1,
            appointment=updated,
            client=case.client,
            preferred_datetime=guro_time,
            preferred_in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        switched, _old, _warning = approve_session_schedule_change_request(second)
        self.assertEqual(switched.in_person_campus, "")
        self.assertNotEqual(switched.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(switched.scheduled_at, guro_time)


class InPersonCampusDisplayTests(TestCase):
    def setUp(self):
        self.when = timezone.now().replace(hour=11, minute=0, second=0, microsecond=0) + timedelta(days=5)
        self.client_user = _user("표시내담자", UserRole.CLIENT)
        self.counselor = _user("표시상담사", UserRole.COUNSELOR)
        self.factory = RequestFactory()

    def _html(self, template_name, case, campus):
        _appointment(case, self.when, campus=campus, session_number=1)
        card = build_case_session_cards(case)[0]
        request = self.factory.get("/cases/detail/")
        return render_to_string(template_name, {"session": card, "case": case, "request": request}), card

    def test_client_and_counselor_cards_show_campus(self):
        jongno = _case(self.client_user, self.counselor, "SHOW-JN")
        client_html, card = self._html("client/partials/session_card.html", jongno, "")
        self.assertEqual(card.in_person_location_label, "종로캠퍼스")
        self.assertIn("종로캠퍼스", client_html)

        other_client = _user("구로내담자", UserRole.CLIENT)
        guro = _case(other_client, _user("구로상담사", UserRole.COUNSELOR), "SHOW-GR")
        counselor_html, guro_card = self._html(
            "counselor/partials/session_card.html",
            guro,
            InPersonCampus.GURO,
        )
        self.assertEqual(guro_card.in_person_location_label, "구로캠퍼스")
        self.assertIn("구로캠퍼스", counselor_html)

    def test_remote_card_does_not_show_a_campus(self):
        case = _case(self.client_user, self.counselor, "REMOTE", CounselingMethod.REMOTE)
        _html, card = self._html("client/partials/session_card.html", case, InPersonCampus.JONGNO)
        self.assertEqual(card.in_person_location_label, "")
        self.assertNotIn("종로캠퍼스", _html)

    def test_booking_page_offers_both_campuses_for_in_person_only(self):
        case = _case(self.client_user, self.counselor, "PICK")
        html = render_to_string(
            "includes/booking_campus_picker.html",
            build_booking_calendar_context(case, role="client"),
        )
        self.assertIn("종로캠퍼스", html)
        self.assertIn("구로캠퍼스", html)
        self.assertIn('value="JONGNO"', html)
        self.assertIn('value="GURO"', html)
        self.assertIn("checked", html)
        self.assertIn("disabled", html)

        remote = _case(_user("비대면내담자", UserRole.CLIENT), self.counselor, "PICK-R", CounselingMethod.REMOTE)
        remote_html = render_to_string(
            "includes/booking_campus_picker.html",
            build_booking_calendar_context(remote, role="counselor"),
        )
        self.assertEqual(remote_html.strip(), "")

    def test_calendar_event_includes_location_without_changing_method_label(self):
        event = _serialize_event_row(
            {
                "id": "1",
                "title": "내담자 (1회차)",
                "start": self.when.isoformat(),
                "end": (self.when + timedelta(minutes=50)).isoformat(),
                "counseling_method": CounselingMethod.IN_PERSON,
                "in_person_campus": "",
                "status": AppointmentStatus.CONFIRMED,
            }
        )
        self.assertEqual(event["extendedProps"]["counseling_method_label"], "대면")
        self.assertEqual(event["extendedProps"]["location_label"], "종로캠퍼스")

        remote = _serialize_event_row(
            {
                "id": "2",
                "title": "내담자 (1회차)",
                "start": self.when.isoformat(),
                "end": (self.when + timedelta(minutes=50)).isoformat(),
                "counseling_method": CounselingMethod.REMOTE,
                "in_person_campus": IN_PERSON_CAMPUS_GURO,
                "status": AppointmentStatus.CONFIRMED,
            }
        )
        self.assertEqual(remote["extendedProps"]["location_label"], "")
        self.assertEqual(remote["extendedProps"]["counseling_method_label"], "비대면")


class InPersonCampusSlotApiTests(TestCase):
    def setUp(self):
        self.http = HttpClient()
        self.on_date = (timezone.now() + timedelta(days=12)).date()
        self.slot_start = timezone.make_aware(
            datetime.combine(self.on_date, time(14, 0)),
            local_timezone(),
        )
        self.client_user = _user("슬롯내담자", UserRole.CLIENT)
        self.counselor = _user("슬롯상담사", UserRole.COUNSELOR)
        self.case = _case(self.client_user, self.counselor, "SLOT")

    def _fill(self, campus, count):
        for idx in range(count):
            client = _user(f"채움{campus}{idx}", UserRole.CLIENT)
            counselor = _user(f"채움상담{campus}{idx}", UserRole.COUNSELOR)
            case = _case(client, counselor, f"FILL-{campus}-{idx}")
            _appointment(case, self.slot_start, campus=campus)

    def test_assigned_campus_decides_the_slot_even_if_the_query_asks_for_the_other(self):
        self._fill(InPersonCampus.JONGNO, 2)
        self.http.force_login(self.client_user)
        url = reverse("scheduling:booking_slots")
        forged = self.http.get(
            url,
            {"case_id": str(self.case.pk), "date": self.on_date.isoformat(), "campus": "GURO"},
        ).json()
        self.assertEqual(forged["campus"], "JONGNO")
        self.assertEqual(forged["room_capacity"], 2)
        full_slot = next(slot for slot in forged["slots"] if "T14:00" in slot["start"])
        self.assertEqual(full_slot["state"], "room_full")
        self.assertEqual(full_slot["room_remainings"]["JONGNO"], 0)
        self.assertEqual(full_slot["room_remainings"]["GURO"], 1)

        self.case.default_in_person_campus = IN_PERSON_CAMPUS_GURO
        self.case.save(update_fields=["default_in_person_campus"])
        guro = self.http.get(
            url,
            {"case_id": str(self.case.pk), "date": self.on_date.isoformat(), "campus": "JONGNO"},
        ).json()
        self.assertEqual(guro["campus"], "GURO")
        self.assertEqual(guro["room_capacity"], 1)
        open_slot = next(slot for slot in guro["slots"] if "T14:00" in slot["start"])
        self.assertEqual(open_slot["state"], "available")
        self.assertEqual(open_slot["room_remainings"]["GURO"], 1)
