"""관리자 수련현황 통합 목록·상세."""

import re

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client as HttpClient, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import (
    CounselorProfile,
    SupervisorProfile,
    User,
    UserRole,
    UserStatus,
)
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CasePresentationComment,
    CasePresentationPost,
    CaseStatus,
    CounselingApplication,
    CounselingMethod,
    SupervisionAttendance,
    SupervisionAttendanceStatus,
    SupervisionSession,
    SupervisionSessionStatus,
    TrainingEnrollment,
    TrainingEnrollmentStatus,
)
from apps.counseling.training_progress import (
    format_counseling_experience_method_label,
    get_cohort_counselors_training_progress,
    get_counselor_training_progress,
)
from apps.documents.models import ConsentDocType, ConsentDocument
from apps.scheduling.models import Appointment, AppointmentStatus
from apps.sessions_app.models import CounselingJournal, TerminationCounselingRecord


def _user(email, name, role, *, status=UserStatus.ACTIVE):
    return User.objects.create_user(
        email=email,
        password="pass12345",
        name=name,
        role=role,
        status=status,
    )


def _counselor(name, cohort):
    user = _user(f"{name}@example.com", name, UserRole.COUNSELOR)
    CounselorProfile.objects.update_or_create(
        user=user,
        defaults={"cohort": cohort, "is_approved": True},
    )
    if cohort is not None:
        TrainingEnrollment.objects.create(
            counselor=user,
            cohort=cohort,
            status=TrainingEnrollmentStatus.ACTIVE,
        )
    return user


def _single_enrollment(counselor):
    rows = list(TrainingEnrollment.objects.filter(counselor=counselor))
    if len(rows) == 1:
        return rows[0]
    return None


def _client_user(name):
    return _user(f"{name}@client.example.com", name, UserRole.CLIENT)


def _case(counselor, client, case_number, *, total_sessions=10, remaining_sessions=10):
    application = CounselingApplication.objects.create(
        client=client,
        counseling_types=["진로상담"],
        reason="test",
        counseling_method=CounselingMethod.IN_PERSON,
        status=ApplicationStatus.IN_PROGRESS,
    )
    return Case.objects.create(
        application=application,
        client=client,
        counselor=counselor,
        case_number=case_number,
        status=CaseStatus.ACTIVE,
        counseling_method=CounselingMethod.IN_PERSON,
        total_sessions=total_sessions,
        remaining_sessions=remaining_sessions,
        training_enrollment=_single_enrollment(counselor),
    )


def _intake(case, *, method=None):
    doc = ConsentDocument.objects.create(
        client=case.client,
        application=case.application,
        doc_type=ConsentDocType.INTAKE,
        file="consents/intake.pdf",
        uploaded_by=case.counselor,
    )
    if method is not None:
        Case.objects.filter(pk=case.pk).update(intake_counseling_method=method)
        case.intake_counseling_method = method
    return doc


def _journal(case, session_number, *, is_draft=False, counseling_method=None):
    return CounselingJournal.objects.create(
        case=case,
        counselor=case.counselor,
        session_number=session_number,
        is_draft=is_draft,
        counseling_method=counseling_method,
        subjective="S",
        objective="O",
        assessment="A",
        plan="P",
    )


def _sessions(cohort, status, count, *, start=1, duration_minutes=60, counseling_method=None):
    return [
        SupervisionSession.objects.create(
            cohort=cohort,
            session_number=start + offset,
            scheduled_at=timezone.now(),
            status=status,
            duration_minutes=duration_minutes,
            counseling_method=counseling_method,
        )
        for offset in range(count)
    ]


def _presentation(author, title, *, case=None, cohort=1):
    return CasePresentationPost.objects.create(
        cohort=cohort,
        author=author,
        case=case,
        title=title,
        file=SimpleUploadedFile(f"{title}.pdf", b"%PDF-1.4"),
    )


PROGRESS_COMPARE_KEYS = (
    "intake_required_count",
    "intake_completed_count",
    "counseling_assigned_count",
    "journal_completed_count",
    "termination_required_count",
    "termination_completed_count",
    "supervision_total_count",
    "supervision_completed_count",
    "supervision_attended_count",
    "supervision_attendance_percent",
    "supervision_attended_minutes",
    "case_report_required_count",
    "case_report_submitted_count",
    "public_presentation_participation_count",
    "training_completed_minutes",
    "training_completed_label",
    "training_in_person_minutes",
    "training_remote_minutes",
    "training_unknown_minutes",
    "training_method_summary_label",
)


class AdminTrainingProgressAccessTests(TestCase):
    def setUp(self):
        self.admin = _user("admin-tp@example.com", "관리자", UserRole.ADMIN)
        self.counselor = _counselor("목록상담", 1)
        self.url = reverse("admin_panel:training_progress")
        self.detail_url = reverse(
            "admin_panel:counselor_training_progress_detail",
            kwargs={"counselor_id": self.counselor.pk},
        )
        self.http = HttpClient()

    def test_admin_can_open_list_and_detail(self):
        self.http.force_login(self.admin)
        listing = self.http.get(self.url)
        detail = self.http.get(self.detail_url, follow=True)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(detail.status_code, 200)
        self.assertContains(listing, "수련현황")
        self.assertContains(listing, "목록상담")
        self.assertContains(detail, "목록상담 상담사 수련현황")

    def test_non_admin_roles_are_denied(self):
        for role, name in (
            (UserRole.COUNSELOR, "상담거부"),
            (UserRole.SUPERVISOR, "수퍼거부"),
            (UserRole.CLIENT, "내담거부"),
        ):
            user = _user(f"{name}@example.com", name, role)
            if role == UserRole.COUNSELOR:
                CounselorProfile.objects.update_or_create(
                    user=user, defaults={"cohort": 1, "is_approved": True}
                )
            http = HttpClient()
            http.force_login(user)
            self.assertEqual(http.get(self.url).status_code, 403)
            self.assertEqual(http.get(self.detail_url).status_code, 403)

    def test_anonymous_is_redirected_to_login(self):
        response = self.http.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response.url)


class AdminTrainingProgressListTests(TestCase):
    def setUp(self):
        self.admin = _user("admin-list@example.com", "관리자", UserRole.ADMIN)
        self.kim = _counselor("김상담", 1)
        self.lee = _counselor("이상담", 1)
        self.park = _counselor("박상담", 2)
        self.http = HttpClient()
        self.http.force_login(self.admin)
        self.url = reverse("admin_panel:training_progress")

    def test_defaults_to_latest_cohort_and_sorts_by_name(self):
        response = self.http.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_cohort"], 2)
        self.assertContains(response, "박상담")
        self.assertNotContains(response, "김상담")

        cohort_one = self.http.get(self.url, {"cohort": "1"})
        body = cohort_one.content.decode()
        self.assertEqual(cohort_one.context["selected_cohort"], 1)
        self.assertContains(cohort_one, "김상담")
        self.assertContains(cohort_one, "이상담")
        self.assertNotContains(cohort_one, "박상담")
        self.assertLess(body.index("김상담"), body.index("이상담"))
        self.assertContains(cohort_one, ">1</td>")
        self.assertContains(cohort_one, ">2</td>")

    def test_name_opens_accordion_and_detail_link_stays_available(self):
        response = self.http.get(self.url, {"cohort": "1"})
        enrollment = TrainingEnrollment.objects.get(counselor=self.kim)
        detail = reverse(
            "admin_panel:enrollment_training_progress_detail",
            kwargs={"enrollment_id": enrollment.pk},
        )
        certificate = reverse(
            "admin_panel:counselor_training_certificate",
            kwargs={"counselor_id": self.kim.pk},
        )
        body = response.content.decode()
        self.assertContains(response, "수련확인증")
        self.assertContains(response, "승인관리")
        self.assertNotContains(response, "최종승인")
        self.assertNotContains(response, "상세관리")
        self.assertIn(f'data-training-accordion="{enrollment.pk}"', body)
        self.assertIn(f'id="record-submission-{enrollment.pk}"', body)
        self.assertNotIn(f'href="{detail}?cohort=1"', body)
        self.assertNotRegex(
            body,
            rf'href="{detail}\?cohort=1"[^>]*>\s*김상담\s*</a>',
        )
        detail_page = self.http.get(detail)
        self.assertEqual(detail_page.status_code, 200)
        self.assertNotIn(certificate, body)
        self.assertNotIn('target="_blank"', body)
        self.assertNotIn("certificate_approval", response.context["rows"][0])
        manage_buttons = re.findall(
            r"<button[^>]*data-certificate-manage[^>]*>",
            body,
        )
        self.assertTrue(manage_buttons)
        for button in manage_buttons:
            self.assertNotIn("disabled", button)
        self.assertIn(
            reverse(
                "admin_panel:enrollment_training_certificate_status",
                kwargs={"enrollment_id": enrollment.pk},
            ),
            body,
        )

    def test_empty_cohort_message(self):
        response = self.http.get(self.url, {"cohort": "99"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "해당 기수에 등록된 상담사가 없습니다.")

    def test_no_cohorts_message(self):
        TrainingEnrollment.objects.all().delete()
        CounselorProfile.objects.all().update(cohort=None)
        response = self.http.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "등록된 기수가 없습니다.")

    def test_nav_contains_training_progress(self):
        response = self.http.get(reverse("admin_panel:dashboard"))
        self.assertContains(response, "수련현황")
        self.assertContains(response, reverse("admin_panel:training_progress"))

    def test_admin_dashboard_shows_training_progress_card(self):
        response = self.http.get(reverse("admin_panel:dashboard"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        training_url = reverse("admin_panel:training_progress")
        self.assertIn("수련현황", body)
        self.assertIn("기수별 상담사 수련 진행상황 · 수련시간 확인", body)
        self.assertIn(f'href="{training_url}"', body)
        self.assertIn("사례발표 게시판", body)
        self.assertIn("상담사 명단", body)
        self.assertLess(
            body.index("수련현황"),
            body.index("사례발표 게시판"),
        )
        listing = self.http.get(training_url)
        self.assertEqual(listing.status_code, 200)

    def test_non_admin_home_hides_admin_training_progress_card(self):
        card_blurb = "기수별 상담사 수련 진행상황 · 수련시간 확인"
        for role, name in (
            (UserRole.COUNSELOR, "카드숨김상담"),
            (UserRole.SUPERVISOR, "카드숨김수퍼"),
            (UserRole.CLIENT, "카드숨김내담"),
        ):
            user = _user(f"{name}@example.com", name, role)
            if role == UserRole.COUNSELOR:
                CounselorProfile.objects.update_or_create(
                    user=user, defaults={"cohort": 1, "is_approved": True}
                )
            http = HttpClient()
            http.force_login(user)
            home = http.get(reverse("home"))
            self.assertEqual(home.status_code, 200)
            self.assertNotContains(home, card_blurb)
            denied = http.get(reverse("admin_panel:dashboard"))
            self.assertEqual(denied.status_code, 403)


class AdminTrainingProgressBatchParityTests(TestCase):
    def setUp(self):
        self.counselor = _counselor("일치상담", 3)
        self.other = _counselor("다른기수", 4)
        self.case_a = _case(
            self.counselor, _client_user("내담A"), "CASE-TP-A", total_sessions=10
        )
        self.case_b = _case(
            self.counselor, _client_user("내담B"), "CASE-TP-B", total_sessions=8
        )
        _intake(self.case_a)
        _journal(self.case_a, 1)
        _journal(self.case_a, 2)
        _journal(self.case_a, 3, is_draft=True)
        _journal(self.case_b, 1)
        TerminationCounselingRecord.objects.create(
            case=self.case_a, counselor=self.counselor, is_draft=False
        )
        TerminationCounselingRecord.objects.create(
            case=self.case_b, counselor=self.counselor, is_draft=True
        )

        completed = _sessions(3, SupervisionSessionStatus.COMPLETED, 8)
        _sessions(3, SupervisionSessionStatus.SCHEDULED, 1, start=9)
        _sessions(3, SupervisionSessionStatus.CANCELLED, 1, start=10)
        profile = self.counselor.counselor_profile
        for session in completed[:7]:
            SupervisionAttendance.objects.create(
                session=session,
                counselor=profile,
                status=SupervisionAttendanceStatus.PRESENT,
            )
        SupervisionAttendance.objects.create(
            session=completed[7],
            counselor=profile,
            status=SupervisionAttendanceStatus.ABSENT,
        )

        post = _presentation(self.counselor, "보고서", case=self.case_a, cohort=3)
        _presentation(self.counselor, "중복보고서", case=self.case_a, cohort=3)
        other_post = _presentation(self.other, "타기수글", case=None, cohort=4)
        CasePresentationComment.objects.create(
            post=post, author=self.counselor, content="의견1"
        )
        CasePresentationComment.objects.create(
            post=post, author=self.counselor, content="의견2"
        )
        CasePresentationComment.objects.create(
            post=other_post, author=self.counselor, content="다른글"
        )

    def test_batch_matches_individual_progress(self):
        enrollment = TrainingEnrollment.objects.get(counselor=self.counselor, cohort=3)
        individual = get_counselor_training_progress(
            self.counselor, training_enrollment=enrollment
        )
        batch_rows = get_cohort_counselors_training_progress(3)
        self.assertEqual(len(batch_rows), 1)
        batch = batch_rows[0]["progress"]

        self.assertEqual(individual["supervision_total_count"], 9)
        self.assertEqual(individual["supervision_completed_count"], 8)
        self.assertEqual(individual["supervision_attended_count"], 7)
        self.assertEqual(individual["supervision_attendance_percent"], 88)
        for key in PROGRESS_COMPARE_KEYS:
            self.assertEqual(batch[key], individual[key], key)

    def test_list_page_shows_compact_labels(self):
        admin = _user("admin-labels@example.com", "관리자", UserRole.ADMIN)
        http = HttpClient()
        http.force_login(admin)
        response = http.get(
            reverse("admin_panel:training_progress"), {"cohort": "3"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "2/1건", count=2)
        self.assertContains(response, "18/3시간")
        self.assertContains(response, "↳ 비대면 0시간 · 대면 3시간")
        self.assertNotContains(response, "3/18시간")
        self.assertContains(response, "9/7회")
        self.assertNotContains(response, "7/9회")
        self.assertContains(response, "1사례 완료")
        self.assertNotContains(response, "1/2사례")
        self.assertNotContains(response, "공개사례발표")
        self.assertContains(response, 'title="출석률 88%"')
        # 상담자 경험만 대면·비대면으로 나눈다. 총 수련시간 요약은 목록에 넣지 않는다.
        self.assertContains(response, "총 수련시간")
        self.assertContains(response, "11시간")
        self.assertNotContains(response, "대면 4시간 / 비대면 7시간")
        progress = response.context["rows"][0]["progress"]
        self.assertEqual(response.context["rows"][0]["display"]["training_time_label"], "11시간")
        self.assertEqual(progress["supervision_attendance_percent"], 88)
        self.assertEqual(progress["training_in_person_minutes"], 240)
        self.assertEqual(progress["training_remote_minutes"], 420)
        self.assertEqual(progress["training_unknown_minutes"], 0)
        self.assertEqual(
            progress["training_in_person_minutes"]
            + progress["training_remote_minutes"]
            + progress["training_unknown_minutes"],
            progress["training_completed_minutes"],
        )


class AdminTrainingProgressQueryBudgetTests(TestCase):
    def _seed(self, count, cohort):
        counselors = []
        for index in range(count):
            counselor = _counselor(f"성능{cohort}-{index:02d}", cohort)
            case = _case(
                counselor,
                _client_user(f"성능내담{cohort}-{index}"),
                f"CASE-Q-{cohort}-{index}",
                total_sessions=5,
            )
            _intake(case)
            _journal(case, 1)
            counselors.append(counselor)
        completed = _sessions(cohort, SupervisionSessionStatus.COMPLETED, 2)
        for counselor in counselors:
            SupervisionAttendance.objects.create(
                session=completed[0],
                counselor=counselor.counselor_profile,
                status=SupervisionAttendanceStatus.PRESENT,
            )
        return counselors

    def test_query_count_does_not_grow_with_counselor_count(self):
        self._seed(1, cohort=51)
        with CaptureQueriesContext(connection) as one:
            one_rows = get_cohort_counselors_training_progress(51)
        self.assertEqual(len(one_rows), 1)
        one_count = len(one.captured_queries)

        self._seed(5, cohort=52)
        with CaptureQueriesContext(connection) as five:
            five_rows = get_cohort_counselors_training_progress(52)
        self.assertEqual(len(five_rows), 5)
        five_count = len(five.captured_queries)

        self._seed(20, cohort=53)
        with CaptureQueriesContext(connection) as twenty:
            twenty_rows = get_cohort_counselors_training_progress(53)
        self.assertEqual(len(twenty_rows), 20)
        twenty_count = len(twenty.captured_queries)

        self.assertEqual(one_count, five_count)
        self.assertEqual(five_count, twenty_count)
        self.assertLessEqual(twenty_count, 12)

    def test_list_page_query_count_does_not_grow_with_counselor_count(self):
        admin = _user("성능관리@example.com", "성능관리", UserRole.ADMIN)
        http = HttpClient()
        http.force_login(admin)
        url = reverse("admin_panel:training_progress")
        counts = []
        for count, cohort in ((1, 61), (5, 62), (20, 63)):
            self._seed(count, cohort)
            http.get(url, {"cohort": str(cohort)})
            with CaptureQueriesContext(connection) as captured:
                response = http.get(url, {"cohort": str(cohort)})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.context["rows"]), count)
            self.assertNotIn("certificate_approval", response.context["rows"][0])
            counts.append(len(captured.captured_queries))
        self.assertEqual(counts[0], counts[1])
        self.assertEqual(counts[1], counts[2])
        self.assertLessEqual(counts[2], 19)


class AdminTrainingProgressDetailTests(TestCase):
    def setUp(self):
        self.admin = _user("admin-detail@example.com", "관리자", UserRole.ADMIN)
        self.counselor = _counselor("상세상담", 6)
        self.http = HttpClient()
        self.http.force_login(self.admin)
        self.url = reverse(
            "admin_panel:counselor_training_progress_detail",
            kwargs={"counselor_id": self.counselor.pk},
        )

    def test_detail_shows_progress_and_actions(self):
        case = _case(self.counselor, _client_user("상세내담"), "CASE-DETAIL")
        _intake(case)
        response = self.http.get(self.url, {"cohort": "6"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "상세상담 상담사 수련현황")
        self.assertContains(response, "6기")
        self.assertContains(response, "접수면접")
        self.assertContains(response, "상담자 경험")
        self.assertContains(response, "종결기록지")
        self.assertContains(response, "수퍼비전")
        self.assertContains(response, "사례보고서")
        self.assertNotContains(response, "공개사례발표회 참여")
        self.assertContains(response, "수련시간")
        self.assertContains(response, "← 수련현황 목록")
        list_url = reverse("admin_panel:training_progress")
        self.assertContains(response, f"{list_url}?cohort=6")
        pdf_url = reverse(
            "admin_panel:counselor_training_certificate",
            kwargs={"counselor_id": self.counselor.pk},
        )
        body = response.content.decode()
        self.assertNotIn(f'href="{pdf_url}"', body)
        self.assertContains(response, "수련확인증 승인")
        self.assertContains(response, "미승인")
        self.assertContains(response, "상태: <span class=\"fw-semibold\">미승인</span> (총 1개 사례 중 최종 종결 처리 0건)")
        self.assertNotContains(response, "사례 제출 현황")
        progress = get_counselor_training_progress(self.counselor)
        self.assertEqual(response.context["training_progress"], progress)
        self.assertNotContains(response, "접수면접·상담자 경험·수퍼비전 출석 합계")
        self.assertNotContains(response, "회기·세션에 저장된 방식 기준")
        self.assertNotContains(response, "미확인은 방식 미확인")

    def test_detail_shows_method_breakdown_and_total(self):
        in_person = _case(
            self.counselor, _client_user("상세대면"), "CASE-DET-IP"
        )
        remote = _case(
            self.counselor,
            _client_user("상세비대면"),
            "CASE-DET-RM",
        )
        Case = type(in_person)
        Case.objects.filter(pk=remote.pk).update(counseling_method=CounselingMethod.REMOTE)
        remote.refresh_from_db()
        for number in range(1, 5):
            _journal(in_person, number, counseling_method=None)
        for number in range(1, 7):
            _journal(remote, number, counseling_method=None)
        response = self.http.get(self.url, {"cohort": "6"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "대면 4시간 / 비대면 6시간")
        self.assertContains(response, "총 10시간")
        self.assertNotContains(response, "접수면접·상담자 경험·수퍼비전 출석 합계")
        self.assertNotContains(response, "회기·세션에 저장된 방식 기준")

    def test_case_report_detail_matches_list_meaning(self):
        cases = [
            _case(self.counselor, _client_user(f"보고서내담{i}"), f"CASE-REP-{i}")
            for i in range(4)
        ]
        _presentation(self.counselor, "미연결글", case=None, cohort=6)
        listing = self.http.get(
            reverse("admin_panel:training_progress"), {"cohort": "6"}
        )
        detail = self.http.get(self.url, {"cohort": "6"}, follow=True)
        detail_body = detail.content.decode()
        report_section = detail_body[
            detail_body.index("사례보고서") : detail_body.index("수련시간")
        ]
        self.assertContains(listing, "1사례 완료")
        self.assertNotContains(listing, "1/4사례")
        self.assertNotContains(listing, "공개사례발표")
        self.assertIn("1사례 완료", report_section)
        self.assertNotIn("4건 중 1건 제출", report_section)
        self.assertNotIn("공개사례발표회 참여", detail_body)
        self.assertIn("사례발표 게시글 제출 기준", report_section)
        self.assertNotIn("담당 사례에 연결된 사례발표 게시글 기준", report_section)
        enrollment = TrainingEnrollment.objects.get(counselor=self.counselor, cohort=6)
        individual = get_counselor_training_progress(
            self.counselor, training_enrollment=enrollment
        )
        batch_rows = get_cohort_counselors_training_progress(6)
        batch = next(row["progress"] for row in batch_rows if row["counselor"].pk == self.counselor.pk)
        self.assertEqual(individual["case_report_required_count"], 4)
        self.assertEqual(individual["case_report_submitted_count"], 1)
        self.assertEqual(batch["case_report_submitted_count"], 1)
        self.assertEqual(detail.context["training_progress"], individual)

        _presentation(self.counselor, "연결1", case=cases[0], cohort=6)
        _presentation(self.counselor, "연결1중복", case=cases[0], cohort=6)
        _presentation(self.counselor, "연결2", case=cases[1], cohort=6)
        listing = self.http.get(
            reverse("admin_panel:training_progress"), {"cohort": "6"}
        )
        detail = self.http.get(self.url, {"cohort": "6"}, follow=True)
        detail_body = detail.content.decode()
        report_section = detail_body[
            detail_body.index("사례보고서") : detail_body.index("수련시간")
        ]
        # linked distinct 2 + legacy null 1 = 3
        self.assertContains(listing, "3사례 완료")
        self.assertNotContains(listing, "3/4사례")
        self.assertIn("3사례 완료", report_section)
        self.assertNotIn("4건 중 3건 제출", report_section)
        progress = get_counselor_training_progress(self.counselor)
        self.assertEqual(progress["case_report_required_count"], 4)
        self.assertEqual(progress["case_report_submitted_count"], 3)

    def test_missing_counselor_returns_404(self):
        import uuid

        response = self.http.get(
            reverse(
                "admin_panel:counselor_training_progress_detail",
                kwargs={"counselor_id": uuid.uuid4()},
            )
        )
        self.assertEqual(response.status_code, 404)

    def test_non_counselor_user_returns_404(self):
        client = _client_user("상세내담자계정")
        response = self.http.get(
            reverse(
                "admin_panel:counselor_training_progress_detail",
                kwargs={"counselor_id": client.pk},
            )
        )
        self.assertEqual(response.status_code, 404)


class AdminTrainingRecordSubmissionTests(TestCase):
    def setUp(self):
        self.admin = _user("admin-submit@example.com", "제출관리", UserRole.ADMIN)
        self.counselor = _counselor("제출상담", 8)
        self.enrollment = TrainingEnrollment.objects.get(counselor=self.counselor, cohort=8)
        self.active = _case(self.counselor, _client_user("진행내담"), "CASE-SUB-OPEN")
        self.closed_unsubmitted = _case(
            self.counselor, _client_user("종결내담"), "CASE-SUB-CLOSED"
        )
        self.closed_unsubmitted.status = CaseStatus.CLOSED
        self.closed_unsubmitted.save(update_fields=["status"])
        self.submitted_at = timezone.now().replace(microsecond=0)
        self.submitted = _case(self.counselor, _client_user("제출내담"), "CASE-SUB-DONE")
        self.submitted.status = CaseStatus.CLOSED
        self.submitted.records_submitted_at = self.submitted_at
        self.submitted.save(update_fields=["status", "records_submitted_at"])
        self.held = _case(self.counselor, _client_user("휴지내담"), "CASE-SUB-HOLD")
        self.held.status = CaseStatus.ON_HOLD
        self.held.save(update_fields=["status"])
        self.other = TrainingEnrollment.objects.create(
            counselor=self.counselor,
            cohort=9,
            status=TrainingEnrollmentStatus.ACTIVE,
        )
        self.other_case = _linked_case(
            self.counselor,
            _client_user("다른기수내담"),
            "CASE-SUB-OTHER",
            self.other,
        )
        self.unlinked = _linked_case(
            self.counselor,
            _client_user("무기수내담"),
            "CASE-SUB-NONE",
            None,
        )
        self.http = HttpClient()
        self.http.force_login(self.admin)
        self.detail_url = reverse(
            "admin_panel:enrollment_training_progress_detail",
            kwargs={"enrollment_id": self.enrollment.pk},
        )

    def test_detail_separates_progress_closed_and_submitted_cases(self):
        response = self.http.get(self.detail_url)
        self.assertEqual(response.status_code, 200)
        summary = response.context["record_submission"]["summary"]
        self.assertEqual(summary["linked_count"], 4)
        self.assertEqual(summary["submitted_count"], 1)
        self.assertEqual(summary["unsubmitted_count"], 3)
        self.assertEqual(summary["in_progress_count"], 1)
        self.assertEqual(summary["closed_unsubmitted_count"], 1)
        self.assertEqual(summary["other_unsubmitted_count"], 1)
        shown = {
            item["case"].case_number: item
            for item in response.context["record_submission"]["cases"]
        }
        self.assertEqual(set(shown), {
            "CASE-SUB-OPEN",
            "CASE-SUB-CLOSED",
            "CASE-SUB-DONE",
            "CASE-SUB-HOLD",
        })
        self.assertEqual(shown["CASE-SUB-OPEN"]["label"], "상담 진행 중")
        self.assertEqual(shown["CASE-SUB-CLOSED"]["label"], "종결 · 미제출")
        self.assertEqual(shown["CASE-SUB-DONE"]["label"], "최종 제출 완료")
        self.assertEqual(shown["CASE-SUB-HOLD"]["label"], "휴지 · 미제출")
        submitted_label = timezone.localtime(self.submitted_at).strftime("%Y-%m-%d %H:%M")
        self.assertContains(response, "제출상담")
        self.assertContains(response, "8기")
        self.assertContains(response, "연결된 상담사례 4건")
        self.assertContains(response, "최종 제출 완료 1건")
        self.assertContains(response, "미제출 3건")
        self.assertContains(response, "상담 진행 중 1건")
        self.assertContains(response, "종결 후 미제출 1건")
        self.assertContains(response, submitted_label)
        self.assertNotContains(response, "CASE-SUB-OTHER")
        self.assertNotContains(response, "CASE-SUB-NONE")
        self.assertContains(
            response,
            "상태: <span class=\"fw-semibold\">미승인</span> (총 4개 사례 중 최종 종결 처리 1건)",
        )
        self.assertContains(response, "수련확인증 승인")

    def test_list_summary_uses_only_the_selected_cohort(self):
        listing = self.http.get(
            reverse("admin_panel:training_progress"), {"cohort": "8"}
        )
        self.assertEqual(listing.status_code, 200)
        row = listing.context["rows"][0]
        self.assertEqual(row["record_submission"]["linked_count"], 4)
        self.assertEqual(row["record_submission"]["submitted_count"], 1)
        self.assertEqual(row["record_submission"]["unsubmitted_count"], 3)
        self.assertEqual(row["record_submission"]["closed_unsubmitted_count"], 1)
        self.assertContains(listing, "상담사례 제출")
        self.assertContains(listing, "상담사례 수입니다")
        self.assertContains(listing, "제출 완료 1건 / 미제출 3건")
        self.assertContains(listing, "종결 후 미제출 1건")
        self.assertNotContains(listing, "완료 1 · 미제출 3")

        other = self.http.get(
            reverse("admin_panel:training_progress"), {"cohort": "9"}
        )
        other_row = other.context["rows"][0]
        self.assertEqual(other_row["record_submission"]["linked_count"], 1)
        self.assertEqual(other_row["record_submission"]["submitted_count"], 0)
        self.assertEqual(other_row["record_submission"]["in_progress_count"], 1)
        self.assertContains(other, "제출 완료 0건 / 미제출 1건")
        self.assertNotContains(other, "종결 후 미제출 1건")

        other_detail = self.http.get(
            reverse(
                "admin_panel:enrollment_training_progress_detail",
                kwargs={"enrollment_id": self.other.pk},
            )
        )
        self.assertContains(other_detail, "CASE-SUB-OTHER")
        self.assertContains(other_detail, "상담 진행 중")
        self.assertNotContains(other_detail, "CASE-SUB-DONE")
        self.assertNotContains(other_detail, "CASE-SUB-CLOSED")

    def test_list_accordion_shows_only_selected_cohort_cases(self):
        listing = self.http.get(
            reverse("admin_panel:training_progress"), {"cohort": "8"}
        )
        self.assertEqual(listing.status_code, 200)
        row = listing.context["rows"][0]
        shown = {item["case"].case_number for item in row["record_cases"]}
        self.assertEqual(
            shown,
            {
                "CASE-SUB-OPEN",
                "CASE-SUB-CLOSED",
                "CASE-SUB-DONE",
                "CASE-SUB-HOLD",
            },
        )
        self.assertContains(listing, "CASE-SUB-DONE")
        self.assertContains(listing, "최종 제출 완료")
        self.assertContains(listing, "상담 진행 중")
        self.assertContains(listing, "종결 · 미제출")
        self.assertContains(listing, "상담방식")
        self.assertContains(listing, "개시 일시")
        self.assertContains(listing, "대면")
        self.assertContains(listing, "8기 사례만 표시합니다. 최종 제출은 사례의 기록 제출 시간으로 판단합니다.")
        self.assertNotContains(listing, "상담기록 최종 제출")
        self.assertNotContains(listing, "연결된 상담사례")
        self.assertNotContains(listing, "상세관리")
        self.assertNotContains(listing, "CASE-SUB-OTHER")
        self.assertNotContains(listing, "CASE-SUB-NONE")
        self.assertNotIn("certificate_approval", row)
        submitted_label = timezone.localtime(self.submitted_at).strftime("%Y-%m-%d %H:%M")
        opened_label = timezone.localtime(self.submitted.opened_at).strftime("%Y-%m-%d %H:%M")
        self.assertContains(listing, submitted_label)
        self.assertContains(listing, opened_label)

        self.submitted.counseling_method = CounselingMethod.REMOTE
        self.submitted.save(update_fields=["counseling_method"])
        remote_listing = self.http.get(
            reverse("admin_panel:training_progress"), {"cohort": "8"}
        )
        self.assertContains(remote_listing, "비대면")

        other = self.http.get(
            reverse("admin_panel:training_progress"), {"cohort": "9"}
        )
        other_row = other.context["rows"][0]
        self.assertEqual(
            {item["case"].case_number for item in other_row["record_cases"]},
            {"CASE-SUB-OTHER"},
        )
        self.assertContains(other, "CASE-SUB-OTHER")
        self.assertContains(other, "9기 사례만 표시합니다. 최종 제출은 사례의 기록 제출 시간으로 판단합니다.")
        self.assertNotContains(other, "CASE-SUB-DONE")
        self.assertNotContains(other, "8기 사례만 표시합니다.")


class CounselingExperienceMethodLabelTests(SimpleTestCase):
    def test_orders_remote_then_in_person_and_keeps_zero_hours(self):
        self.assertEqual(
            format_counseling_experience_method_label(
                in_person_minutes=7 * 60,
                remote_minutes=12 * 60,
            ),
            "비대면 12시간 · 대면 7시간",
        )
        self.assertEqual(
            format_counseling_experience_method_label(
                in_person_minutes=0,
                remote_minutes=0,
            ),
            "비대면 0시간 · 대면 0시간",
        )

    def test_unknown_minutes_stay_separate(self):
        self.assertEqual(
            format_counseling_experience_method_label(
                in_person_minutes=60,
                remote_minutes=120,
                unknown_minutes=180,
            ),
            "비대면 2시간 · 대면 1시간 · 방식 미확인 3시간",
        )


class AdminCounselingExperienceMethodListTests(TestCase):
    """수련생 목록의 상담자 경험 대면·비대면 구분.

    총시간 식은 그대로 두고, 완료 일지만 기존 방식 버킷으로 나눈다.
    """

    def setUp(self):
        self.admin = _user("method-admin@example.com", "방식관리", UserRole.ADMIN)
        self.supervisor = _user("method-sv@example.com", "방식수퍼", UserRole.SUPERVISOR)
        SupervisorProfile.objects.update_or_create(
            user=self.supervisor,
            defaults={"assigned_cohorts": [1, 2]},
        )
        self.admin_http = HttpClient()
        self.admin_http.force_login(self.admin)
        self.sv_http = HttpClient()
        self.sv_http.force_login(self.supervisor)

    def _lists(self, cohort):
        admin = self.admin_http.get(
            reverse("admin_panel:training_progress"), {"cohort": str(cohort)}
        )
        supervisor = self.sv_http.get(
            reverse("supervisor:training_progress"), {"cohort": str(cohort)}
        )
        self.assertEqual(admin.status_code, 200)
        self.assertEqual(supervisor.status_code, 200)
        return admin, supervisor

    def _row(self, admin_response, supervisor_response, counselor):
        admin_row = next(
            row
            for row in admin_response.context["rows"]
            if row["counselor"].pk == counselor.pk
        )
        supervisor_row = next(
            row
            for row in supervisor_response.context["rows"]
            if row["counselor"].pk == counselor.pk
        )
        self.assertEqual(admin_row["display"], supervisor_row["display"])
        self.assertEqual(admin_row["progress"], supervisor_row["progress"])
        enrollment = admin_row["enrollment"]
        individual = get_counselor_training_progress(
            counselor, training_enrollment=enrollment
        )
        for key in (
            "counseling_assigned_count",
            "journal_completed_count",
            "counseling_completed_minutes",
            "counseling_in_person_minutes",
            "counseling_remote_minutes",
            "counseling_unknown_minutes",
        ):
            self.assertEqual(admin_row["progress"][key], individual[key], key)
        return admin_row

    def _assert_split(self, row, response, *, label, method_label):
        progress = row["progress"]
        self.assertEqual(
            row["display"]["counseling_label"],
            f"{progress['counseling_assigned_count']}/{progress['journal_completed_count']}시간",
        )
        self.assertEqual(row["display"]["counseling_label"], label)
        self.assertEqual(
            progress["counseling_in_person_minutes"]
            + progress["counseling_remote_minutes"]
            + progress["counseling_unknown_minutes"],
            progress["counseling_completed_minutes"],
        )
        self.assertEqual(
            progress["counseling_completed_minutes"],
            progress["journal_completed_count"] * 60,
        )
        self.assertEqual(row["display"]["counseling_method_label"], method_label)
        self.assertContains(response, f"↳ {method_label}")
        detail = self.admin_http.get(
            reverse(
                "admin_panel:enrollment_training_progress_detail",
                kwargs={"enrollment_id": row["enrollment"].pk},
            )
        )
        self.assertEqual(detail.status_code, 200)
        self.assertNotContains(detail, "↳")

    def test_in_person_only_ignores_drafts_and_completed_appointments(self):
        counselor = _counselor("대면만", 1)
        case = _case(counselor, _client_user("대면내담"), "METH-IP", total_sessions=4)
        for number in range(1, 4):
            _journal(case, number, counseling_method=CounselingMethod.IN_PERSON)
        _journal(case, 4, is_draft=True, counseling_method=CounselingMethod.REMOTE)
        Appointment.objects.create(
            case=case,
            counselor=counselor,
            client=case.client,
            scheduled_at=timezone.now(),
            duration_minutes=50,
            status=AppointmentStatus.COMPLETED,
            session_number=4,
        )
        admin, supervisor = self._lists(1)
        row = self._row(admin, supervisor, counselor)
        self._assert_split(
            row,
            admin,
            label="4/3시간",
            method_label="비대면 0시간 · 대면 3시간",
        )
        self.assertContains(supervisor, "↳ 비대면 0시간 · 대면 3시간")

    def test_remote_snapshot_beats_in_person_case(self):
        counselor = _counselor("비대면만", 1)
        case = _case(counselor, _client_user("비대면내담"), "METH-RM", total_sessions=5)
        self.assertEqual(case.counseling_method, CounselingMethod.IN_PERSON)
        for number in range(1, 3):
            _journal(case, number, counseling_method=CounselingMethod.REMOTE)
        admin, supervisor = self._lists(1)
        row = self._row(admin, supervisor, counselor)
        self._assert_split(
            row,
            supervisor,
            label="5/2시간",
            method_label="비대면 2시간 · 대면 0시간",
        )

    def test_mixed_methods_sum_to_the_existing_total(self):
        counselor = _counselor("혼합", 1)
        in_person = _case(
            counselor, _client_user("혼합대면"), "METH-BOTH-IP", total_sessions=6
        )
        remote = _case(
            counselor, _client_user("혼합비대면"), "METH-BOTH-RM", total_sessions=6
        )
        Case.objects.filter(pk=remote.pk).update(
            counseling_method=CounselingMethod.REMOTE
        )
        for number in range(1, 3):
            _journal(in_person, number, counseling_method=CounselingMethod.IN_PERSON)
        _journal(in_person, 3, counseling_method=None)
        for number in range(1, 4):
            _journal(remote, number, counseling_method=CounselingMethod.REMOTE)
        admin, supervisor = self._lists(1)
        row = self._row(admin, supervisor, counselor)
        self._assert_split(
            row,
            admin,
            label="12/6시간",
            method_label="비대면 3시간 · 대면 3시간",
        )
        self.assertContains(supervisor, "↳ 비대면 3시간 · 대면 3시간")

    def test_no_recognized_sessions_show_zero_split(self):
        empty = _counselor("실적없음", 1)
        assigned_only = _counselor("일지없음", 1)
        _case(assigned_only, _client_user("일지없음내담"), "METH-NONE", total_sessions=10)
        admin, supervisor = self._lists(1)
        empty_row = self._row(admin, supervisor, empty)
        assigned_row = self._row(admin, supervisor, assigned_only)
        self._assert_split(
            empty_row,
            admin,
            label="0/0시간",
            method_label="비대면 0시간 · 대면 0시간",
        )
        self._assert_split(
            assigned_row,
            supervisor,
            label="10/0시간",
            method_label="비대면 0시간 · 대면 0시간",
        )

    def test_cohorts_keep_their_own_method_hours(self):
        counselor = _counselor("복기기수", 1)
        first = TrainingEnrollment.objects.get(counselor=counselor, cohort=1)
        first_case = _case(
            counselor, _client_user("1기내담"), "METH-C1", total_sessions=4
        )
        self.assertEqual(first_case.training_enrollment, first)
        for number in range(1, 3):
            _journal(first_case, number, counseling_method=CounselingMethod.IN_PERSON)
        second = TrainingEnrollment.objects.create(
            counselor=counselor,
            cohort=2,
            status=TrainingEnrollmentStatus.ACTIVE,
        )
        second_case = _linked_case(
            counselor, _client_user("2기내담"), "METH-C2", second
        )
        Case.objects.filter(pk=second_case.pk).update(
            counseling_method=CounselingMethod.REMOTE,
            total_sessions=4,
            remaining_sessions=0,
        )
        for number in range(1, 5):
            _journal(second_case, number, counseling_method=CounselingMethod.REMOTE)

        cohort_one, sv_one = self._lists(1)
        cohort_two, sv_two = self._lists(2)
        first_row = self._row(cohort_one, sv_one, counselor)
        second_row = self._row(cohort_two, sv_two, counselor)
        self._assert_split(
            first_row,
            cohort_one,
            label="4/2시간",
            method_label="비대면 0시간 · 대면 2시간",
        )
        self._assert_split(
            second_row,
            cohort_two,
            label="4/4시간",
            method_label="비대면 4시간 · 대면 0시간",
        )
        self.assertContains(sv_one, "↳ 비대면 0시간 · 대면 2시간")
        self.assertNotContains(sv_one, "비대면 4시간")
        self.assertContains(sv_two, "↳ 비대면 4시간 · 대면 0시간")
        self.assertNotContains(sv_two, "대면 2시간")

    def test_missing_session_method_uses_case_method_or_stays_unknown(self):
        legacy = _counselor("과거비대면", 1)
        legacy_case = _case(
            legacy, _client_user("과거내담"), "METH-LEG", total_sessions=1
        )
        Case.objects.filter(pk=legacy_case.pk).update(
            counseling_method=CounselingMethod.REMOTE
        )
        _journal(legacy_case, 1, counseling_method=None)

        unknown = _counselor("방식없음", 1)
        unknown_case = _case(
            unknown, _client_user("미확인내담"), "METH-UNK", total_sessions=2
        )
        Case.objects.filter(pk=unknown_case.pk).update(counseling_method="")
        _journal(unknown_case, 1, counseling_method=None)
        _journal(unknown_case, 2, counseling_method=CounselingMethod.IN_PERSON)

        admin, supervisor = self._lists(1)
        legacy_row = self._row(admin, supervisor, legacy)
        unknown_row = self._row(admin, supervisor, unknown)
        self._assert_split(
            legacy_row,
            admin,
            label="1/1시간",
            method_label="비대면 1시간 · 대면 0시간",
        )
        self.assertEqual(legacy_row["progress"]["counseling_unknown_minutes"], 0)
        self._assert_split(
            unknown_row,
            supervisor,
            label="2/2시간",
            method_label="비대면 0시간 · 대면 1시간 · 방식 미확인 1시간",
        )


def _linked_case(counselor, client, case_number, enrollment):
    application = CounselingApplication.objects.create(
        client=client,
        counseling_types=["진로상담"],
        reason="test",
        counseling_method=CounselingMethod.IN_PERSON,
        status=ApplicationStatus.IN_PROGRESS,
    )
    return Case.objects.create(
        application=application,
        client=client,
        counselor=counselor,
        case_number=case_number,
        status=CaseStatus.ACTIVE,
        counseling_method=CounselingMethod.IN_PERSON,
        training_enrollment=enrollment,
    )
