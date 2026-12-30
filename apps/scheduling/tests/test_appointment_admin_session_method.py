"""Django Admin 예약 추가가 회기별 상담방식을 저장·확정에 쓰는지 확인한다."""

from datetime import timedelta
from unittest.mock import patch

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
from apps.counseling.services import set_session_remote_method_exception
from apps.scheduling.constants import DEFAULT_APPOINTMENT_DURATION_MINUTES
from apps.scheduling.models import Appointment, AppointmentStatus, InPersonCampus
from apps.scheduling.zoom_capacity import REMOTE_ZOOM_CAPACITY_FULL_MESSAGE
from apps.sessions_app.models import ZoomMeeting


def _user(name, *, role=UserRole.CLIENT, superuser=False):
    User = get_user_model()
    if superuser:
        return User.objects.create_superuser(
            email=f"{name}@admin-session-method.example.com",
            password="pass12345",
            name=name,
        )
    user = User.objects.create_user(
        email=f"{name}@admin-session-method.example.com",
        password="pass12345",
        name=name,
        role=role,
        status=UserStatus.ACTIVE,
    )
    if role == UserRole.COUNSELOR:
        CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
    return user


def _case(client, counselor, label, *, method=CounselingMethod.IN_PERSON, campus="GURO"):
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
        case_number=f"ADM-{label}",
        status=CaseStatus.ACTIVE,
        counseling_method=method,
        total_sessions=4,
        default_in_person_campus="" if method == CounselingMethod.REMOTE else campus,
    )


@override_settings(ZOOM_LICENSED_USERS="host1@example.com,host2@example.com")
class AppointmentAdminSessionMethodAddTests(TestCase):
    def setUp(self):
        self.admin_user = _user("관리자", superuser=True)
        self.http = Client()
        self.http.force_login(self.admin_user)
        self.add_url = reverse("admin:scheduling_appointment_add")
        self.defaults_url = reverse("admin:scheduling_appointment_case_booking_defaults")
        self.counselor = _user("상담사", role=UserRole.COUNSELOR)
        self.client_user = _user("내담자")
        self.case = _case(self.client_user, self.counselor, "MIX")
        self.when = timezone.localtime(timezone.now() + timedelta(days=18)).replace(
            hour=15, minute=0, second=0, microsecond=0
        )

    def _post(self, case, client, counselor, *, session_number, status, method=None, campus="GURO"):
        data = {
            "case": str(case.pk),
            "client": str(client.pk),
            "counselor": str(counselor.pk),
            "scheduled_at_0": self.when.date().isoformat(),
            "scheduled_at_1": self.when.strftime("%H:%M:%S"),
            "duration_minutes": DEFAULT_APPOINTMENT_DURATION_MINUTES,
            "status": status,
            "session_number": str(session_number),
            "request_message": "",
            "cancel_reason": "",
            "in_person_campus": campus,
        }
        if method is not None:
            data["counseling_method"] = method
        return self.http.post(self.add_url, data)

    def _fake_zoom(self):
        return patch.multiple(
            "apps.scheduling.services",
            create_zoom_meeting=lambda *args, **kwargs: {
                "id": "321",
                "join_url": "https://zoom.us/j/321",
                "start_url": "",
                "password": "",
            },
            get_zoom_meeting=lambda *args, **kwargs: {
                "id": "321",
                "join_url": "https://zoom.us/j/321",
                "start_url": "",
                "password": "",
            },
            update_zoom_meeting_participant_settings=lambda *args, **kwargs: None,
        )

    def test_blank_method_on_remote_exception_session_stores_remote_and_creates_zoom(self):
        set_session_remote_method_exception(self.case, 2)
        with self._fake_zoom():
            response = self._post(
                self.case,
                self.client_user,
                self.counselor,
                session_number=2,
                status=AppointmentStatus.CONFIRMED,
            )
        self.assertEqual(response.status_code, 302, response.content[:800])
        saved = Appointment.objects.get(case=self.case, session_number=2)
        self.assertEqual(saved.counseling_method, CounselingMethod.REMOTE)
        self.assertEqual(saved.status, AppointmentStatus.CONFIRMED)
        self.assertTrue(ZoomMeeting.objects.filter(appointment=saved).exists())

    def test_typed_korean_remote_label_still_stores_remote_exception_method(self):
        set_session_remote_method_exception(self.case, 2)
        with self._fake_zoom():
            response = self._post(
                self.case,
                self.client_user,
                self.counselor,
                session_number=2,
                status=AppointmentStatus.CONFIRMED,
                method="비대면",
            )
        self.assertEqual(response.status_code, 302, response.content[:800])
        saved = Appointment.objects.get(case=self.case, session_number=2)
        self.assertEqual(saved.counseling_method, CounselingMethod.REMOTE)
        self.assertTrue(ZoomMeeting.objects.filter(appointment=saved).exists())

    def test_ordinary_in_person_add_keeps_blank_method(self):
        response = self._post(
            self.case,
            self.client_user,
            self.counselor,
            session_number=1,
            status=AppointmentStatus.PENDING,
        )
        self.assertEqual(response.status_code, 302, response.content[:800])
        saved = Appointment.objects.get(case=self.case, session_number=1)
        self.assertEqual(saved.counseling_method, "")
        self.assertEqual(saved.in_person_campus, InPersonCampus.GURO)
        self.assertFalse(ZoomMeeting.objects.filter(appointment=saved).exists())

    def test_ordinary_remote_confirmed_add_still_creates_zoom(self):
        remote_client = _user("비대면내담")
        remote_case = _case(
            remote_client,
            self.counselor,
            "REMOTE",
            method=CounselingMethod.REMOTE,
        )
        with self._fake_zoom():
            response = self._post(
                remote_case,
                remote_client,
                self.counselor,
                session_number=1,
                status=AppointmentStatus.CONFIRMED,
                campus="",
            )
        self.assertEqual(response.status_code, 302, response.content[:800])
        saved = Appointment.objects.get(case=remote_case)
        self.assertEqual(saved.counseling_method, "")
        self.assertEqual(saved.status, AppointmentStatus.CONFIRMED)
        self.assertTrue(ZoomMeeting.objects.filter(appointment=saved).exists())

    def test_defaults_include_session_remote_method(self):
        set_session_remote_method_exception(self.case, 2)
        payload = self.http.get(
            self.defaults_url,
            {"case": str(self.case.pk), "session_number": "2"},
        ).json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["counseling_method"], CounselingMethod.REMOTE)
        ordinary = self.http.get(
            self.defaults_url,
            {"case": str(self.case.pk), "session_number": "1"},
        ).json()
        self.assertEqual(ordinary["counseling_method"], "")
        self.assertEqual(
            SessionCampusException.objects.get(case=self.case, session_number=2).counseling_method,
            CounselingMethod.REMOTE,
        )

    def test_posted_remote_code_on_exception_session_still_creates_zoom(self):
        set_session_remote_method_exception(self.case, 2)
        with self._fake_zoom():
            response = self._post(
                self.case,
                self.client_user,
                self.counselor,
                session_number=2,
                status=AppointmentStatus.CONFIRMED,
                method=CounselingMethod.REMOTE,
            )
        self.assertEqual(response.status_code, 302, response.content[:800])
        saved = Appointment.objects.get(case=self.case, session_number=2)
        self.assertEqual(saved.counseling_method, CounselingMethod.REMOTE)
        self.assertTrue(ZoomMeeting.objects.filter(appointment=saved).exists())

    def test_remote_exception_confirm_uses_remote_capacity_not_guro_rooms(self):
        set_session_remote_method_exception(self.case, 2)
        guro_client = _user("구로내담")
        guro_counselor = _user("구로상담", role=UserRole.COUNSELOR)
        guro_case = _case(guro_client, guro_counselor, "GUROFULL")
        Appointment.objects.create(
            case=guro_case,
            counselor=guro_counselor,
            client=guro_client,
            scheduled_at=self.when,
            duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
            status=AppointmentStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            session_number=1,
            in_person_campus=InPersonCampus.GURO,
        )
        with self._fake_zoom():
            response = self._post(
                self.case,
                self.client_user,
                self.counselor,
                session_number=2,
                status=AppointmentStatus.CONFIRMED,
                method="비대면",
            )
        self.assertEqual(response.status_code, 302, response.content[:800])
        saved = Appointment.objects.get(case=self.case, session_number=2)
        self.assertEqual(saved.counseling_method, CounselingMethod.REMOTE)
        self.assertTrue(ZoomMeeting.objects.filter(appointment=saved).exists())

    def test_remote_exception_confirm_blocked_when_remote_capacity_full(self):
        set_session_remote_method_exception(self.case, 2)
        for index in (1, 2):
            other_client = _user(f"만석내담{index}")
            other_counselor = _user(f"만석상담{index}", role=UserRole.COUNSELOR)
            other_case = _case(
                other_client,
                other_counselor,
                f"FULL{index}",
                method=CounselingMethod.REMOTE,
            )
            Appointment.objects.create(
                case=other_case,
                counselor=other_counselor,
                client=other_client,
                scheduled_at=self.when,
                duration_minutes=DEFAULT_APPOINTMENT_DURATION_MINUTES,
                status=AppointmentStatus.CONFIRMED,
                confirmed_at=timezone.now(),
                session_number=1,
            )
        with self._fake_zoom():
            response = self.http.post(
                self.add_url,
                {
                    "case": str(self.case.pk),
                    "client": str(self.client_user.pk),
                    "counselor": str(self.counselor.pk),
                    "scheduled_at_0": self.when.date().isoformat(),
                    "scheduled_at_1": self.when.strftime("%H:%M:%S"),
                    "duration_minutes": DEFAULT_APPOINTMENT_DURATION_MINUTES,
                    "status": AppointmentStatus.CONFIRMED,
                    "session_number": "2",
                    "request_message": "",
                    "cancel_reason": "",
                    "in_person_campus": "GURO",
                },
                follow=True,
            )
        self.assertNotEqual(response.status_code, 500)
        self.assertFalse(Appointment.objects.filter(case=self.case, session_number=2).exists())
        self.assertContains(response, REMOTE_ZOOM_CAPACITY_FULL_MESSAGE)
