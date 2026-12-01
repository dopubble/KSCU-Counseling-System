import importlib
from datetime import timedelta

from django.apps import apps
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CounselorProfile, User, UserRole, UserStatus
from apps.counseling.constants import APPLICATION_COUNSELING_METHOD_BOTH
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CounselingApplication,
    CounselingMethod,
    TrainingEnrollment,
    TrainingEnrollmentStatus,
)
from apps.counseling.services import assign_counselor, reassign_counselor
from apps.scheduling.constants import IN_PERSON_CAMPUS_GURO, IN_PERSON_CAMPUS_JONGNO
from apps.scheduling.models import Appointment, AppointmentStatus, InPersonCampus


class CaseDefaultCampusTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email="campus-admin@example.com",
            password="pass12345",
            name="장소관리자",
            role=UserRole.ADMIN,
            status=UserStatus.ACTIVE,
        )
        self.counselor = self._counselor("장소상담")
        self.other_counselor = self._counselor("교체상담")
        self.http = Client()
        self.http.force_login(self.admin)

    def _counselor(self, name):
        user = User.objects.create_user(
            email=f"{name}@campus.example.com",
            password="pass12345",
            name=name,
            role=UserRole.COUNSELOR,
            status=UserStatus.ACTIVE,
        )
        CounselorProfile.objects.get_or_create(user=user, defaults={"cohort": 1})
        TrainingEnrollment.objects.create(
            counselor=user,
            cohort=1,
            status=TrainingEnrollmentStatus.ACTIVE,
        )
        return user

    def _client(self, name):
        return User.objects.create_user(
            email=f"{name}@campus-client.example.com",
            password="pass12345",
            name=name,
            role=UserRole.CLIENT,
            status=UserStatus.ACTIVE,
        )

    def _application(self, name, method):
        return CounselingApplication.objects.create(
            client=self._client(name),
            counseling_types=["개인상담"],
            reason="장소 확인",
            counseling_method=method,
            status=ApplicationStatus.WAITING_MATCH,
        )

    def _match(self, application, counselor, **extra):
        url = reverse("counseling:application_detail", args=[application.pk])
        data = {
            "counselor": str(counselor.pk),
            "total_sessions": 10,
        }
        data.update(extra)
        return self.http.post(url, data)

    def test_new_jongno_match_is_saved(self):
        application = self._application("종로내담", CounselingMethod.IN_PERSON)
        page = self.http.get(reverse("counseling:application_detail", args=[application.pk]))
        self.assertContains(page, "기본 상담 장소")
        self.assertContains(page, "종로캠퍼스")
        self.assertContains(page, "구로캠퍼스")
        self.assertNotContains(page, 'value="JONGNO" checked')

        missing = self._match(application, self.counselor)
        self.assertEqual(missing.status_code, 200)
        self.assertContains(missing, "기본 상담 장소를 선택해 주세요.")
        self.assertFalse(Case.objects.filter(application=application).exists())

        saved = self._match(
            application,
            self.counselor,
            default_in_person_campus=IN_PERSON_CAMPUS_JONGNO,
        )
        self.assertEqual(saved.status_code, 302)
        case = Case.objects.get(application=application)
        self.assertEqual(case.counseling_method, CounselingMethod.IN_PERSON)
        self.assertEqual(case.default_in_person_campus, IN_PERSON_CAMPUS_JONGNO)

    def test_new_guro_match_is_saved(self):
        application = self._application("구로내담", CounselingMethod.IN_PERSON)
        saved = self._match(
            application,
            self.counselor,
            default_in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        self.assertEqual(saved.status_code, 302)
        case = Case.objects.get(application=application)
        self.assertEqual(case.default_in_person_campus, IN_PERSON_CAMPUS_GURO)

    def test_both_preference_shows_campus_only_for_in_person(self):
        application = self._application("모두내담", APPLICATION_COUNSELING_METHOD_BOTH)
        page = self.http.get(reverse("counseling:application_detail", args=[application.pk]))
        self.assertContains(page, "실제 상담방식")
        self.assertContains(page, "기본 상담 장소")
        self.assertContains(page, 'data-campus-follows-method="1"')

        missing = self._match(
            application,
            self.counselor,
            assigned_method=CounselingMethod.IN_PERSON,
        )
        self.assertEqual(missing.status_code, 200)
        self.assertContains(missing, "기본 상담 장소를 선택해 주세요.")
        self.assertFalse(Case.objects.filter(application=application).exists())

        saved = self._match(
            application,
            self.counselor,
            assigned_method=CounselingMethod.IN_PERSON,
            default_in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        self.assertEqual(saved.status_code, 302)
        case = Case.objects.get(application=application)
        application.refresh_from_db()
        self.assertEqual(case.counseling_method, CounselingMethod.IN_PERSON)
        self.assertEqual(case.default_in_person_campus, IN_PERSON_CAMPUS_GURO)
        self.assertEqual(application.counseling_method, APPLICATION_COUNSELING_METHOD_BOTH)

    def test_both_preference_remote_match_does_not_store_a_campus(self):
        application = self._application("모두비대면", APPLICATION_COUNSELING_METHOD_BOTH)
        saved = self._match(
            application,
            self.counselor,
            assigned_method=CounselingMethod.REMOTE,
            default_in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        self.assertEqual(saved.status_code, 302)
        case = Case.objects.get(application=application)
        self.assertEqual(case.counseling_method, CounselingMethod.REMOTE)
        self.assertEqual(case.default_in_person_campus, "")

    def test_remote_match_hides_campus_and_leaves_it_blank(self):
        application = self._application("비대면내담", CounselingMethod.REMOTE)
        page = self.http.get(reverse("counseling:application_detail", args=[application.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "기본 상담 장소")
        self.assertNotContains(page, "종로캠퍼스")
        self.assertNotContains(page, "구로캠퍼스")

        saved = self._match(
            application,
            self.counselor,
            default_in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        self.assertEqual(saved.status_code, 302)
        case = Case.objects.get(application=application)
        self.assertEqual(case.counseling_method, CounselingMethod.REMOTE)
        self.assertEqual(case.default_in_person_campus, "")

    def test_admin_can_change_default_campus_without_touching_appointments(self):
        application = self._application("변경내담", CounselingMethod.IN_PERSON)
        self._match(
            application,
            self.counselor,
            default_in_person_campus=IN_PERSON_CAMPUS_JONGNO,
        )
        case = Case.objects.get(application=application)
        appointment = Appointment.objects.create(
            case=case,
            counselor=self.counselor,
            client=application.client,
            scheduled_at=timezone.now() + timedelta(days=4),
            status=AppointmentStatus.CONFIRMED,
            in_person_campus=InPersonCampus.GURO,
            session_number=1,
        )
        url = reverse("counseling:application_detail", args=[application.pk])
        detail = self.http.get(url)
        self.assertContains(detail, "기본 장소 저장")
        self.assertContains(detail, "종로캠퍼스")

        to_guro = self.http.post(
            url,
            {
                "action": "update_default_campus",
                "default_in_person_campus": IN_PERSON_CAMPUS_GURO,
            },
        )
        self.assertEqual(to_guro.status_code, 302)
        case.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(case.default_in_person_campus, IN_PERSON_CAMPUS_GURO)
        self.assertEqual(appointment.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)

        to_jongno = self.http.post(
            url,
            {
                "action": "update_default_campus",
                "default_in_person_campus": IN_PERSON_CAMPUS_JONGNO,
            },
        )
        self.assertEqual(to_jongno.status_code, 302)
        case.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(case.default_in_person_campus, IN_PERSON_CAMPUS_JONGNO)
        self.assertEqual(appointment.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(appointment.scheduled_at.date(), (timezone.now() + timedelta(days=4)).date())

    def test_reassign_keeps_the_default_campus(self):
        application = self._application("재배정내담", CounselingMethod.IN_PERSON)
        self._match(
            application,
            self.counselor,
            default_in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        case = Case.objects.get(application=application)
        response = self.http.post(
            reverse("counseling:application_detail", args=[application.pk]),
            {
                "counselor": str(self.other_counselor.pk),
                "default_in_person_campus": IN_PERSON_CAMPUS_JONGNO,
            },
        )
        self.assertEqual(response.status_code, 302)
        case.refresh_from_db()
        self.assertEqual(case.counselor_id, self.other_counselor.pk)
        self.assertEqual(case.default_in_person_campus, IN_PERSON_CAMPUS_GURO)

        reassign_counselor(case, self.counselor)
        case.refresh_from_db()
        self.assertEqual(case.counselor_id, self.counselor.pk)
        self.assertEqual(case.default_in_person_campus, IN_PERSON_CAMPUS_GURO)

    def test_existing_cases_default_to_jongno_without_rewriting_guro_appointments(self):
        application = self._application("기존내담", CounselingMethod.IN_PERSON)
        case = assign_counselor(
            application,
            self.counselor,
            total_sessions=8,
            default_in_person_campus=IN_PERSON_CAMPUS_GURO,
        )
        Case.objects.filter(pk=case.pk).update(default_in_person_campus="")
        appointment = Appointment.objects.create(
            case=case,
            counselor=self.counselor,
            client=application.client,
            scheduled_at=timezone.now() + timedelta(days=5),
            status=AppointmentStatus.CONFIRMED,
            in_person_campus=InPersonCampus.GURO,
            session_number=1,
        )
        remote_application = self._application("기존비대면", CounselingMethod.REMOTE)
        remote_case = assign_counselor(remote_application, self.other_counselor, total_sessions=8)

        migration = importlib.import_module(
            "apps.counseling.migrations.0071_case_default_in_person_campus"
        )
        migration.set_existing_in_person_default_campus(apps, None)

        case.refresh_from_db()
        appointment.refresh_from_db()
        remote_case.refresh_from_db()
        self.assertEqual(case.default_in_person_campus, IN_PERSON_CAMPUS_JONGNO)
        self.assertEqual(appointment.in_person_campus, InPersonCampus.GURO)
        self.assertEqual(remote_case.default_in_person_campus, "")
        self.assertEqual(remote_case.counseling_method, CounselingMethod.REMOTE)

    def test_case_list_shows_the_saved_default_and_not_an_inferred_guro(self):
        application = self._application("목록내담", CounselingMethod.IN_PERSON)
        case = assign_counselor(
            application,
            self.counselor,
            total_sessions=8,
            default_in_person_campus=IN_PERSON_CAMPUS_JONGNO,
        )
        Appointment.objects.create(
            case=case,
            counselor=self.counselor,
            client=application.client,
            scheduled_at=timezone.now() + timedelta(days=6),
            status=AppointmentStatus.CONFIRMED,
            in_person_campus=InPersonCampus.GURO,
            session_number=1,
        )
        remote_application = self._application("목록비대면", CounselingMethod.REMOTE)
        assign_counselor(remote_application, self.other_counselor, total_sessions=8)

        page = self.http.get(reverse("admin_panel:counseling_management") + "?tab=active")
        self.assertContains(page, "종로캠퍼스")
        self.assertContains(page, "기본 장소")
        self.assertNotContains(page, "구로캠퍼스")
