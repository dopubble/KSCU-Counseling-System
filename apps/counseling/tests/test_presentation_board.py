from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from apps.accounts.models import CounselorProfile, User, UserRole, UserStatus
from apps.counseling.models import (
    ApplicationStatus,
    Case,
    CasePresentationComment,
    CasePresentationPost,
    CounselingApplication,
    CounselingMethod,
)
from apps.counseling.forms import PRESENTATION_POST_CASE_OTHER
from apps.counseling.presentation_board import (
    default_presentation_post_title,
    format_presentation_comment_content,
)
from apps.counseling.training_certificate import own_case_supervision_post_count
from apps.counseling.training_progress import get_counselor_training_progress

MINIMAL_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/MediaBox[0 0 612 792]/Parent 2 0 R>>endobj\n"
    b"trailer<</Root 1 0 R>>\n"
    b"%%EOF\n"
)


class PresentationBoardTests(TestCase):
    def setUp(self):
        self.counselor_a = User.objects.create_user(
            email="presenter@example.com",
            password="pass",
            name="발표자",
            role=UserRole.COUNSELOR,
            status=UserStatus.ACTIVE,
        )
        self.counselor_b = User.objects.create_user(
            email="peer@example.com",
            password="pass",
            name="동기상담사",
            role=UserRole.COUNSELOR,
            status=UserStatus.ACTIVE,
        )
        self.other_cohort = User.objects.create_user(
            email="other@example.com",
            password="pass",
            name="타기수",
            role=UserRole.COUNSELOR,
            status=UserStatus.ACTIVE,
        )
        for user, cohort in (
            (self.counselor_a, 1),
            (self.counselor_b, 1),
            (self.other_cohort, 2),
        ):
            profile = user.counselor_profile
            profile.cohort = cohort
            profile.is_approved = True
            profile.save(update_fields=["cohort", "is_approved", "updated_at"])

        self.sample_file = SimpleUploadedFile(
            "report.pdf",
            MINIMAL_PDF,
            content_type="application/pdf",
        )

    def _create_post(self, **kwargs):
        kwargs.setdefault("cohort", 1)
        kwargs.setdefault("author", self.counselor_a)
        kwargs.setdefault("title", default_presentation_post_title("발표자"))
        kwargs.setdefault("file", self.sample_file)
        return CasePresentationPost.objects.create(**kwargs)

    def _owned_case(self, counselor, case_number, client_name="김내담자"):
        client_user = User.objects.create_user(
            email=f"{case_number.lower()}@example.com",
            password="pass",
            name=client_name,
            role=UserRole.CLIENT,
            status=UserStatus.ACTIVE,
        )
        application = CounselingApplication.objects.create(
            client=client_user,
            counseling_types=["진로상담"],
            reason="test",
            counseling_method=CounselingMethod.IN_PERSON,
            status=ApplicationStatus.IN_PROGRESS,
        )
        return Case.objects.create(
            application=application,
            client=client_user,
            counselor=counselor,
            case_number=case_number,
        )

    def _pdf(self, name="report.pdf"):
        return SimpleUploadedFile(name, MINIMAL_PDF, content_type="application/pdf")

    def test_cohort_peer_can_view_board(self):
        client = Client()
        client.force_login(self.counselor_b)
        response = client.get(reverse("counselor:presentation_board"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "사례발표 게시판")

    def test_other_cohort_cannot_access_foreign_post_file(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.other_cohort)
        response = client.get(
            reverse("counselor:presentation_board_post_file", args=[post.pk])
        )
        self.assertEqual(response.status_code, 403)

    def test_peer_get_post_file_requires_password(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_b)
        response = client.get(
            reverse("counselor:presentation_board_post_file", args=[post.pk])
        )
        self.assertEqual(response.status_code, 403)

    def test_peer_post_returns_encrypted_pdf(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_b)
        response = client.post(
            reverse("counselor:presentation_board_post_file", args=[post.pk]),
            {"file_password": "peer1234"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("attachment", response.get("Content-Disposition", ""))

    def test_post_file_xhr_error_returns_plain_text(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_b)
        response = client.post(
            reverse("counselor:presentation_board_post_file", args=[post.pk]),
            {"file_password": "ab"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("text/plain", response["Content-Type"])
        self.assertIn("4자", response.content.decode())

    def test_peer_get_comment_file_without_password(self):
        post = self._create_post()
        comment = CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_b,
            content="PDF 제출",
            file=SimpleUploadedFile(
                "concept.pdf",
                MINIMAL_PDF,
                content_type="application/pdf",
            ),
        )
        client = Client()
        client.force_login(self.counselor_a)
        response = client.get(
            reverse("counselor:presentation_board_comment_file", args=[comment.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("attachment", response.get("Content-Disposition", ""))
        body = b"".join(response.streaming_content)
        self.assertTrue(body.startswith(b"%PDF"))

    def test_author_sees_filename_download_button_on_detail(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_a)
        response = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "presentationBoardFileDownloadModal")
        self.assertContains(response, "data-bs-toggle=\"modal\"")
        self.assertContains(response, ".pdf")
        self.assertNotContains(
            response,
            f'href="{reverse("counselor:presentation_board_post_file", args=[post.pk])}"',
        )

    def test_author_get_post_file_requires_password(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_a)
        response = client.get(
            reverse("counselor:presentation_board_post_file", args=[post.pk])
        )
        self.assertEqual(response.status_code, 403)

    def test_admin_sees_filename_download_button_on_detail(self):
        post = self._create_post()
        admin = User.objects.create_user(
            email="admin@example.com",
            password="pass",
            name="관리자",
            role=UserRole.ADMIN,
            status=UserStatus.ACTIVE,
        )
        client = Client()
        client.force_login(admin)
        response = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
            + f"?cohort={post.cohort}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "presentationBoardFileDownloadModal")
        self.assertContains(response, ".pdf")
        self.assertNotContains(
            response,
            f'href="{reverse("counselor:presentation_board_post_file", args=[post.pk])}"',
        )

    def test_post_create_rejects_non_pdf(self):
        client = Client()
        client.force_login(self.counselor_a)
        hwp_file = SimpleUploadedFile(
            "report.hwp",
            b"hwp-content",
            content_type="application/octet-stream",
        )
        response = client.post(
            reverse("counselor:presentation_board_post_create"),
            {
                "cohort": "1",
                "title": default_presentation_post_title("발표자"),
                "content": "",
                "file": hwp_file,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CasePresentationPost.objects.count(), 0)

    def test_comment_create_rejects_unsupported_attachment(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_b)
        doc_file = SimpleUploadedFile(
            "concept.doc",
            b"doc-content",
            content_type="application/msword",
        )
        response = client.post(
            reverse("counselor:presentation_board_comment_create", args=[post.pk]),
            {
                "cohort": "1",
                "content": "개념화 제출",
                "file": doc_file,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CasePresentationComment.objects.count(), 0)

    def test_comment_create_accepts_hwp_attachment(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_b)
        hwp_file = SimpleUploadedFile(
            "concept.hwp",
            b"hwp-content",
            content_type="application/octet-stream",
        )
        response = client.post(
            reverse("counselor:presentation_board_comment_create", args=[post.pk]),
            {
                "cohort": "1",
                "content": "한글 제출",
                "file": hwp_file,
            },
        )
        self.assertEqual(response.status_code, 302)
        comment = CasePresentationComment.objects.get(post=post)
        self.assertTrue(comment.file.name.endswith("concept.hwp"))

    def test_comment_create_accepts_jpg_attachment(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_b)
        jpg_file = SimpleUploadedFile(
            "concept.jpg",
            b"\xff\xd8\xff\xd9",
            content_type="image/jpeg",
        )
        response = client.post(
            reverse("counselor:presentation_board_comment_create", args=[post.pk]),
            {
                "cohort": "1",
                "content": "이미지 제출",
                "file": jpg_file,
            },
        )
        self.assertEqual(response.status_code, 302)
        comment = CasePresentationComment.objects.get(post=post)
        self.assertTrue(comment.file.name.endswith("concept.jpg"))

    def test_new_post_has_no_stored_password_on_create(self):
        case = self._owned_case(self.counselor_a, "CASE-PRES-1")
        client = Client()
        client.force_login(self.counselor_a)
        response = client.post(
            reverse("counselor:presentation_board_post_create"),
            {
                "cohort": "1",
                "title": default_presentation_post_title("발표자"),
                "content": "",
                "case": str(case.pk),
                "file": self.sample_file,
            },
        )
        self.assertEqual(response.status_code, 302)
        post = CasePresentationPost.objects.get()
        self.assertEqual(post.file_password_hash, "")
        self.assertEqual(post.case_id, case.pk)

    def test_presenter_post_and_peer_comment(self):
        case = self._owned_case(self.counselor_a, "CASE-PRES-2")
        client = Client()
        client.force_login(self.counselor_a)
        response = client.post(
            reverse("counselor:presentation_board_post_create"),
            {
                "cohort": "1",
                "title": "임의로 바꾼 제목",
                "content": "",
                "case": str(case.pk),
                "file": self.sample_file,
            },
        )
        self.assertEqual(response.status_code, 302)
        post = CasePresentationPost.objects.get()
        self.assertRedirects(
            response,
            reverse("counselor:presentation_board_detail", args=[post.pk]),
        )
        self.assertEqual(post.cohort, 1)
        self.assertEqual(post.author_id, self.counselor_a.pk)
        self.assertEqual(post.title, default_presentation_post_title("발표자"))
        self.assertEqual(post.file_password_hash, "")

        client.force_login(self.counselor_b)
        comment_file = SimpleUploadedFile(
            "concept.pdf",
            MINIMAL_PDF,
            content_type="application/pdf",
        )
        response = client.post(
            reverse("counselor:presentation_board_comment_create", args=[post.pk]),
            {
                "cohort": "1",
                "content": "개념화 제출",
                "file": comment_file,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(
            response,
            reverse("counselor:presentation_board_detail", args=[post.pk]),
        )
        self.assertEqual(CasePresentationComment.objects.filter(post=post).count(), 1)

    def test_post_modal_shows_auto_title_readonly(self):
        client = Client()
        client.force_login(self.counselor_a)
        response = client.get(reverse("counselor:presentation_board"))
        self.assertEqual(response.status_code, 200)
        expected_title = default_presentation_post_title("발표자")
        self.assertContains(response, expected_title)
        self.assertContains(response, 'id="presentationPostTitle"')
        self.assertContains(response, "readonly")

    def test_detail_page_peer_sees_comment_form(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_b)
        response = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, post.title)
        self.assertContains(response, "[사례개념화 연습] 댓글달기")
        self.assertContains(response, "간단한 코멘트")
        self.assertContains(response, "파일 첨부")
        self.assertContains(response, "placeholder=\"간단한 코멘트를 입력해 주세요. (선택)\"")
        self.assertNotContains(response, "1. 호소문제")
        self.assertContains(response, "presentationBoardFileDownloadModal")

    def test_peer_can_comment_without_file(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_b)
        response = client.post(
            reverse("counselor:presentation_board_comment_create", args=[post.pk]),
            {
                "cohort": "1",
                "content": "간단한 피드백입니다.",
            },
        )
        self.assertEqual(response.status_code, 302)
        comment = CasePresentationComment.objects.get(post=post)
        self.assertFalse(comment.file)
        self.assertEqual(comment.content, "간단한 피드백입니다.")

    def test_comment_requires_content_or_file(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_b)
        response = client.post(
            reverse("counselor:presentation_board_comment_create", args=[post.pk]),
            {"cohort": "1", "content": ""},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CasePresentationComment.objects.filter(post=post).count(), 0)

    def test_author_can_edit_own_comment_content(self):
        post = self._create_post()
        comment = CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_b,
            content="수정 전 코멘트",
        )
        client = Client()
        client.force_login(self.counselor_b)
        response = client.post(
            reverse("counselor:presentation_board_comment_edit", args=[comment.pk]),
            {"content": "수정 후 코멘트"},
        )
        self.assertEqual(response.status_code, 302)
        comment.refresh_from_db()
        self.assertEqual(comment.content, "수정 후 코멘트")

    def test_author_can_replace_comment_file(self):
        post = self._create_post()
        comment = CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_b,
            content="PDF 교체",
            file=SimpleUploadedFile(
                "old.pdf",
                MINIMAL_PDF,
                content_type="application/pdf",
            ),
        )
        client = Client()
        client.force_login(self.counselor_b)
        response = client.post(
            reverse("counselor:presentation_board_comment_edit", args=[comment.pk]),
            {
                "content": "PDF 교체",
                "file": SimpleUploadedFile(
                    "new.pdf",
                    MINIMAL_PDF,
                    content_type="application/pdf",
                ),
            },
        )
        self.assertEqual(response.status_code, 302)
        comment.refresh_from_db()
        self.assertTrue(comment.file.name.endswith("new.pdf"))

    def test_peer_cannot_edit_others_comment(self):
        post = self._create_post()
        comment = CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_b,
            content="동기 댓글",
        )
        client = Client()
        client.force_login(self.counselor_a)
        response = client.post(
            reverse("counselor:presentation_board_comment_edit", args=[comment.pk]),
            {"content": "발표자가 수정 시도"},
        )
        self.assertEqual(response.status_code, 403)
        comment.refresh_from_db()
        self.assertEqual(comment.content, "동기 댓글")

    def test_detail_shows_edit_button_for_own_comment_only(self):
        post = self._create_post()
        comment = CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_b,
            content="내 댓글",
        )
        client = Client()
        client.force_login(self.counselor_b)
        response = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "presentation-comment-edit-btn")
        self.assertContains(
            response,
            reverse("counselor:presentation_board_comment_edit", args=[comment.pk]),
        )

        client.force_login(self.counselor_a)
        response = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "presentation-comment-edit-btn")

    def test_edit_requires_content_or_file(self):
        post = self._create_post()
        comment = CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_b,
            content="내용만",
        )
        client = Client()
        client.force_login(self.counselor_b)
        response = client.post(
            reverse("counselor:presentation_board_comment_edit", args=[comment.pk]),
            {"content": ""},
        )
        self.assertEqual(response.status_code, 302)
        comment.refresh_from_db()
        self.assertEqual(comment.content, "내용만")

    def test_detail_shows_full_comment_content(self):
        post = self._create_post()
        body = "사례개념화 코멘트 — 전체 내용이 보여야 합니다."
        CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_b,
            content=body,
        )
        client = Client()
        client.force_login(self.counselor_a)
        response = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, body)
        self.assertNotContains(response, "…")

    def test_comment_file_download_link_has_no_password_modal(self):
        post = self._create_post()
        comment = CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_b,
            content="PDF 제출",
            file=SimpleUploadedFile(
                "concept.pdf",
                MINIMAL_PDF,
                content_type="application/pdf",
            ),
        )
        client = Client()
        client.force_login(self.counselor_a)
        response = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            reverse("counselor:presentation_board_comment_file", args=[comment.pk]),
        )

    def test_detail_comment_accordion_and_participation(self):
        post = self._create_post()
        CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_b,
            content="호소문제\n내용",
        )
        client = Client()
        client.force_login(self.counselor_a)
        response = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "내용 보기")
        self.assertContains(response, "presentation-comment-collapse")
        self.assertContains(response, "동기 제출 현황")

    def test_format_presentation_comment_highlights_sections(self):
        rendered = str(
            format_presentation_comment_content("1. 호소문제\n\n2. 촉발요인\n일반 내용")
        )
        self.assertIn("presentation-comment-section-label", rendered)
        self.assertIn("1. 호소문제", rendered)

    def test_detail_page_author_can_comment(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_a)
        response = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "[사례개념화 연습] 댓글달기")

    def test_author_comment_not_counted_in_peer_submission(self):
        post = self._create_post()
        CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_a,
            content="발표자 메모",
        )
        client = Client()
        client.force_login(self.counselor_a)
        response = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "1건")
        self.assertContains(response, "동기 제출 현황")
        self.assertContains(response, ">0<")
        self.assertContains(response, "/ 1명")

    def test_presenter_can_comment_on_own_post(self):
        post = self._create_post()
        client = Client()
        client.force_login(self.counselor_a)
        response = client.post(
            reverse("counselor:presentation_board_comment_create", args=[post.pk]),
            {
                "cohort": "1",
                "content": "발표자 자체 메모",
            },
        )
        self.assertEqual(response.status_code, 302)
        comment = CasePresentationComment.objects.get(post=post)
        self.assertEqual(comment.author_id, self.counselor_a.pk)
        self.assertEqual(comment.content, "발표자 자체 메모")

    def test_list_shows_table_not_accordion(self):
        self._create_post()
        client = Client()
        client.force_login(self.counselor_b)
        response = client.get(reverse("counselor:presentation_board"))
        self.assertContains(response, "presentation-board-table")

    def test_form_template_download(self):
        client = Client()
        client.force_login(self.counselor_a)
        response = client.get(
            reverse(
                "counselor:presentation_board_form_download",
                args=["supervision_report"],
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response.get("Content-Disposition", ""))

    def test_encrypt_pdf_bytes_unit(self):
        import io

        import pikepdf

        from apps.counseling.presentation_pdf_encrypt import encrypt_pdf_bytes

        encrypted = encrypt_pdf_bytes(MINIMAL_PDF, "pdf1234")
        with pikepdf.open(io.BytesIO(encrypted), password="pdf1234") as pdf:
            self.assertGreaterEqual(len(pdf.pages), 1)

    def test_supervisor_can_view_all_cohort_posts(self):
        post_c1 = self._create_post(cohort=1)
        post_c2 = self._create_post(
            cohort=2,
            author=self.other_cohort,
            title=default_presentation_post_title("타기수"),
        )
        supervisor = User.objects.create_user(
            email="supervisor@example.com",
            password="pass",
            name="수퍼바이저",
            role=UserRole.SUPERVISOR,
            status=UserStatus.ACTIVE,
        )
        client = Client()
        client.force_login(supervisor)
        response = client.get(reverse("counselor:presentation_board"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, post_c1.title)
        self.assertContains(response, post_c2.title)
        self.assertContains(response, "presentationBoardSelectAll")
        self.assertContains(response, "선택 항목 일괄 다운로드 (ZIP)")

    def test_supervisor_can_comment_on_post(self):
        post = self._create_post()
        supervisor = User.objects.create_user(
            email="supervisor2@example.com",
            password="pass",
            name="수퍼바이저2",
            role=UserRole.SUPERVISOR,
            status=UserStatus.ACTIVE,
        )
        client = Client()
        client.force_login(supervisor)
        response = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "[사례개념화 연습] 댓글달기")

        response = client.post(
            reverse("counselor:presentation_board_comment_create", args=[post.pk]),
            {"cohort": "1", "content": "수퍼바이저 피드백"},
        )
        self.assertEqual(response.status_code, 302)
        comment = CasePresentationComment.objects.get(post=post)
        self.assertEqual(comment.author_id, supervisor.pk)
        self.assertEqual(comment.content, "수퍼바이저 피드백")

    def test_bulk_zip_download_returns_password_protected_archive(self):
        import io
        import zipfile

        import pyzipper

        post_a = self._create_post()
        post_b = self._create_post(
            author=self.counselor_b,
            title=default_presentation_post_title("동기상담사"),
        )
        client = Client()
        client.force_login(self.counselor_b)
        response = client.post(
            reverse("counselor:presentation_board_bulk_download"),
            {
                "post_ids": [str(post_a.pk), str(post_b.pk)],
                "file_password": "zip1234",
                "cohort": "1",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertIn("attachment", response.get("Content-Disposition", ""))

        with pyzipper.ZipFile(io.BytesIO(response.content)) as archive:
            archive.setpassword(b"zip1234")
            names = archive.namelist()
            self.assertEqual(len(names), 2)
            for name in names:
                data = archive.read(name)
                self.assertTrue(data.startswith(b"%PDF"))

        with zipfile.ZipFile(io.BytesIO(response.content)) as plain_archive:
            with self.assertRaises(RuntimeError):
                plain_archive.read(plain_archive.namelist()[0])

    def test_bulk_zip_download_korean_filenames_include_both_posts(self):
        import io

        import pyzipper

        self.counselor_a.name = "신영화"
        self.counselor_a.save(update_fields=["name"])
        self.counselor_b.name = "한진이"
        self.counselor_b.save(update_fields=["name"])

        post_shin = self._create_post(
            author=self.counselor_a,
            title="[사례발표] 신영화-수퍼비전보고서",
            file=SimpleUploadedFile(
                "한기상전문상담사_사례발표보고서이_옥.pdf",
                MINIMAL_PDF,
                content_type="application/pdf",
            ),
        )
        post_han = CasePresentationPost.objects.create(
            cohort=1,
            author=self.counselor_b,
            title="[사례발표] 한진이-수퍼비전보고서",
            file=SimpleUploadedFile(
                "한기상전문상담사_사례발표보고서_홍O서님.pdf",
                MINIMAL_PDF,
                content_type="application/pdf",
            ),
        )
        client = Client()
        client.force_login(self.counselor_b)
        response = client.post(
            reverse("counselor:presentation_board_bulk_download"),
            {
                "post_ids": [str(post_shin.pk), str(post_han.pk)],
                "file_password": "zip1234",
                "cohort": "1",
            },
        )
        self.assertEqual(response.status_code, 200)
        with pyzipper.ZipFile(io.BytesIO(response.content)) as archive:
            archive.setpassword(b"zip1234")
            names = archive.namelist()
            self.assertEqual(len(names), 2)
            joined = "\n".join(names)
            self.assertIn("신영화", joined)
            self.assertIn("한진이", joined)

    def test_bulk_zip_download_errors_when_selected_file_missing(self):
        post_a = self._create_post()
        post_b = self._create_post(
            author=self.counselor_b,
            title=default_presentation_post_title("동기상담사"),
        )
        post_b.file.storage.delete(post_b.file.name)

        client = Client()
        client.force_login(self.counselor_b)
        response = client.post(
            reverse("counselor:presentation_board_bulk_download"),
            {
                "post_ids": [str(post_a.pk), str(post_b.pk)],
                "file_password": "zip1234",
                "cohort": "1",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("동기상담사", response.content.decode())

    def test_bulk_download_xhr_error_returns_plain_text(self):
        client = Client()
        client.force_login(self.counselor_b)
        response = client.post(
            reverse("counselor:presentation_board_bulk_download"),
            {
                "post_ids": [],
                "file_password": "zip1234",
                "cohort": "1",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("text/plain", response["Content-Type"])
        self.assertIn("선택", response.content.decode())

    def test_bulk_download_rejects_foreign_cohort_post(self):
        post = self._create_post(cohort=2, author=self.other_cohort)
        client = Client()
        client.force_login(self.counselor_a)
        response = client.post(
            reverse("counselor:presentation_board_bulk_download"),
            {
                "post_ids": [str(post.pk)],
                "file_password": "zip1234",
                "cohort": "1",
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_restore_presentation_post_file_at_existing_storage_path(self):
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from django.conf import settings
        from django.core.management import call_command

        post = self._create_post()
        storage_name = post.file.name
        post.file.storage.delete(storage_name)
        self.assertFalse(post.file.storage.exists(storage_name))

        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "restored.pdf"
            source.write_bytes(MINIMAL_PDF)
            out = StringIO()
            call_command(
                "restore_presentation_post_file",
                "--author-name",
                "발표자",
                "--source",
                str(source),
                stdout=out,
            )

        self.assertTrue(post.file.storage.exists(storage_name))
        restored = Path(settings.MEDIA_ROOT) / storage_name
        self.assertEqual(restored.read_bytes(), MINIMAL_PDF)

    def test_create_form_lists_only_own_cases_with_masked_name(self):
        own = self._owned_case(self.counselor_a, "CASE-OWN", client_name="김내담자")
        other = self._owned_case(self.counselor_b, "CASE-OTHER", client_name="박다른사람")
        client = Client()
        client.force_login(self.counselor_a)
        response = client.get(reverse("counselor:presentation_board"))
        self.assertContains(response, "CASE-OWN · 김**자 · 진로상담")
        self.assertContains(response, str(own.pk))
        self.assertContains(response, "기타")
        self.assertNotContains(response, "김내담자")
        self.assertNotContains(response, "CASE-OTHER")
        self.assertNotContains(response, str(other.pk))
        self.assertNotContains(response, "박다른사람")
        body = response.content.decode()
        self.assertLess(body.index(str(own.pk)), body.index(f'value="{PRESENTATION_POST_CASE_OTHER}"'))
        self.assertLess(
            body.index(f'value="{PRESENTATION_POST_CASE_OTHER}"'),
            body.index(">기타</option>"),
        )

    def test_create_rejects_another_counselors_case(self):
        other = self._owned_case(self.counselor_b, "CASE-NOT-MINE")
        client = Client()
        client.force_login(self.counselor_a)
        response = client.post(
            reverse("counselor:presentation_board_post_create"),
            {
                "cohort": "1",
                "title": "도용",
                "content": "남기지 않음",
                "case": str(other.pk),
                "file": self._pdf(),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CasePresentationPost.objects.count(), 0)

    def test_create_requires_own_case(self):
        client = Client()
        client.force_login(self.counselor_a)
        response = client.post(
            reverse("counselor:presentation_board_post_create"),
            {
                "cohort": "1",
                "title": "사례없음",
                "content": "저장되지 않음",
                "file": self._pdf("missing-case.pdf"),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CasePresentationPost.objects.count(), 0)

    def test_create_with_other_saves_unlinked_post(self):
        self._owned_case(self.counselor_a, "CASE-OTHER-OPT")
        client = Client()
        client.force_login(self.counselor_a)
        response = client.post(
            reverse("counselor:presentation_board_post_create"),
            {
                "cohort": "1",
                "title": "무시되는 제목",
                "content": "기타 본문",
                "case": PRESENTATION_POST_CASE_OTHER,
                "file": self._pdf("other.pdf"),
            },
        )
        self.assertEqual(response.status_code, 302)
        post = CasePresentationPost.objects.get()
        self.assertIsNone(post.case_id)
        self.assertEqual(post.title, default_presentation_post_title("발표자"))
        self.assertEqual(post.content, "기타 본문")
        self.assertTrue(post.file)
        detail = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertContains(detail, "담당 사례가 연결되지 않은 게시글입니다.")
        self.assertContains(detail, "필요한 경우 담당 사례를 연결해 주세요.")

    def test_other_post_counts_toward_existing_training_credit(self):
        self._owned_case(self.counselor_a, "CASE-CREDIT")
        client = Client()
        client.force_login(self.counselor_a)
        before = get_counselor_training_progress(self.counselor_a)
        self.assertEqual(before["case_report_submitted_count"], 0)
        self.assertEqual(own_case_supervision_post_count(self.counselor_a, cohort=1), 0)

        response = client.post(
            reverse("counselor:presentation_board_post_create"),
            {
                "cohort": "1",
                "title": default_presentation_post_title("발표자"),
                "content": "",
                "case": PRESENTATION_POST_CASE_OTHER,
                "file": self._pdf("credit.pdf"),
            },
        )
        self.assertEqual(response.status_code, 302)
        post = CasePresentationPost.objects.get()
        self.assertIsNone(post.case_id)

        progress = get_counselor_training_progress(self.counselor_a)
        self.assertEqual(progress["case_report_required_count"], 1)
        self.assertEqual(progress["case_report_submitted_count"], 1)
        self.assertEqual(own_case_supervision_post_count(self.counselor_a, cohort=1), 1)

    def test_create_allows_multiple_posts_for_same_case(self):
        case = self._owned_case(self.counselor_a, "CASE-ONCE")
        client = Client()
        client.force_login(self.counselor_a)
        first = client.post(
            reverse("counselor:presentation_board_post_create"),
            {
                "cohort": "1",
                "title": "첫번째",
                "content": "첫번째",
                "case": str(case.pk),
                "file": self._pdf("first.pdf"),
            },
        )
        self.assertEqual(first.status_code, 302)
        self.assertEqual(CasePresentationPost.objects.filter(case=case).count(), 1)
        second = client.post(
            reverse("counselor:presentation_board_post_create"),
            {
                "cohort": "1",
                "title": "두번째",
                "content": "두번째",
                "case": str(case.pk),
                "file": self._pdf("second.pdf"),
            },
        )
        self.assertEqual(second.status_code, 302)
        posts = CasePresentationPost.objects.filter(case=case).order_by("created_at")
        self.assertEqual(posts.count(), 2)
        self.assertEqual([post.content for post in posts], ["첫번째", "두번째"])
        self.assertEqual({post.author_id for post in posts}, {self.counselor_a.pk})

    def test_legacy_null_posts_remain_and_author_can_link_own_case(self):
        post = self._create_post(content="기존 본문", title="기존 제목")
        comment = CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_b,
            content="기존 댓글",
        )
        another = self._create_post(
            title="또다른 기존 글",
            content="유지",
            file=self._pdf("legacy.pdf"),
        )
        self.assertIsNone(post.case_id)
        self.assertIsNone(another.case_id)

        case = self._owned_case(self.counselor_a, "CASE-LINK", client_name="연결내담")
        client = Client()
        client.force_login(self.counselor_a)
        detail = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertContains(detail, "담당 사례가 연결되지 않은 게시글입니다.")
        self.assertContains(detail, "필요한 경우 담당 사례를 연결해 주세요.")
        self.assertContains(detail, "CASE-LINK · 연**담 · 진로상담")

        response = client.post(
            reverse("counselor:presentation_board_post_case", args=[post.pk]),
            {"case": str(case.pk)},
        )
        self.assertRedirects(
            response,
            reverse("counselor:presentation_board_detail", args=[post.pk]),
        )
        post.refresh_from_db()
        another.refresh_from_db()
        comment.refresh_from_db()
        self.assertEqual(post.case_id, case.pk)
        self.assertEqual(post.title, "기존 제목")
        self.assertEqual(post.content, "기존 본문")
        self.assertEqual(post.author_id, self.counselor_a.pk)
        self.assertEqual(post.cohort, 1)
        self.assertTrue(post.file)
        self.assertEqual(comment.content, "기존 댓글")
        self.assertEqual(comment.post_id, post.pk)
        self.assertIsNone(another.case_id)
        self.assertEqual(another.title, "또다른 기존 글")
        self.assertEqual(another.content, "유지")

        linked = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertNotContains(
            linked,
            "담당 사례가 연결되지 않은 게시글입니다.",
        )
        self.assertContains(linked, f'value="{case.pk}" selected')

    def test_author_cannot_link_another_counselors_case(self):
        post = self._create_post(content="기존")
        other = self._owned_case(self.counselor_b, "CASE-FOREIGN")
        client = Client()
        client.force_login(self.counselor_a)
        response = client.post(
            reverse("counselor:presentation_board_post_case", args=[post.pk]),
            {"case": str(other.pk)},
        )
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        self.assertIsNone(post.case_id)

    def test_other_counselor_cannot_link_case_on_someone_elses_post(self):
        post = self._create_post()
        own_for_peer = self._owned_case(self.counselor_b, "CASE-PEER")
        client = Client()
        client.force_login(self.counselor_b)
        detail = client.get(
            reverse("counselor:presentation_board_detail", args=[post.pk])
        )
        self.assertNotContains(detail, "담당 사례가 연결되지 않은 게시글입니다.")
        response = client.post(
            reverse("counselor:presentation_board_post_case", args=[post.pk]),
            {"case": str(own_for_peer.pk)},
        )
        self.assertEqual(response.status_code, 403)
        post.refresh_from_db()
        self.assertIsNone(post.case_id)

    def test_null_legacy_posts_can_share_a_linked_case(self):
        first = self._create_post(title="레거시1", content="하나", file=self._pdf("a.pdf"))
        second = self._create_post(title="레거시2", content="둘", file=self._pdf("b.pdf"))
        case = self._owned_case(self.counselor_a, "CASE-SHARED")
        client = Client()
        client.force_login(self.counselor_a)
        for post in (first, second):
            response = client.post(
                reverse("counselor:presentation_board_post_case", args=[post.pk]),
                {"case": str(case.pk)},
            )
            self.assertRedirects(
                response,
                reverse("counselor:presentation_board_detail", args=[post.pk]),
            )
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.case_id, case.pk)
        self.assertEqual(second.case_id, case.pk)
        self.assertEqual(first.title, "레거시1")
        self.assertEqual(second.content, "둘")

    def test_author_can_edit_content_and_keep_existing_file(self):
        case = self._owned_case(self.counselor_a, "CASE-EDIT")
        post = self._create_post(
            case=case,
            title=default_presentation_post_title("발표자"),
            content="원래 본문",
            file=self._pdf("keep.pdf"),
        )
        comment = CasePresentationComment.objects.create(
            post=post,
            author=self.counselor_b,
            content="기존 개념화",
        )
        created_at = post.created_at
        original_name = post.file.name
        original_bytes = post.file.read()
        client = Client()
        client.force_login(self.counselor_a)
        detail = client.get(reverse("counselor:presentation_board_detail", args=[post.pk]))
        self.assertContains(detail, "게시글 수정")
        self.assertContains(detail, "게시글 삭제")

        response = client.post(
            reverse("counselor:presentation_board_post_edit", args=[post.pk]),
            {
                "title": "바뀌면 안 되는 제목",
                "content": "수정된 본문",
                "case": "",
            },
        )
        self.assertRedirects(
            response,
            reverse("counselor:presentation_board_detail", args=[post.pk]),
        )
        post.refresh_from_db()
        comment.refresh_from_db()
        self.assertEqual(post.content, "수정된 본문")
        self.assertEqual(post.title, default_presentation_post_title("발표자"))
        self.assertEqual(post.case_id, case.pk)
        self.assertEqual(post.author_id, self.counselor_a.pk)
        self.assertEqual(post.cohort, 1)
        self.assertEqual(post.created_at, created_at)
        self.assertEqual(post.file.name, original_name)
        post.file.open("rb")
        self.assertEqual(post.file.read(), original_bytes)
        post.file.close()
        self.assertEqual(comment.content, "기존 개념화")
        self.assertEqual(comment.post_id, post.pk)
        self.assertEqual(CasePresentationComment.objects.filter(post=post).count(), 1)

    def test_author_can_replace_post_file(self):
        post = self._create_post(content="파일교체", file=self._pdf("old.pdf"))
        old_name = post.file.name
        client = Client()
        client.force_login(self.counselor_a)
        replacement = SimpleUploadedFile(
            "new.pdf",
            MINIMAL_PDF + b"\n%replaced\n",
            content_type="application/pdf",
        )
        response = client.post(
            reverse("counselor:presentation_board_post_edit", args=[post.pk]),
            {"content": "파일교체", "file": replacement},
        )
        self.assertRedirects(
            response,
            reverse("counselor:presentation_board_detail", args=[post.pk]),
        )
        post.refresh_from_db()
        self.assertNotEqual(post.file.name, old_name)
        self.assertFalse(post.file.storage.exists(old_name))
        post.file.open("rb")
        self.assertEqual(post.file.read(), MINIMAL_PDF + b"\n%replaced\n")
        post.file.close()
        self.assertEqual(post.content, "파일교체")

    def test_peer_cannot_edit_someone_elses_post(self):
        post = self._create_post(content="원본")
        client = Client()
        client.force_login(self.counselor_b)
        detail = client.get(reverse("counselor:presentation_board_detail", args=[post.pk]))
        self.assertNotContains(detail, "게시글 수정")
        response = client.post(
            reverse("counselor:presentation_board_post_edit", args=[post.pk]),
            {"content": "가로채기"},
        )
        self.assertEqual(response.status_code, 403)
        post.refresh_from_db()
        self.assertEqual(post.content, "원본")

    def test_edit_keeps_training_credit_and_rejects_non_pdf(self):
        case = self._owned_case(self.counselor_a, "CASE-EDIT-CREDIT")
        post = self._create_post(case=case, content="실적", file=self._pdf("credit.pdf"))
        before = get_counselor_training_progress(self.counselor_a)
        before_posts = own_case_supervision_post_count(self.counselor_a, cohort=1)
        client = Client()
        client.force_login(self.counselor_a)
        rejected = client.post(
            reverse("counselor:presentation_board_post_edit", args=[post.pk]),
            {
                "content": "실적 유지",
                "file": SimpleUploadedFile(
                    "note.txt",
                    b"not-a-pdf",
                    content_type="text/plain",
                ),
            },
        )
        self.assertEqual(rejected.status_code, 302)
        post.refresh_from_db()
        self.assertEqual(post.content, "실적")
        self.assertTrue(post.file)
        self.assertTrue(post.file.storage.exists(post.file.name))

        edited = client.post(
            reverse("counselor:presentation_board_post_edit", args=[post.pk]),
            {"content": "실적 유지"},
        )
        self.assertRedirects(
            edited,
            reverse("counselor:presentation_board_detail", args=[post.pk]),
        )
        post.refresh_from_db()
        self.assertEqual(post.content, "실적 유지")
        self.assertEqual(post.case_id, case.pk)
        after = get_counselor_training_progress(self.counselor_a)
        self.assertEqual(
            after["case_report_submitted_count"],
            before["case_report_submitted_count"],
        )
        self.assertEqual(
            own_case_supervision_post_count(self.counselor_a, cohort=1),
            before_posts,
        )
