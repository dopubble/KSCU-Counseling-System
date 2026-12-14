"""대면 예약의 화면 표시명. 장소값과 정원 계산은 바꾸지 않는다."""

import importlib
from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.db import connection, migrations
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase, override_settings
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
        events = build_calendar_events(
            start=appointment.scheduled_at - timedelta(days=1),
            end=appointment.scheduled_at + timedelta(days=1),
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

    def test_display_name_changes_only_that_appointment(self):
        first = _appointment(self.case, self.when, campus=InPersonCampus.GURO, session_number=1)
        second = _appointment(
            self.case,
            self.when + timedelta(days=1),
            campus=InPersonCampus.GURO,
            session_number=2,
        )
        response = self._change(first, campus=InPersonCampus.GURO, floor="구로 1층")
        self.assertEqual(response.status_code, 302, response.content[:500])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(first.in_person_floor_label, "구로 1층")
        self.assertEqual(second.in_person_floor_label, "")
        self.assertEqual(second.in_person_campus, InPersonCampus.GURO)

        cards = {card.session_number: card for card in build_case_session_cards(self.case)}
        self.assertEqual(cards[1].in_person_location_label, "대면(구로 1층)")
        self.assertEqual(cards[2].in_person_location_label, "구로캠퍼스")
        event = self._event(first)
        self.assertEqual(event["title"], f"{self.client_user.name}(1회차/구로 1층)")
        self.assertEqual(event["extendedProps"]["location_label"], "구로캠퍼스")
        self.assertEqual(event["extendedProps"]["counseling_method_detail_label"], "대면(구로 1층)")

        renamed = self._change(first, campus=InPersonCampus.GURO, floor="  구로\nB1  ")
        self.assertEqual(renamed.status_code, 302, renamed.content[:500])
        first.refresh_from_db()
        event = self._event(first)
        cards = {card.session_number: card for card in build_case_session_cards(self.case)}
        self.assertEqual(first.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(first.in_person_floor_label, "구로 B1")
        self.assertEqual(cards[1].in_person_location_label, "대면(구로 B1)")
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

    def test_display_name_can_differ_from_the_real_campus(self):
        jongno = _appointment(self.case, self.when, campus=InPersonCampus.JONGNO)
        saved = self._change(jongno, campus=InPersonCampus.JONGNO, floor="구로 B1")
        self.assertEqual(saved.status_code, 302, saved.content[:500])
        jongno.refresh_from_db()
        card = build_case_session_cards(self.case)[0]
        event = self._event(jongno)
        self.assertEqual(jongno.in_person_campus, InPersonCampus.JONGNO)
        self.assertEqual(jongno.in_person_floor_label, "구로 B1")
        self.assertEqual(card.in_person_location_label, "대면(구로 B1)")
        self.assertEqual(event["title"], f"{self.client_user.name}(1회차/구로 B1)")
        self.assertEqual(event["extendedProps"]["counseling_method_detail_label"], "대면(구로 B1)")

        guro_case = _case(_user("구로내담"), _user("구로상담", role=UserRole.COUNSELOR), "GURO")
        guro = _appointment(guro_case, self.when + timedelta(days=2), campus=InPersonCampus.GURO)
        saved = self._change(guro, campus=InPersonCampus.GURO, floor="종로")
        self.assertEqual(saved.status_code, 302, saved.content[:500])
        guro.refresh_from_db()
        guro_card = build_case_session_cards(guro_case)[0]
        guro_event = self._event(guro)
        self.assertEqual(guro.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(guro.in_person_floor_label, "종로")
        self.assertEqual(guro_card.in_person_location_label, "대면(종로)")
        self.assertEqual(guro_event["title"], f"{guro.client.name}(1회차/종로)")
        self.assertEqual(guro_event["extendedProps"]["location_label"], "구로캠퍼스")
        self.assertEqual(guro_event["extendedProps"]["counseling_method_detail_label"], "대면(종로)")

        moved = self._change(guro, campus=InPersonCampus.JONGNO, floor="종로")
        self.assertEqual(moved.status_code, 302, moved.content[:500])
        guro.refresh_from_db()
        self.assertEqual(guro.in_person_campus, InPersonCampus.JONGNO)
        self.assertEqual(guro.in_person_floor_label, "종로")
        self.assertEqual(guro.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(len(mail.outbox), 0)

    def test_display_name_saves_when_the_other_campus_has_no_seats(self):
        filler = _appointment(
            _case(_user("만석내담"), _user("만석상담", role=UserRole.COUNSELOR), "FULL"),
            self.when,
            campus=InPersonCampus.GURO,
        )
        jongno = _appointment(self.case, self.when, campus=InPersonCampus.JONGNO)
        before_guro = count_overlapping_confirmed_in_person(
            scheduled_at=self.when,
            duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            campus=InPersonCampus.GURO,
        )
        before_jongno = count_overlapping_confirmed_in_person(
            scheduled_at=self.when,
            duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            campus=InPersonCampus.JONGNO,
        )
        self.assertEqual(before_guro, 1)
        with (
            patch("apps.scheduling.admin.ensure_in_person_room_capacity") as capacity,
            patch("apps.scheduling.admin.confirm_appointment_with_zoom") as zoom,
        ):
            saved = self._change(jongno, campus=InPersonCampus.JONGNO, floor="구로 B1")
        self.assertEqual(saved.status_code, 302, saved.content[:500])
        capacity.assert_not_called()
        zoom.assert_not_called()
        jongno.refresh_from_db()
        filler.refresh_from_db()
        self.assertEqual(jongno.in_person_campus, InPersonCampus.JONGNO)
        self.assertEqual(jongno.in_person_floor_label, "구로 B1")
        self.assertEqual(jongno.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(jongno.scheduled_at, self.when)
        self.assertEqual(jongno.counselor_id, self.counselor.pk)
        self.assertEqual(jongno.client_id, self.client_user.pk)
        self.assertEqual(jongno.session_number, 1)
        self.assertEqual(filler.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(
            count_overlapping_confirmed_in_person(
                scheduled_at=self.when,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
                campus=InPersonCampus.GURO,
            ),
            before_guro,
        )
        self.assertEqual(
            count_overlapping_confirmed_in_person(
                scheduled_at=self.when,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
                campus=InPersonCampus.JONGNO,
            ),
            before_jongno,
        )
        self.assertFalse(ZoomMeeting.objects.filter(appointment=jongno).exists())
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(
            build_case_session_cards(self.case)[0].in_person_location_label,
            "대면(구로 B1)",
        )

        blocked = self.http.post(
            reverse("admin:scheduling_appointment_change", args=[jongno.pk]),
            _post_data(jongno, campus=InPersonCampus.GURO, floor="구로 B1"),
            follow=True,
        )
        self.assertContains(blocked, "대면 상담실 정원이 부족")
        jongno.refresh_from_db()
        self.assertEqual(jongno.in_person_campus, InPersonCampus.JONGNO)
        self.assertEqual(jongno.in_person_floor_label, "구로 B1")

    def test_legacy_codes_display_as_text_and_are_not_rewritten(self):
        guro = _appointment(
            self.case,
            self.when,
            campus=InPersonCampus.GURO,
            floor=InPersonFloorLabel.FLOOR_1,
        )
        jongno_case = _case(_user("코드내담"), _user("코드상담", role=UserRole.COUNSELOR), "CODE")
        jongno = _appointment(
            jongno_case,
            self.when + timedelta(days=1),
            campus=InPersonCampus.JONGNO,
            floor=InPersonFloorLabel.B1,
        )
        guro_card = build_case_session_cards(self.case)[0]
        jongno_card = build_case_session_cards(jongno_case)[0]
        guro_event = self._event(guro)
        jongno_event = self._event(jongno)
        self.assertEqual(guro.in_person_floor_label, InPersonFloorLabel.FLOOR_1)
        self.assertEqual(jongno.in_person_floor_label, InPersonFloorLabel.B1)
        self.assertEqual(guro_card.in_person_location_label, "대면(구로 1층)")
        self.assertEqual(jongno_card.in_person_location_label, "대면(구로 B1)")
        self.assertEqual(guro_event["title"], f"{self.client_user.name}(1회차/구로 1층)")
        self.assertEqual(guro_event["extendedProps"]["counseling_method_detail_label"], "대면(구로 1층)")
        self.assertEqual(jongno_event["title"], f"{jongno.client.name}(1회차/구로 B1)")
        self.assertEqual(jongno_event["extendedProps"]["counseling_method_detail_label"], "대면(구로 B1)")

        page = self.http.get(reverse("admin:scheduling_appointment_change", args=[guro.pk]))
        html = page.content.decode()
        self.assertIn('value="구로 1층"', html)
        self.assertNotIn('value="FLOOR_1"', html)
        guro.refresh_from_db()
        self.assertEqual(guro.in_person_floor_label, InPersonFloorLabel.FLOOR_1)

    def test_remote_booking_ignores_and_clears_the_display_name(self):
        remote_case = _case(
            _user("원격내담"),
            self.counselor,
            "REMOTE",
            method=CounselingMethod.REMOTE,
        )
        visible = _appointment(
            remote_case,
            self.when + timedelta(hours=3),
            campus=InPersonCampus.GURO,
            floor=InPersonFloorLabel.B1,
            status=AppointmentStatus.CONFIRMED,
        )
        self.assertEqual(build_case_session_cards(remote_case)[0].in_person_location_label, "")
        event = self._event(visible)
        self.assertNotIn("구로 B1", event["title"])
        self.assertNotIn("counseling_method_detail_label", event["extendedProps"])

        pending = _appointment(
            remote_case,
            self.when + timedelta(hours=5),
            campus=InPersonCampus.GURO,
            floor="구로 103호",
            status=AppointmentStatus.PENDING,
            session_number=2,
        )
        with patch("apps.scheduling.admin.confirm_appointment_with_zoom") as zoom:
            cleared = self._change(pending, campus=InPersonCampus.GURO, floor="구로 B1")
        self.assertEqual(cleared.status_code, 302, cleared.content[:500])
        zoom.assert_not_called()
        pending.refresh_from_db()
        visible.refresh_from_db()
        self.assertEqual(pending.in_person_floor_label, "")
        self.assertEqual(pending.status, AppointmentStatus.PENDING)
        self.assertEqual(visible.in_person_floor_label, InPersonFloorLabel.B1)
        self.assertFalse(ZoomMeeting.objects.filter(appointment=pending).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_display_name_longer_than_twenty_characters_is_rejected(self):
        appointment = _appointment(self.case, self.when, campus=InPersonCampus.JONGNO)
        response = self._change(appointment, campus=InPersonCampus.JONGNO, floor="가" * 21)
        self.assertEqual(response.status_code, 200)
        appointment.refresh_from_db()
        self.assertEqual(appointment.in_person_floor_label, "")
        self.assertEqual(appointment.in_person_campus, InPersonCampus.JONGNO)

    def test_screen_templates_escape_the_display_name(self):
        appointment = _appointment(
            self.case,
            self.when,
            campus=InPersonCampus.JONGNO,
            floor="<b>구로</b>",
        )
        card = build_case_session_cards(self.case)[0]
        request = RequestFactory().get("/sessions/")
        client_html = render_to_string(
            "client/partials/session_card.html",
            {"session": card, "case": self.case, "request": request},
        )
        counselor_html = render_to_string(
            "counselor/partials/session_card.html",
            {"session": card, "case": self.case, "request": request},
        )
        for html in (client_html, counselor_html):
            self.assertIn("대면(&lt;b&gt;구로&lt;/b&gt;)", html)
            self.assertNotIn("<b>구로</b>", html)
        appointment.refresh_from_db()
        self.assertEqual(appointment.in_person_campus, InPersonCampus.JONGNO)

    def test_place_display_migration_does_not_rewrite_rows(self):
        migration = importlib.import_module(
            "apps.scheduling.migrations.0016_appointment_place_display_name"
        ).Migration
        self.assertEqual(
            migration.dependencies,
            [("scheduling", "0015_appointment_in_person_floor_label")],
        )
        self.assertEqual(len(migration.operations), 1)
        operation = migration.operations[0]
        self.assertIsInstance(operation, migrations.AlterField)
        self.assertEqual(operation.name, "in_person_floor_label")
        self.assertEqual(operation.field.max_length, 20)
        self.assertEqual(operation.field.verbose_name, "상담 장소 표시명")
        self.assertFalse(operation.field.choices)
        self.assertFalse(any(isinstance(item, migrations.RunPython) for item in migration.operations))
        previous = importlib.import_module(
            "apps.scheduling.migrations.0015_appointment_in_person_floor_label"
        ).Migration.operations[0].field
        old_field = previous.clone()
        new_field = operation.field.clone()
        old_field.set_attributes_from_name("in_person_floor_label")
        new_field.set_attributes_from_name("in_person_floor_label")
        editor = connection.schema_editor(atomic=False)
        self.assertFalse(editor._field_should_be_altered(old_field, new_field))

    def test_add_page_hides_the_floor_field_and_keeps_autofill(self):
        appointment = _appointment(self.case, self.when, campus=InPersonCampus.JONGNO)
        add_page = self.http.get(reverse("admin:scheduling_appointment_add"))
        change_page = self.http.get(
            reverse("admin:scheduling_appointment_change", args=[appointment.pk])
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
        self.assertIn("상담 장소 표시명", change_html)
        self.assertIn(
            "화면에 표시되는 상담 장소만 변경됩니다. 실제 예약 장소 및 예약 가능 여석에는 영향을 주지 않습니다. 미입력 시 기존 상담 장소가 표시됩니다.",
            change_html,
        )
        field_at = change_html.index('name="in_person_floor_label"')
        field_html = change_html[field_at - 40 : field_at + 80]
        self.assertIn("<input", field_html)
        self.assertNotIn("<select", field_html)
        self.assertNotIn("기본값(별도 지정 없음)", change_html)
