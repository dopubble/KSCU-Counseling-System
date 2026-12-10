"""예약 추가 화면의 사례 기본값 조회. 저장 경로는 기존 관리자 폼을 유지한다."""

import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CounselorProfile, UserRole, UserStatus
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CaseStatus,
    CounselingApplication,
    CounselingMethod,
    SessionCampusException,
)
from apps.scheduling.constants import (
    DEFAULT_APPOINTMENT_DURATION_MINUTES,
    IN_PERSON_CAMPUS_GURO,
    IN_PERSON_CAMPUS_JONGNO,
)
from apps.scheduling.in_person_room_capacity import campus_for_new_in_person_booking
from apps.scheduling.models import Appointment, AppointmentStatus, InPersonCampus


def _user(name, *, role=UserRole.CLIENT, staff=False, superuser=False):
    User = get_user_model()
    if superuser:
        return User.objects.create_superuser(
            email=f"{name}@admin-add.example.com",
            password="pass12345",
            name=name,
        )
    user = User.objects.create_user(
        email=f"{name}@admin-add.example.com",
        password="pass12345",
        name=name,
        role=role,
        status=UserStatus.ACTIVE,
        is_staff=staff,
    )
    if role == UserRole.COUNSELOR:
        CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
    return user


def _case(client, counselor, label, *, method=CounselingMethod.IN_PERSON, campus=""):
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
        case_number=f"ADD-{label}",
        status=CaseStatus.ACTIVE,
        counseling_method=method,
        default_in_person_campus=campus,
    )


def _post_data(case, client, counselor, when, *, campus, status, session_number="1"):
    return {
        "case": str(case.pk),
        "client": str(client.pk),
        "counselor": str(counselor.pk),
        "scheduled_at_0": when.date().isoformat(),
        "scheduled_at_1": when.strftime("%H:%M:%S"),
        "duration_minutes": DEFAULT_APPOINTMENT_DURATION_MINUTES,
        "status": status,
        "session_number": session_number,
        "request_message": "",
        "cancel_reason": "",
        "in_person_campus": campus,
    }


@override_settings(ZOOM_LICENSED_USERS="host1@example.com,host2@example.com")
class AppointmentAdminAddDefaultsTests(TestCase):
    def setUp(self):
        self.admin_user = _user("관리자", superuser=True)
        self.http = Client()
        self.http.force_login(self.admin_user)
        self.defaults_url = reverse("admin:scheduling_appointment_case_booking_defaults")
        self.add_url = reverse("admin:scheduling_appointment_add")
        self.when = timezone.localtime(timezone.now() + timedelta(days=21)).replace(
            hour=10, minute=0, second=0, microsecond=0
        )

    def _input_tag(self, html, field_id):
        match = re.search(rf"<input\b[^>]*\bid=\"{field_id}\"[^>]*>", html)
        self.assertIsNotNone(match, field_id)
        return match.group(0)

    def test_add_page_keeps_fields_editable_and_loads_add_script_only(self):
        client_user = _user("추가내담")
        counselor = _user("추가상담", role=UserRole.COUNSELOR)
        case = _case(client_user, counselor, "PAGE", campus=IN_PERSON_CAMPUS_GURO)
        appointment = Appointment.objects.create(
            case=case,
            counselor=counselor,
            client=client_user,
            scheduled_at=self.when,
            duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            status=AppointmentStatus.PENDING,
            session_number=1,
            in_person_campus=InPersonCampus.GURO,
        )

        add_page = self.http.get(self.add_url)
        change_page = self.http.get(
            reverse("admin:scheduling_appointment_change", args=[appointment.pk])
        )
        self.assertEqual(add_page.status_code, 200)
        self.assertEqual(change_page.status_code, 200)
        add_html = add_page.content.decode()
        change_html = change_page.content.decode()

        self.assertIn("appointment-add-defaults-script", add_html)
        self.assertIn("admin_appointment_add.js", add_html)
        self.assertIn('data-page="add"', add_html)
        self.assertIn(self.defaults_url, add_html)
        self.assertRegex(add_html, r'value="JONGNO"[^>]*selected')
        for field_id in ("id_case", "id_counselor", "id_client"):
            tag = self._input_tag(add_html, field_id)
            self.assertNotIn("readonly", tag)
            self.assertNotIn("disabled", tag)
        self.assertNotRegex(
            add_html,
            r"<select\b[^>]*\bid=\"id_in_person_campus\"[^>]*\bdisabled\b",
        )

        self.assertNotIn("appointment-add-defaults-script", change_html)
        self.assertNotIn("admin_appointment_add.js", change_html)
        self.assertNotIn(self.defaults_url, change_html)
        self.assertIn(str(counselor.pk), self._input_tag(change_html, "id_counselor"))
        self.assertIn(str(client_user.pk), self._input_tag(change_html, "id_client"))
        self.assertRegex(change_html, r'value="GURO"[^>]*selected')

    def test_defaults_follow_case_session_and_existing_campus_rules(self):
        jongno_client = _user("종로내담")
        guro_client = _user("구로내담")
        remote_client = _user("비대면내담")
        blank_client = _user("미지정내담")
        unassigned_client = _user("미배정내담")
        counselor = _user("배정상담", role=UserRole.COUNSELOR)
        jongno = _case(
            jongno_client, counselor, "JONGNO", campus=IN_PERSON_CAMPUS_JONGNO
        )
        guro = _case(guro_client, counselor, "GURO", campus=IN_PERSON_CAMPUS_GURO)
        SessionCampusException.objects.create(
            case=guro,
            session_number=4,
            in_person_campus=InPersonCampus.JONGNO,
        )
        remote = _case(
            remote_client,
            counselor,
            "REMOTE",
            method=CounselingMethod.REMOTE,
            campus=IN_PERSON_CAMPUS_GURO,
        )
        blank = _case(blank_client, counselor, "BLANK", campus="")
        unassigned = _case(unassigned_client, None, "NONE", campus=IN_PERSON_CAMPUS_GURO)

        jongno_payload = self.http.get(self.defaults_url, {"case": str(jongno.pk)}).json()
        guro_payload = self.http.get(
            self.defaults_url,
            {"case": str(guro.pk), "session_number": "2"},
        ).json()
        exception_payload = self.http.get(
            self.defaults_url,
            {"case": str(guro.pk), "session_number": "4"},
        ).json()
        remote_payload = self.http.get(self.defaults_url, {"case": str(remote.pk)}).json()
        blank_payload = self.http.get(self.defaults_url, {"case": str(blank.pk)}).json()
        unassigned_payload = self.http.get(
            self.defaults_url, {"case": str(unassigned.pk)}
        ).json()

        self.assertEqual(jongno_payload["counselor_id"], str(counselor.pk))
        self.assertEqual(jongno_payload["client_id"], str(jongno_client.pk))
        self.assertEqual(jongno_payload["in_person_campus"], InPersonCampus.JONGNO)
        self.assertEqual(
            jongno_payload["in_person_campus"],
            campus_for_new_in_person_booking(jongno, None),
        )
        self.assertEqual(guro_payload["in_person_campus"], InPersonCampus.GURO)
        self.assertEqual(guro_payload["client_id"], str(guro_client.pk))
        self.assertEqual(
            exception_payload["in_person_campus"],
            campus_for_new_in_person_booking(guro, "4"),
        )
        self.assertEqual(exception_payload["in_person_campus"], InPersonCampus.JONGNO)
        self.assertEqual(remote_payload["in_person_campus"], InPersonCampus.JONGNO)
        self.assertEqual(remote_payload["counselor_id"], str(counselor.pk))
        self.assertEqual(blank_payload["in_person_campus"], InPersonCampus.JONGNO)
        self.assertEqual(unassigned_payload["counselor_id"], "")
        self.assertEqual(unassigned_payload["counselor_label"], "")
        self.assertEqual(unassigned_payload["client_id"], str(unassigned_client.pk))
        self.assertEqual(unassigned_payload["in_person_campus"], InPersonCampus.GURO)
        self.assertIn("no-store", self.http.get(self.defaults_url)["Cache-Control"])
        self.assertEqual(Appointment.objects.count(), 0)
        guro.refresh_from_db()
        self.assertEqual(guro.default_in_person_campus, IN_PERSON_CAMPUS_GURO)

    def test_defaults_require_appointment_add_permission(self):
        client_user = _user("권한내담")
        counselor = _user("권한상담", role=UserRole.COUNSELOR)
        case = _case(client_user, counselor, "PERM", campus=IN_PERSON_CAMPUS_GURO)
        params = {"case": str(case.pk)}

        anonymous = Client()
        self.assertEqual(anonymous.get(self.defaults_url, params).status_code, 302)

        counselor_http = Client()
        counselor_http.force_login(counselor)
        self.assertEqual(counselor_http.get(self.defaults_url, params).status_code, 302)

        staff = _user("직원", role=UserRole.ADMIN, staff=True)
        staff_http = Client()
        staff_http.force_login(staff)
        denied = staff_http.get(self.defaults_url, params)
        self.assertEqual(denied.status_code, 403)

        missing = self.http.get(self.defaults_url)
        self.assertEqual(missing.status_code, 400)
        unknown = self.http.get(self.defaults_url, {"case": "not-a-uuid"})
        self.assertEqual(unknown.status_code, 404)
        posted = self.http.post(self.defaults_url, {"case": str(case.pk)})
        self.assertEqual(posted.status_code, 405)
        self.assertEqual(Appointment.objects.count(), 0)

    def test_add_form_saves_posted_people_and_campus_without_overwriting(self):
        case_client = _user("저장내담")
        other_client = _user("다른내담")
        case_counselor = _user("저장상담", role=UserRole.COUNSELOR)
        other_counselor = _user("다른상담", role=UserRole.COUNSELOR)
        case = _case(
            case_client, case_counselor, "SAVE", campus=IN_PERSON_CAMPUS_GURO
        )

        response = self.http.post(
            self.add_url,
            _post_data(
                case,
                other_client,
                other_counselor,
                self.when,
                campus=InPersonCampus.JONGNO,
                status=AppointmentStatus.PENDING,
            ),
        )
        self.assertEqual(response.status_code, 302, response.content[:500])
        saved = Appointment.objects.get(case=case)
        self.assertEqual(saved.counselor_id, other_counselor.pk)
        self.assertEqual(saved.client_id, other_client.pk)
        self.assertEqual(saved.in_person_campus, InPersonCampus.JONGNO)
        self.assertEqual(saved.status, AppointmentStatus.PENDING)

    def test_unassigned_case_can_still_be_saved_with_a_chosen_counselor(self):
        client_user = _user("수동내담")
        counselor = _user("수동상담", role=UserRole.COUNSELOR)
        case = _case(client_user, None, "OPEN", campus=IN_PERSON_CAMPUS_GURO)

        response = self.http.post(
            self.add_url,
            _post_data(
                case,
                client_user,
                counselor,
                self.when,
                campus=InPersonCampus.GURO,
                status=AppointmentStatus.PENDING,
            ),
        )
        self.assertEqual(response.status_code, 302, response.content[:500])
        saved = Appointment.objects.get(case=case)
        self.assertEqual(saved.counselor_id, counselor.pk)
        self.assertEqual(saved.client_id, client_user.pk)
        self.assertEqual(saved.in_person_campus, InPersonCampus.GURO)

    def test_posted_campus_is_stored_for_jongno_and_guro_cases(self):
        jongno_client = _user("종로저장내담")
        guro_client = _user("구로저장내담")
        counselor = _user("장소상담", role=UserRole.COUNSELOR)
        jongno = _case(
            jongno_client, counselor, "SAVE-J", campus=IN_PERSON_CAMPUS_JONGNO
        )
        guro = _case(guro_client, counselor, "SAVE-G", campus=IN_PERSON_CAMPUS_GURO)
        later = self.when + timedelta(hours=3)

        jongno_response = self.http.post(
            self.add_url,
            _post_data(
                jongno,
                jongno_client,
                counselor,
                self.when,
                campus=InPersonCampus.JONGNO,
                status=AppointmentStatus.PENDING,
            ),
        )
        guro_response = self.http.post(
            self.add_url,
            _post_data(
                guro,
                guro_client,
                counselor,
                later,
                campus=InPersonCampus.GURO,
                status=AppointmentStatus.PENDING,
                session_number="2",
            ),
        )
        self.assertEqual(jongno_response.status_code, 302, jongno_response.content[:500])
        self.assertEqual(guro_response.status_code, 302, guro_response.content[:500])
        self.assertEqual(
            Appointment.objects.get(case=jongno).in_person_campus,
            InPersonCampus.JONGNO,
        )
        saved_guro = Appointment.objects.get(case=guro)
        self.assertEqual(saved_guro.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(saved_guro.session_number, 2)

    def test_change_page_save_keeps_posted_values(self):
        client_user = _user("수정내담")
        counselor = _user("수정상담", role=UserRole.COUNSELOR)
        other_counselor = _user("수정다른상담", role=UserRole.COUNSELOR)
        case = _case(client_user, counselor, "EDIT", campus=IN_PERSON_CAMPUS_JONGNO)
        appointment = Appointment.objects.create(
            case=case,
            counselor=counselor,
            client=client_user,
            scheduled_at=self.when,
            duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            status=AppointmentStatus.PENDING,
            session_number=1,
            in_person_campus=InPersonCampus.GURO,
        )
        response = self.http.post(
            reverse("admin:scheduling_appointment_change", args=[appointment.pk]),
            _post_data(
                case,
                client_user,
                other_counselor,
                self.when,
                campus=InPersonCampus.GURO,
                status=AppointmentStatus.PENDING,
            ),
        )
        self.assertEqual(response.status_code, 302, response.content[:500])
        appointment.refresh_from_db()
        self.assertEqual(appointment.counselor_id, other_counselor.pk)
        self.assertEqual(appointment.client_id, client_user.pk)
        self.assertEqual(appointment.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(case.counselor_id, counselor.pk)

    def test_confirmed_guro_add_still_uses_room_capacity(self):
        first_client = _user("정원내담1")
        second_client = _user("정원내담2")
        first_counselor = _user("정원상담1", role=UserRole.COUNSELOR)
        second_counselor = _user("정원상담2", role=UserRole.COUNSELOR)
        first_case = _case(
            first_client, first_counselor, "ROOM1", campus=IN_PERSON_CAMPUS_GURO
        )
        second_case = _case(
            second_client, second_counselor, "ROOM2", campus=IN_PERSON_CAMPUS_GURO
        )
        first = self.http.post(
            self.add_url,
            _post_data(
                first_case,
                first_client,
                first_counselor,
                self.when,
                campus=InPersonCampus.GURO,
                status=AppointmentStatus.CONFIRMED,
            ),
        )
        self.assertEqual(first.status_code, 302, first.content[:800])
        self.assertEqual(
            Appointment.objects.get(case=first_case).in_person_campus,
            InPersonCampus.GURO,
        )

        second = self.http.post(
            self.add_url,
            _post_data(
                second_case,
                second_client,
                second_counselor,
                self.when,
                campus=InPersonCampus.GURO,
                status=AppointmentStatus.CONFIRMED,
            ),
            follow=True,
        )
        self.assertNotEqual(second.status_code, 500)
        self.assertFalse(Appointment.objects.filter(case=second_case).exists())
        self.assertContains(second, "대면 상담실 정원이 부족")
