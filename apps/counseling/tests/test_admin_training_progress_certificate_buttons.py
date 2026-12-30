"""관리자 수련현황 목록의 수련확인증 버튼 표시와 조회 성능."""

import re

from django.db import connection
from django.test import Client as HttpClient, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CounselorProfile, User, UserRole, UserStatus
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CaseStatus,
    CounselingApplication,
    CounselingMethod,
    TrainingCertificateApproval,
    TrainingEnrollment,
    TrainingEnrollmentStatus,
)
from apps.counseling.training_certificate import (
    STATUS_APPROVED,
    STATUS_REAPPROVAL_REQUIRED,
    STATUS_UNAPPROVED,
    approve_training_certificate,
    get_training_certificate_approval_status,
)
from apps.sessions_app.models import CounselingJournal


def _user(email, name, role):
    return User.objects.create_user(
        email=email,
        password="pass12345",
        name=name,
        role=role,
        status=UserStatus.ACTIVE,
    )


def _counselor(name, cohort):
    user = _user(f"{name}@cert-btn.example.com", name, UserRole.COUNSELOR)
    profile = user.counselor_profile
    profile.cohort = cohort
    profile.is_approved = True
    profile.save(update_fields=["cohort", "is_approved", "updated_at"])
    TrainingEnrollment.objects.create(
        counselor=user,
        cohort=cohort,
        status=TrainingEnrollmentStatus.ACTIVE,
    )
    return user


def _client(name):
    return _user(f"{name}@cert-btn-client.example.com", name, UserRole.CLIENT)


def _submitted_case(counselor, client, number, enrollment):
    application = CounselingApplication.objects.create(
        client=client,
        counseling_types=["진로상담"],
        reason="test",
        counseling_method=CounselingMethod.IN_PERSON,
        status=ApplicationStatus.IN_PROGRESS,
    )
    case = Case.objects.create(
        application=application,
        client=client,
        counselor=counselor,
        case_number=number,
        counseling_method=CounselingMethod.IN_PERSON,
        total_sessions=10,
        remaining_sessions=10,
        status=CaseStatus.ACTIVE,
        training_enrollment=enrollment,
        records_submitted_at=timezone.now(),
        records_submitted_by=counselor,
    )
    CounselingJournal.objects.create(
        case=case,
        counselor=counselor,
        session_number=1,
        is_draft=False,
        counseling_method=CounselingMethod.IN_PERSON,
    )
    return case


class AdminTrainingProgressCertificateButtonTests(TestCase):
    def setUp(self):
        self.admin = _user("목록버튼관리@cert-btn.example.com", "목록버튼관리", UserRole.ADMIN)
        self.http = HttpClient()
        self.http.force_login(self.admin)
        self.list_url = reverse("admin_panel:training_progress")

    def _enrollment(self, counselor, cohort):
        return TrainingEnrollment.objects.get(counselor=counselor, cohort=cohort)

    def _list(self, cohort):
        return self.http.get(self.list_url, {"cohort": str(cohort)})

    def _row(self, response, enrollment):
        for row in response.context["rows"]:
            if row["enrollment"].pk == enrollment.pk:
                return row
        self.fail("enrollment row missing")

    def _button_markup(self, response):
        return response.content.decode()

    def _has_manage_button(self, response):
        return bool(
            re.search(
                r"<button[^>]*data-certificate-manage[^>]*>",
                self._button_markup(response),
            )
        )

    def _has_revoke_button(self, response):
        return bool(
            re.search(
                r"<button[^>]*data-certificate-revoke[^>]*>",
                self._button_markup(response),
            )
        )

    def test_buttons_follow_unapproved_approved_and_reapproval_states(self):
        counselor = _counselor("버튼상태상담", 71)
        enrollment = self._enrollment(counselor, 71)
        case = _submitted_case(counselor, _client("버튼상태내담"), "BTN-71", enrollment)

        listing = self._list(71)
        self.assertTrue(self._has_manage_button(listing))
        self.assertFalse(self._has_revoke_button(listing))
        self.assertFalse(self._row(listing, enrollment)["certificate_can_revoke"])
        self.assertEqual(
            get_training_certificate_approval_status(
                counselor, training_enrollment=enrollment
            )["status"],
            STATUS_UNAPPROVED,
        )

        approve_training_certificate(counselor, self.admin, training_enrollment=enrollment)
        approved = self._list(71)
        self.assertTrue(self._has_revoke_button(approved))
        self.assertFalse(self._has_manage_button(approved))
        self.assertTrue(self._row(approved, enrollment)["certificate_can_revoke"])
        self.assertEqual(
            get_training_certificate_approval_status(
                counselor, training_enrollment=enrollment
            )["status"],
            STATUS_APPROVED,
        )
        self.assertIn(
            reverse(
                "admin_panel:enrollment_training_certificate_revoke",
                kwargs={"enrollment_id": enrollment.pk},
            ),
            approved.content.decode(),
        )

        CounselingJournal.objects.create(
            case=case,
            counselor=counselor,
            session_number=2,
            is_draft=False,
            counseling_method=CounselingMethod.IN_PERSON,
        )
        reapproval = self._list(71)
        self.assertTrue(self._has_manage_button(reapproval))
        self.assertFalse(self._has_revoke_button(reapproval))
        self.assertFalse(self._row(reapproval, enrollment)["certificate_can_revoke"])
        self.assertEqual(
            get_training_certificate_approval_status(
                counselor, training_enrollment=enrollment
            )["status"],
            STATUS_REAPPROVAL_REQUIRED,
        )

    def test_approval_buttons_are_separated_by_cohort(self):
        counselor = _counselor("기수분리상담", 72)
        first = self._enrollment(counselor, 72)
        second = TrainingEnrollment.objects.create(
            counselor=counselor,
            cohort=73,
            status=TrainingEnrollmentStatus.ACTIVE,
        )
        _submitted_case(counselor, _client("기수분리내담1"), "BTN-72", first)
        _submitted_case(counselor, _client("기수분리내담2"), "BTN-73", second)
        approve_training_certificate(counselor, self.admin, training_enrollment=first)

        first_list = self._list(72)
        second_list = self._list(73)
        self.assertTrue(self._row(first_list, first)["certificate_can_revoke"])
        self.assertTrue(self._has_revoke_button(first_list))
        self.assertFalse(self._has_manage_button(first_list))
        self.assertFalse(self._row(second_list, second)["certificate_can_revoke"])
        self.assertTrue(self._has_manage_button(second_list))
        self.assertFalse(self._has_revoke_button(second_list))
        self.assertEqual(
            get_training_certificate_approval_status(
                counselor, training_enrollment=second
            )["status"],
            STATUS_UNAPPROVED,
        )

    def test_revoke_from_list_returns_to_manage_button(self):
        counselor = _counselor("취소복귀상담", 74)
        enrollment = self._enrollment(counselor, 74)
        _submitted_case(counselor, _client("취소복귀내담"), "BTN-74", enrollment)
        approve_training_certificate(counselor, self.admin, training_enrollment=enrollment)
        self.assertTrue(self._has_revoke_button(self._list(74)))

        revoked = self.http.post(
            reverse(
                "admin_panel:enrollment_training_certificate_revoke",
                kwargs={"enrollment_id": enrollment.pk},
            ),
            {"return_to": "training_progress_list"},
            follow=True,
        )
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(revoked.context["selected_cohort"], 74)
        self.assertContains(revoked, "수련확인증 승인을 취소했습니다.")
        self.assertTrue(self._has_manage_button(revoked))
        self.assertFalse(self._has_revoke_button(revoked))
        self.assertFalse(self._row(revoked, enrollment)["certificate_can_revoke"])
        self.assertEqual(TrainingCertificateApproval.objects.filter(counselor=counselor).count(), 1)
        self.assertEqual(
            get_training_certificate_approval_status(
                counselor, training_enrollment=enrollment
            )["status"],
            STATUS_UNAPPROVED,
        )

    def _seed_cohort(self, count, cohort, *, approved):
        for index in range(count):
            counselor = _counselor(f"성능{cohort}-{index:02d}", cohort)
            enrollment = self._enrollment(counselor, cohort)
            _submitted_case(
                counselor,
                _client(f"성능내담{cohort}-{index}"),
                f"BTN-Q-{cohort}-{index}",
                enrollment,
            )
            if approved:
                approve_training_certificate(
                    counselor, self.admin, training_enrollment=enrollment
                )

    def _list_query_counts(self, *, approved):
        counts = []
        cohorts = (81, 82, 83) if not approved else (84, 85, 86)
        for count, cohort in zip((1, 5, 20), cohorts):
            self._seed_cohort(count, cohort, approved=approved)
            self._list(cohort)
            with CaptureQueriesContext(connection) as captured:
                response = self._list(cohort)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.context["rows"]), count)
            counts.append(len(captured.captured_queries))
        return counts

    def test_list_query_count_does_not_grow_with_counselor_count(self):
        unapproved = self._list_query_counts(approved=False)
        approved = self._list_query_counts(approved=True)
        self.assertEqual(unapproved[0], unapproved[1], unapproved)
        self.assertEqual(unapproved[1], unapproved[2], unapproved)
        self.assertEqual(approved[0], approved[1], approved)
        self.assertEqual(approved[1], approved[2], approved)
