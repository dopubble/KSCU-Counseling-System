"""비활동 60분 세션 만료와 자동 조회에 의한 연장 방지."""

from datetime import timedelta

from django.conf import settings
from django.contrib.sessions.models import Session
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


class DeleteSessionDuringResponseMiddleware:
    """다른 탭 로그아웃처럼, 응답 직전에 세션 행을 지운다."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        session_key = getattr(getattr(request, "session", None), "session_key", None)
        if session_key:
            Session.objects.filter(session_key=session_key).delete()
        return response


def _middleware_deleting_session():
    middleware = list(settings.MIDDLEWARE)
    index = middleware.index("apps.accounts.middleware.SessionIdleRefreshMiddleware")
    middleware.insert(
        index + 1,
        "apps.accounts.tests.test_session_idle_timeout.DeleteSessionDuringResponseMiddleware",
    )
    return middleware


def _user(email, name, role):
    return User.objects.create_user(
        email=email,
        password="Testpass1234",
        name=name,
        role=role,
        status=UserStatus.ACTIVE,
    )


class SessionIdleTimeoutTests(TestCase):
    def setUp(self):
        self.admin = _user("admin-session@example.com", "관리자", UserRole.ADMIN)
        self.supervisor = _user(
            "supervisor-session@example.com", "수퍼바이저", UserRole.SUPERVISOR
        )
        self.counselor = _user(
            "counselor-session@example.com", "상담사", UserRole.COUNSELOR
        )
        CounselorProfile.objects.update_or_create(
            user=self.counselor,
            defaults={"cohort": 1, "is_approved": True},
        )
        self.client_user = _user("client-session@example.com", "내담자", UserRole.CLIENT)
        application = CounselingApplication.objects.create(
            client=self.client_user,
            counseling_types=["진로상담"],
            reason="session-test",
            counseling_method=CounselingMethod.IN_PERSON,
            status=ApplicationStatus.IN_PROGRESS,
        )
        self.case = Case.objects.create(
            application=application,
            client=self.client_user,
            counselor=self.counselor,
            case_number="SESSION-001",
            status=CaseStatus.ACTIVE,
            counseling_method=CounselingMethod.IN_PERSON,
            total_sessions=8,
            remaining_sessions=8,
        )
        self.role_pages = (
            (self.admin, "admin_panel:dashboard"),
            (self.supervisor, "supervisor:dashboard"),
            (self.counselor, "counselor:dashboard"),
            (self.client_user, "client:dashboard"),
        )

    def _login(self, user):
        client = Client()
        client.force_login(user)
        return client

    def _session_row(self, client):
        return Session.objects.get(session_key=client.session.session_key)

    def _set_expiry(self, client, when):
        row = self._session_row(client)
        row.expire_date = when
        row.save(update_fields=["expire_date"])
        return row.expire_date

    def _assert_logged_in(self, client, url_name):
        response = client.get(reverse(url_name))
        self.assertEqual(response.status_code, 200)

    def _assert_logged_out(self, client, url_name):
        response = client.get(reverse(url_name))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])

    def test_session_cookie_age_is_sixty_minutes(self):
        self.assertEqual(settings.SESSION_COOKIE_AGE, 3600)
        self.assertFalse(settings.SESSION_SAVE_EVERY_REQUEST)
        self.assertFalse(getattr(settings, "SESSION_EXPIRE_AT_BROWSER_CLOSE", False))

        client = Client()
        response = client.post(
            reverse("accounts:login"),
            {"username": self.counselor.email, "password": "Testpass1234"},
        )
        self.assertEqual(response.status_code, 302)
        cookie = response.cookies[settings.SESSION_COOKIE_NAME]
        self.assertEqual(int(cookie["max-age"]), 3600)

    def test_page_navigation_renews_expiry_for_every_role(self):
        for user, url_name in self.role_pages:
            with self.subTest(role=user.role):
                client = self._login(user)
                shortened = self._set_expiry(
                    client, timezone.now() + timedelta(minutes=10)
                )
                response = client.get(reverse(url_name))
                self.assertEqual(response.status_code, 200)
                renewed = self._session_row(client).expire_date
                self.assertGreater(renewed, shortened + timedelta(minutes=30))
                self.assertGreater(renewed, timezone.now() + timedelta(minutes=50))
                cookie = response.cookies.get(settings.SESSION_COOKIE_NAME)
                self.assertIsNotNone(cookie)
                self.assertEqual(int(cookie["max-age"]), 3600)

    def test_save_request_renews_expiry(self):
        client = self._login(self.counselor)
        shortened = self._set_expiry(client, timezone.now() + timedelta(minutes=10))
        response = client.post(
            reverse("counselor:case_chat_send", kwargs={"pk": self.case.pk}),
            data='{"body": "저장 요청 세션 확인"}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        renewed = self._session_row(client).expire_date
        self.assertGreater(renewed, shortened + timedelta(minutes=30))

    def test_idle_session_expires_without_waiting_sixty_minutes(self):
        client = self._login(self.counselor)
        self._set_expiry(client, timezone.now() - timedelta(seconds=1))
        self._assert_logged_out(client, "counselor:dashboard")

    def test_chat_polling_does_not_renew_expiry(self):
        counselor_client = self._login(self.counselor)
        client_http = self._login(self.client_user)
        poll_urls = (
            (
                counselor_client,
                reverse("counselor:case_chat_unread", kwargs={"pk": self.case.pk}),
            ),
            (
                counselor_client,
                reverse("counselor:case_chat_messages", kwargs={"pk": self.case.pk}),
            ),
            (
                client_http,
                reverse("client:case_chat_unread", kwargs={"pk": self.case.pk}),
            ),
            (
                client_http,
                reverse("client:case_chat_messages", kwargs={"pk": self.case.pk}),
            ),
        )
        for http, url in poll_urls:
            with self.subTest(url=url):
                shortened = timezone.now() + timedelta(minutes=10)
                self._set_expiry(http, shortened)
                before = self._session_row(http).expire_date
                response = http.get(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertEqual(response.status_code, 200)
                after = self._session_row(http).expire_date
                self.assertEqual(after, before)
                self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)

    def test_expired_poll_does_not_restore_login(self):
        client = self._login(self.counselor)
        session_key = client.session.session_key
        self._set_expiry(client, timezone.now() - timedelta(seconds=1))
        poll = client.get(
            reverse("counselor:case_chat_unread", kwargs={"pk": self.case.pk}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(poll.status_code, 302)
        self.assertIn(reverse("accounts:login"), poll["Location"])
        self._assert_logged_out(client, "counselor:dashboard")
        self.assertFalse(
            Session.objects.filter(session_key=session_key)
            .exclude(expire_date__lt=timezone.now())
            .exists()
            and "_auth_user_id" in client.session
        )

    def test_manual_logout_clears_session(self):
        client = self._login(self.counselor)
        session_key = client.session.session_key
        response = client.get(reverse("accounts:logout"))
        self.assertEqual(response.status_code, 302)
        self._assert_logged_out(client, "counselor:dashboard")

        reused = Client()
        reused.cookies[settings.SESSION_COOKIE_NAME] = session_key
        self._assert_logged_out(reused, "counselor:dashboard")
        self.assertFalse(Session.objects.filter(session_key=session_key).exists())

    def test_role_permissions_still_enforced(self):
        counselor_client = self._login(self.counselor)
        denied = counselor_client.get(reverse("client:dashboard"))
        self.assertEqual(denied.status_code, 403)

        client_http = self._login(self.client_user)
        denied = client_http.get(reverse("counselor:dashboard"))
        self.assertEqual(denied.status_code, 403)

        supervisor_client = self._login(self.supervisor)
        self._assert_logged_in(supervisor_client, "supervisor:dashboard")
        denied = supervisor_client.get(reverse("admin_panel:dashboard"))
        self.assertEqual(denied.status_code, 403)

    def test_two_tabs_share_expiry_and_logout(self):
        tab_a = self._login(self.counselor)
        tab_b = Client()
        tab_b.cookies[settings.SESSION_COOKIE_NAME] = tab_a.cookies[
            settings.SESSION_COOKIE_NAME
        ].value

        shortened = self._set_expiry(tab_a, timezone.now() + timedelta(minutes=10))
        poll = tab_b.get(
            reverse("counselor:case_chat_unread", kwargs={"pk": self.case.pk}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(self._session_row(tab_a).expire_date, shortened)

        page = tab_a.get(reverse("counselor:dashboard"))
        self.assertEqual(page.status_code, 200)
        renewed = self._session_row(tab_a).expire_date
        self.assertGreater(renewed, shortened + timedelta(minutes=30))
        self._assert_logged_in(tab_b, "counselor:dashboard")

        self._set_expiry(tab_a, timezone.now() - timedelta(seconds=1))
        self._assert_logged_out(tab_a, "counselor:dashboard")
        self._assert_logged_out(tab_b, "counselor:dashboard")

        tab_a = self._login(self.counselor)
        tab_b = Client()
        tab_b.cookies[settings.SESSION_COOKIE_NAME] = tab_a.cookies[
            settings.SESSION_COOKIE_NAME
        ].value
        tab_a.get(reverse("accounts:logout"))
        self._assert_logged_out(tab_b, "counselor:dashboard")

    def test_poll_and_page_request_keep_expiry_order(self):
        client = self._login(self.counselor)
        poll_url = reverse("counselor:case_chat_unread", kwargs={"pk": self.case.pk})
        shortened = self._set_expiry(client, timezone.now() + timedelta(minutes=10))

        poll = client.get(poll_url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(self._session_row(client).expire_date, shortened)

        page = client.get(reverse("counselor:dashboard"))
        self.assertEqual(page.status_code, 200)
        renewed = self._session_row(client).expire_date
        self.assertGreater(renewed, shortened + timedelta(minutes=30))

        poll_after = client.get(poll_url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(poll_after.status_code, 200)
        self.assertEqual(self._session_row(client).expire_date, renewed)

    def test_logout_during_page_request_does_not_restore_session(self):
        client = self._login(self.counselor)
        session_key = client.session.session_key
        with override_settings(MIDDLEWARE=_middleware_deleting_session()):
            response = client.get(reverse("counselor:dashboard"))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Session.objects.filter(session_key=session_key).exists())
        self._assert_logged_out(client, "counselor:dashboard")

    def test_logout_during_poll_does_not_restore_session(self):
        client = self._login(self.counselor)
        session_key = client.session.session_key
        poll_url = reverse("counselor:case_chat_unread", kwargs={"pk": self.case.pk})
        with override_settings(MIDDLEWARE=_middleware_deleting_session()):
            response = client.get(poll_url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Session.objects.filter(session_key=session_key).exists())
        self._assert_logged_out(client, "counselor:dashboard")

    def test_logout_message_and_password_reset_page_still_work(self):
        client = self._login(self.counselor)
        logout = client.get(reverse("accounts:logout"), follow=True)
        self.assertEqual(logout.status_code, 200)
        self.assertContains(logout, "로그아웃되었습니다.")

        reset = Client().get(reverse("accounts:password_reset"))
        self.assertEqual(reset.status_code, 200)
        posted = Client().post(
            reverse("accounts:password_reset"),
            {"email": self.counselor.email},
        )
        self.assertEqual(posted.status_code, 302)
        self.assertEqual(posted["Location"], reverse("accounts:password_reset_done"))

        self.assertTrue(settings.SESSION_COOKIE_HTTPONLY)
        self.assertEqual(settings.SESSION_COOKIE_SAMESITE, "Lax")
        self.assertFalse(settings.SESSION_EXPIRE_AT_BROWSER_CLOSE)
