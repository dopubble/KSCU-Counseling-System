"""구로 대면 예약의 화면 표시명. 장소값과 정원 계산은 바꾸지 않는다."""

import importlib
from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.db import migrations
from django.test import Client, TestCase, override_settings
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
from apps.counseling.services import build_case_session_cards
from apps.reports.appointment_calendar import build_calendar_events
from apps.scheduling.constants import DEFAULT_APPOINTMENT_DURATION_MINUTES
from apps.scheduling.in_person_room_capacity import count_overlapping_confirmed_in_person
from apps.scheduling.models import Appointment, AppointmentStatus, InPersonCampus, InPersonFloorLabel
from apps.sessions_app.models import ZoomMeeting


def _user(name, *, role=UserRole.CLIENT, superuser=False):
    if superuser:
        return User.objects.create_superuser(
            email=f"{name}@floor.example.com",
            password="pass12345",
            name=name,
        )
    user = User.objects.create_user(
        email=f"{name}@floor.example.com",
        password="pass12345",
        name=name,
        role=role,
        status=UserStatus.ACTIVE,
    )
    if role == UserRole.COUNSELOR:
        CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
    return user


def _case(client, counselor, label, *, method=CounselingMethod.IN_PERSON):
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
        case_number=f"FL-{label}",
        status=CaseStatus.ACTIVE,
        counseling_method=method,
        total_sessions=2,
        default_in_person_campus=InPersonCampus.GURO if method == CounselingMethod.IN_PERSON else "",
    )


def _appointment(case, when, *, campus, session_number=1, status=AppointmentStatus.CONFIRMED, floor=""):
    return Appointment.objects.create(
        case=case,
        counselor=case.counselor,
        client=case.client,
        scheduled_at=when,
        duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
        status=status,
        session_number=session_number,
        in_person_campus=campus,
        in_person_floor_label=floor,
        confirmed_at=timezone.now() if status == AppointmentStatus.CONFIRMED else None,
    )


def _post_data(appointment, *, campus, floor="", status=None):
    when = timezone.localtime(appointment.scheduled_at)
    return {
        "case": str(appointment.case_id),
        "client": str(appointment.client_id),
        "counselor": str(appointment.counselor_id),
        "scheduled_at_0": when.date().isoformat(),
        "scheduled_at_1": when.strftime("%H:%M:%S"),
        "duration_minutes": appointment.duration_minutes,
        "status": status or appointment.status,
        "session_number": appointment.session_number or "",
        "request_message": "",
        "cancel_reason": "",
        "in_person_campus": campus,
        "in_person_floor_label": floor,
    }


@override_settings(ZOOM_LICENSED_USERS="host1@example.com,host2@example.com")
class InPersonFloorDisplayTests(TestCase):
    def setUp(self):
        self.when = timezone.localtime(timezone.now() + timedelta(days=12)).replace(
            hour=11, minute=0, second=0, microsecond=0
        )
        self.admin = _user("층관리자", superuser=True)
        self.http = Client()
        self.http.force_login(self.admin)
        self.client_user = _user("층내담")
        self.counselor = _user("층상담", role=UserRole.COUNSELOR)
        self.case = _case(self.client_user, self.counselor, "MAIN")

    def _change(self, appointment, **kwargs):
        return self.http.post(
            reverse("admin:scheduling_appointment_change", args=[appointment.pk]),
            _post_data(appointment, **kwargs),
        )

    def _event(self, appointment):
        start = self.when - timedelta(hours=2)
        end = self.when + timedelta(days=1)
        events = build_calendar_events(
            start=start,
            end=end,
            include_campus_in_title=True,
        )
        return next(item for item in events if item["id"] == str(appointment.pk))

    def test_migration_only_adds_the_display_field(self):
        migration = importlib.import_module(
            "apps.scheduling.migrations.0015_appointment_in_person_floor_label"
        ).Migration
        self.assertEqual(
            migration.dependencies,
            [("scheduling", "0014_appointment_in_person_campus")],
        )
        self.assertEqual(len(migration.operations), 1)
        operation = migration.operations[0]
        self.assertIsInstance(operation, migrations.AddField)
        self.assertEqual(operation.name, "in_person_floor_label")
        self.assertEqual(operation.field.default, "")
        self.assertFalse(any(isinstance(item, migrations.RunPython) for item in migration.operations))

    def test_unset_guro_booking_keeps_the_existing_words(self):
        appointment = _appointment(self.case, self.when, campus=InPersonCampus.GURO)
        card = build_case_session_cards(self.case)[0]
        event = self._event(appointment)
        self.assertEqual(appointment.in_person_floor_label, "")
        self.assertEqual(card.in_person_location_label, "구로캠퍼스")
        self.assertEqual(event["title"], f"{self.client_user.name}(1회차/구로)")
        self.assertEqual(event["extendedProps"]["location_label"], "구로캠퍼스")
        self.assertNotIn("counseling_method_detail_label", event["extendedProps"])

    def test_floor_choice_changes_only_that_appointment_display(self):
        first = _appointment(self.case, self.when, campus=InPersonCampus.GURO, session_number=1)
        second = _appointment(
            self.case,
            self.when + timedelta(days=1),
            campus=InPersonCampus.GURO,
            session_number=2,
        )
        response = self._change(first, campus=InPersonCampus.GURO, floor=InPersonFloorLabel.FLOOR_1)
        self.assertEqual(response.status_code, 302, response.content[:500])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(first.in_person_floor_label, InPersonFloorLabel.FLOOR_1)
        self.assertEqual(second.in_person_floor_label, "")
        self.assertEqual(second.in_person_campus, InPersonCampus.GURO)

        cards = {card.session_number: card for card in build_case_session_cards(self.case)}
        self.assertEqual(cards[1].in_person_location_label, "구로캠퍼스(1층)")
        self.assertEqual(cards[2].in_person_location_label, "구로캠퍼스")
        event = self._event(first)
        self.assertEqual(event["title"], f"{self.client_user.name}(1회차/구로 1층)")
        self.assertEqual(event["extendedProps"]["location_label"], "구로캠퍼스")
        self.assertEqual(event["extendedProps"]["counseling_method_detail_label"], "대면(구로 1층)")

        b1 = self._change(first, campus=InPersonCampus.GURO, floor=InPersonFloorLabel.B1)
        self.assertEqual(b1.status_code, 302, b1.content[:500])
        first.refresh_from_db()
        event = self._event(first)
        cards = {card.session_number: card for card in build_case_session_cards(self.case)}
        self.assertEqual(first.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(cards[1].in_person_location_label, "구로캠퍼스(B1)")
        self.assertEqual(event["title"], f"{self.client_user.name}(1회차/구로 B1)")
        self.assertEqual(event["extendedProps"]["counseling_method_detail_label"], "대면(구로 B1)")

        reset = self._change(first, campus=InPersonCampus.GURO, floor="")
        self.assertEqual(reset.status_code, 302, reset.content[:500])
        first.refresh_from_db()
        cards = {card.session_number: card for card in build_case_session_cards(self.case)}
        event = self._event(first)
        self.assertEqual(first.in_person_floor_label, "")
        self.assertEqual(cards[1].in_person_location_label, "구로캠퍼스")
        self.assertEqual(event["title"], f"{self.client_user.name}(1회차/구로)")
        self.assertNotIn("counseling_method_detail_label", event["extendedProps"])

    def test_floor_save_does_not_change_capacity_zoom_or_mail(self):
        appointment = _appointment(self.case, self.when, campus=InPersonCampus.GURO)
        before = count_overlapping_confirmed_in_person(
            scheduled_at=appointment.scheduled_at,
            duration_minutes=appointment.duration_minutes,
            campus=InPersonCampus.GURO,
        )
        with patch("apps.scheduling.admin.ensure_in_person_room_capacity") as capacity:
            response = self._change(
                appointment,
                campus=InPersonCampus.GURO,
                floor=InPersonFloorLabel.FLOOR_1,
            )
        self.assertEqual(response.status_code, 302, response.content[:500])
        capacity.assert_not_called()
        appointment.refresh_from_db()
        after = count_overlapping_confirmed_in_person(
            scheduled_at=appointment.scheduled_at,
            duration_minutes=appointment.duration_minutes,
            campus=InPersonCampus.GURO,
        )
        self.assertEqual(before, after)
        self.assertEqual(appointment.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(appointment.scheduled_at, self.when)
        self.assertFalse(ZoomMeeting.objects.filter(appointment=appointment).exists())
        self.assertEqual(len(mail.outbox), 0)

        other_case = _case(_user("다른내담"), _user("다른상담", role=UserRole.COUNSELOR), "OTHER")
        blocked = self.http.post(
            reverse("admin:scheduling_appointment_add"),
            {
                "case": str(other_case.pk),
                "client": str(other_case.client_id),
                "counselor": str(other_case.counselor_id),
                "scheduled_at_0": timezone.localtime(self.when).date().isoformat(),
                "scheduled_at_1": timezone.localtime(self.when).strftime("%H:%M:%S"),
                "duration_minutes": DEFAULT_APPOINTMENT_DURATION_MINUTES,
                "status": AppointmentStatus.CONFIRMED,
                "session_number": "1",
                "request_message": "",
                "cancel_reason": "",
                "in_person_campus": InPersonCampus.GURO,
            },
            follow=True,
        )
        self.assertContains(blocked, "대면 상담실 정원이 부족")
        self.assertFalse(Appointment.objects.filter(case=other_case).exists())

    def test_jongno_and_remote_do_not_show_a_stored_floor(self):
        jongno = _appointment(
            self.case,
            self.when,
            campus=InPersonCampus.JONGNO,
            floor=InPersonFloorLabel.FLOOR_1,
        )
        card = build_case_session_cards(self.case)[0]
        event = self._event(jongno)
        self.assertEqual(card.in_person_location_label, "종로캠퍼스")
        self.assertEqual(event["title"], f"{self.client_user.name}(1회차/종로)")
        self.assertNotIn("counseling_method_detail_label", event["extendedProps"])

        remote_case = _case(
            _user("원격내담"),
            self.counselor,
            "REMOTE",
            method=CounselingMethod.REMOTE,
        )
        remote = _appointment(
            remote_case,
            self.when + timedelta(hours=3),
            campus=InPersonCampus.GURO,
            floor=InPersonFloorLabel.B1,
            status=AppointmentStatus.PENDING,
        )
        remote_cards = build_case_session_cards(remote_case)
        self.assertEqual(remote_cards[0].in_person_location_label, "")
        cleared = self._change(remote, campus=InPersonCampus.GURO, floor=InPersonFloorLabel.B1)
        self.assertEqual(cleared.status_code, 302, cleared.content[:500])
        remote.refresh_from_db()
        self.assertEqual(remote.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(remote.in_person_floor_label, "")
        self.assertFalse(ZoomMeeting.objects.filter(appointment=remote).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_leaving_guro_clears_the_floor_so_it_does_not_return(self):
        appointment = _appointment(
            self.case,
            self.when,
            campus=InPersonCampus.GURO,
            floor=InPersonFloorLabel.FLOOR_1,
            status=AppointmentStatus.PENDING,
        )
        to_jongno = self._change(
            appointment,
            campus=InPersonCampus.JONGNO,
            floor=InPersonFloorLabel.FLOOR_1,
            status=AppointmentStatus.PENDING,
        )
        self.assertEqual(to_jongno.status_code, 302, to_jongno.content[:500])
        appointment.refresh_from_db()
        self.assertEqual(appointment.in_person_campus, InPersonCampus.JONGNO)
        self.assertEqual(appointment.in_person_floor_label, "")
        self.assertEqual(build_case_session_cards(self.case)[0].in_person_location_label, "종로캠퍼스")

        back = self._change(
            appointment,
            campus=InPersonCampus.GURO,
            floor="",
            status=AppointmentStatus.PENDING,
        )
        self.assertEqual(back.status_code, 302, back.content[:500])
        appointment.refresh_from_db()
        self.assertEqual(appointment.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(appointment.in_person_floor_label, "")
        self.assertEqual(build_case_session_cards(self.case)[0].in_person_location_label, "구로캠퍼스")

    def test_add_page_hides_the_floor_field_and_keeps_autofill(self):
        add_page = self.http.get(reverse("admin:scheduling_appointment_add"))
        change_page = self.http.get(
            reverse(
                "admin:scheduling_appointment_change",
                args=[_appointment(self.case, self.when, campus=InPersonCampus.GURO).pk],
            )
        )
        add_html = add_page.content.decode()
        change_html = change_page.content.decode()
        self.assertNotIn("id_in_person_floor_label", add_html)
        self.assertIn("appointment-add-defaults-script", add_html)
        self.assertIn("admin_appointment_add.js", add_html)
        self.assertLess(
            change_html.index("id_in_person_campus"),
            change_html.index("id_in_person_floor_label"),
        )
        self.assertIn("기본값(별도 지정 없음)", change_html)
        self.assertIn(">1층<", change_html)
        self.assertIn(">B1<", change_html)
