"""로그인 세션을 실제 사용자 요청 기준으로만 연장한다."""

from __future__ import annotations

from apps.accounts.auth_utils import request_skips_session_idle_refresh


class SessionIdleRefreshMiddleware:
    """
    페이지 이동·저장 같은 일반 요청에서만 세션을 저장해 만료 시각을 갱신한다.

    채팅 폴링처럼 화면이 자동으로 보내는 요청은 세션 저장과 쿠키 만료 시각을
    바꾸지 않는다. SESSION_SAVE_EVERY_REQUEST는 False로 두고, 일반 요청에서만
    session.modified를 켠다.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        self._refresh_idle_session(request, response)
        return response

    def _refresh_idle_session(self, request, response) -> None:
        session = getattr(request, "session", None)
        if session is None:
            return

        if request_skips_session_idle_refresh(request):
            session.modified = False
            return

        if getattr(response, "status_code", 200) >= 500:
            return

        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return
        if session.is_empty():
            return

        # SessionMiddleware는 modified일 때만 저장하고 쿠키 max-age를 다시 잡는다.
        session.modified = True
