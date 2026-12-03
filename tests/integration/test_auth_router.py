"""End-to-end integration tests for /api/v1/auth/* and /api/v1/users/me."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import get_db
from app.core.dependencies import get_verified_user
from app.core.security import create_jwt_token, hash_token
from app.main import create_app
from app.models.desktop_auth_code import DesktopAuthCode
from app.models.user import RefreshToken, User
from app.routers.auth import get_email_service
from app.services.email_service import EmailService


class _InMemoryAuthStore:
    """Stateful in-memory store backing fake repositories for HTTP integration tests."""

    def __init__(self) -> None:
        self.users: dict[UUID, User] = {}
        self.refresh_tokens: dict[UUID, RefreshToken] = {}
        self.desktop_auth_codes: dict[UUID, DesktopAuthCode] = {}


class _FakeUserRepository:
    def __init__(self, store: _InMemoryAuthStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, user_id: UUID) -> User | None:
        return self._store.users.get(user_id)

    async def get_by_email(self, email: str) -> User | None:
        normalized = email.strip().lower()
        return next((u for u in self._store.users.values() if u.email.lower() == normalized), None)

    async def get_by_username(self, username: str) -> User | None:
        normalized = username.strip().lower()
        return next(
            (u for u in self._store.users.values() if u.username.lower() == normalized),
            None,
        )

    async def create(
        self,
        *,
        username: str,
        email: str,
        password_hash: str,
        display_name: str | None = None,
    ) -> User:
        now = datetime.now(UTC)
        user = User(
            id=uuid4(),
            username=username.strip(),
            email=email.strip().lower(),
            password_hash=password_hash,
            display_name=display_name.strip() if display_name else None,
            is_email_verified=False,
            is_active=True,
            is_2fa_enabled=False,
            created_at=now,
            updated_at=now,
        )
        self._store.users[user.id] = user
        return user

    async def mark_email_verified(self, user: User) -> User:
        user.is_email_verified = True
        return user

    async def update_password_hash(self, user: User, password_hash: str) -> User:
        user.password_hash = password_hash
        return user


class _FakeRefreshTokenRepository:
    def __init__(self, store: _InMemoryAuthStore, _session: AsyncSession) -> None:
        self._store = store

    async def create(
        self,
        *,
        user_id: UUID,
        token_hash: str,
        family_id: UUID,
        expires_at: datetime,
        remember_me: bool = False,
        user_agent: str | None = None,
        ip_address: str | None = None,
    ) -> RefreshToken:
        record = RefreshToken(
            id=uuid4(),
            user_id=user_id,
            token_hash=token_hash,
            family_id=family_id,
            remember_me=remember_me,
            expires_at=expires_at,
            user_agent=user_agent,
            ip_address=ip_address,
            created_at=datetime.now(UTC),
        )
        self._store.refresh_tokens[record.id] = record
        return record

    async def get_by_token_hash(self, token_hash: str) -> RefreshToken | None:
        return next(
            (t for t in self._store.refresh_tokens.values() if t.token_hash == token_hash),
            None,
        )

    async def revoke_and_replace(
        self,
        token: RefreshToken,
        *,
        revoked_at: datetime,
        replaced_by_id: UUID,
    ) -> None:
        token.revoked_at = revoked_at
        token.replaced_by_id = replaced_by_id

    async def revoke_by_token_hash(self, token_hash: str, *, revoked_at: datetime) -> None:
        for token in self._store.refresh_tokens.values():
            if token.token_hash == token_hash and token.revoked_at is None:
                token.revoked_at = revoked_at

    async def revoke_family(self, family_id: UUID, *, revoked_at: datetime) -> None:
        for token in self._store.refresh_tokens.values():
            if token.family_id == family_id and token.revoked_at is None:
                token.revoked_at = revoked_at

    async def revoke_all_for_user(self, user_id: UUID, *, revoked_at: datetime) -> None:
        for token in self._store.refresh_tokens.values():
            if token.user_id == user_id and token.revoked_at is None:
                token.revoked_at = revoked_at


class _FakeDesktopAuthCodeRepository:
    def __init__(self, store: _InMemoryAuthStore, _session: AsyncSession) -> None:
        self._store = store

    async def create(
        self,
        *,
        user_id: UUID,
        code_hash: str,
        expires_at: datetime,
    ) -> DesktopAuthCode:
        record = DesktopAuthCode(
            id=uuid4(),
            user_id=user_id,
            code_hash=code_hash,
            expires_at=expires_at,
            created_at=datetime.now(UTC),
        )
        self._store.desktop_auth_codes[record.id] = record
        return record

    async def get_by_code_hash(self, code_hash: str) -> DesktopAuthCode | None:
        return next(
            (c for c in self._store.desktop_auth_codes.values() if c.code_hash == code_hash),
            None,
        )

    async def consume_atomic(
        self,
        code_hash: str,
        *,
        now: datetime,
    ) -> DesktopAuthCode | None:
        record = await self.get_by_code_hash(code_hash)
        if record is None or record.used_at is not None or record.expires_at <= now:
            return None
        record.used_at = now
        return record


@pytest.fixture
def auth_test_env(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[AsyncClient, AsyncMock, _InMemoryAuthStore]:
    """Provide wired FastAPI test app with in-memory repositories and mocked EmailService."""
    store = _InMemoryAuthStore()

    def _user_repo_factory(session: AsyncSession) -> _FakeUserRepository:
        return _FakeUserRepository(store, session)

    def _refresh_repo_factory(session: AsyncSession) -> _FakeRefreshTokenRepository:
        return _FakeRefreshTokenRepository(store, session)

    def _desktop_code_repo_factory(session: AsyncSession) -> _FakeDesktopAuthCodeRepository:
        return _FakeDesktopAuthCodeRepository(store, session)

    monkeypatch.setattr("app.services.auth_service.UserRepository", _user_repo_factory)
    monkeypatch.setattr("app.services.auth_service.RefreshTokenRepository", _refresh_repo_factory)
    monkeypatch.setattr(
        "app.services.auth_service.DesktopAuthCodeRepository",
        _desktop_code_repo_factory,
    )
    monkeypatch.setattr("app.core.dependencies.UserRepository", _user_repo_factory)

    email_mock = AsyncMock(spec=EmailService)
    application = create_app(settings=test_settings)
    db_session = AsyncMock(spec=AsyncSession)

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    application.dependency_overrides[get_db] = _override_get_db
    application.dependency_overrides[get_email_service] = lambda: email_mock

    return application, email_mock, store


async def _register_and_verify(
    client: AsyncClient,
    email_mock: AsyncMock,
    *,
    username: str = "fallen_br",
    email: str = "fallen@clipai.com.br",
    password: str = "StrongPass!2026",
) -> str:
    reg_resp = await client.post(
        "/api/v1/auth/register",
        json={
            "username": username,
            "email": email,
            "password": password,
            "display_name": "FalleN",
        },
    )
    assert reg_resp.status_code == status.HTTP_201_CREATED
    verification_token = email_mock.send_verification_email.call_args.kwargs["token"]

    verify_resp = await client.post(
        "/api/v1/auth/verify-email",
        json={"token": verification_token},
    )
    assert verify_resp.status_code == status.HTTP_200_OK
    return verification_token


async def test_register_login_blocked_until_verified_then_succeeds(
    auth_test_env: tuple,
) -> None:
    """Verify full registration -> unverified block -> e-mail verification -> login -> /me."""
    application, email_mock, _store = auth_test_env
    async with AsyncClient(
        transport=ASGITransport(app=application),
        base_url="http://testserver",
    ) as client:
        reg_resp = await client.post(
            "/api/v1/auth/register",
            json={
                "username": "fallen_br",
                "email": "fallen@clipai.com.br",
                "password": "StrongPass!2026",
                "display_name": "Gabriel Toledo",
            },
        )
        assert reg_resp.status_code == status.HTTP_201_CREATED
        assert reg_resp.json()["user"]["is_email_verified"] is False
        verification_token = email_mock.send_verification_email.call_args.kwargs["token"]

        # Duplicate e-mail rejected with 409 CONFLICT
        dup_resp = await client.post(
            "/api/v1/auth/register",
            json={
                "username": "other_user",
                "email": "FALLEN@clipai.com.br",
                "password": "StrongPass!2026",
            },
        )
        assert dup_resp.status_code == status.HTTP_409_CONFLICT
        assert dup_resp.json()["error"]["code"] == "CONFLICT"

        # Login blocked before verification
        blocked_resp = await client.post(
            "/api/v1/auth/login",
            json={"email": "fallen@clipai.com.br", "password": "StrongPass!2026"},
        )
        assert blocked_resp.status_code == status.HTTP_403_FORBIDDEN
        assert blocked_resp.json()["error"]["code"] == "EMAIL_NOT_VERIFIED"

        # Resend verification works without leaking status
        resend_resp = await client.post(
            "/api/v1/auth/resend-verification",
            json={"email": "fallen@clipai.com.br"},
        )
        assert resend_resp.status_code == status.HTTP_200_OK
        assert email_mock.send_verification_email.await_count == 2

        # Verify e-mail
        verify_resp = await client.post(
            "/api/v1/auth/verify-email",
            json={"token": verification_token},
        )
        assert verify_resp.status_code == status.HTTP_200_OK

        # Wrong password rejected with 401
        bad_login = await client.post(
            "/api/v1/auth/login",
            json={"email": "fallen@clipai.com.br", "password": "WrongPassword!1"},
        )
        assert bad_login.status_code == status.HTTP_401_UNAUTHORIZED
        assert bad_login.json()["error"]["code"] == "INVALID_CREDENTIALS"

        # Valid login issues access_token and HttpOnly refresh cookie
        login_resp = await client.post(
            "/api/v1/auth/login",
            json={"email": "fallen@clipai.com.br", "password": "StrongPass!2026"},
        )
        assert login_resp.status_code == status.HTTP_200_OK
        body = login_resp.json()
        assert body["access_token"]
        assert body["requires_2fa"] is False
        assert body["temp_2fa_token"] is None
        assert "clipai_refresh_token" in login_resp.cookies
        set_cookie_header = login_resp.headers["set-cookie"].lower()
        assert "httponly" in set_cookie_header
        assert "samesite=lax" in set_cookie_header

        # /me endpoints require valid access Bearer token
        unauth_me = await client.get("/api/v1/auth/me")
        assert unauth_me.status_code == status.HTTP_401_UNAUTHORIZED

        headers = {"Authorization": f"Bearer {body['access_token']}"}
        auth_me = await client.get("/api/v1/auth/me", headers=headers)
        users_me = await client.get("/api/v1/users/me", headers=headers)
        assert auth_me.status_code == status.HTTP_200_OK
        assert users_me.status_code == status.HTTP_200_OK
        assert auth_me.json()["username"] == "fallen_br"
        assert users_me.json()["email"] == "fallen@clipai.com.br"


async def test_refresh_rotation_reuse_detection_and_logout(auth_test_env: tuple) -> None:
    """Verify refresh rotation, reuse detection revoking family, and logout cleanup."""
    application, email_mock, _store = auth_test_env
    async with AsyncClient(
        transport=ASGITransport(app=application),
        base_url="http://testserver",
    ) as client:
        await _register_and_verify(client, email_mock)
        login_resp = await client.post(
            "/api/v1/auth/login",
            json={"email": "fallen@clipai.com.br", "password": "StrongPass!2026"},
        )
        first_cookie = login_resp.cookies["clipai_refresh_token"]

        # Normal rotation
        client.cookies.set("clipai_refresh_token", first_cookie)
        refresh_resp = await client.post("/api/v1/auth/refresh")
        assert refresh_resp.status_code == status.HTTP_200_OK
        second_cookie = refresh_resp.cookies["clipai_refresh_token"]
        assert second_cookie != first_cookie

        # Reuse of first (revoked) refresh token triggers family revocation!
        client.cookies.set("clipai_refresh_token", first_cookie)
        reuse_resp = await client.post("/api/v1/auth/refresh")
        assert reuse_resp.status_code == status.HTTP_401_UNAUTHORIZED
        assert reuse_resp.json()["error"]["code"] == "INVALID_TOKEN"

        # Even the second cookie from the same family is now revoked
        client.cookies.set("clipai_refresh_token", second_cookie)
        compromised_resp = await client.post("/api/v1/auth/refresh")
        assert compromised_resp.status_code == status.HTTP_401_UNAUTHORIZED

        # Fresh login + logout
        relogin = await client.post(
            "/api/v1/auth/login",
            json={"email": "fallen@clipai.com.br", "password": "StrongPass!2026"},
        )
        fresh_cookie = relogin.cookies["clipai_refresh_token"]

        client.cookies.set("clipai_refresh_token", fresh_cookie)
        logout_resp = await client.post("/api/v1/auth/logout")
        assert logout_resp.status_code == status.HTTP_204_NO_CONTENT

        client.cookies.set("clipai_refresh_token", fresh_cookie)
        after_logout = await client.post("/api/v1/auth/refresh")
        assert after_logout.status_code == status.HTTP_401_UNAUTHORIZED


async def test_forgot_and_reset_password_revokes_active_sessions(
    auth_test_env: tuple,
) -> None:
    """Verify password reset updates credentials, invalidates sessions, and blocks reuse."""
    application, email_mock, _store = auth_test_env
    async with AsyncClient(
        transport=ASGITransport(app=application),
        base_url="http://testserver",
    ) as client:
        await _register_and_verify(client, email_mock)
        login_resp = await client.post(
            "/api/v1/auth/login",
            json={"email": "fallen@clipai.com.br", "password": "StrongPass!2026"},
        )
        active_refresh_cookie = login_resp.cookies["clipai_refresh_token"]

        # Forgot password for non-existing email still returns 200 generic message
        unknown_forgot = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "unknown@clipai.com.br"},
        )
        assert unknown_forgot.status_code == status.HTTP_200_OK
        email_mock.send_password_reset_email.assert_not_awaited()

        # Forgot password for existing email sends reset token
        forgot_resp = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "fallen@clipai.com.br"},
        )
        assert forgot_resp.status_code == status.HTTP_200_OK
        reset_token = email_mock.send_password_reset_email.call_args.kwargs["token"]

        reset_resp = await client.post(
            "/api/v1/auth/reset-password",
            json={"token": reset_token, "new_password": "BrandNewPassword!99"},
        )
        assert reset_resp.status_code == status.HTTP_200_OK

        # Reusing the same reset token must fail
        reused_reset = await client.post(
            "/api/v1/auth/reset-password",
            json={"token": reset_token, "new_password": "AnotherPassword!99"},
        )
        assert reused_reset.status_code == status.HTTP_400_BAD_REQUEST

        # Old refresh token was revoked during reset
        client.cookies.set("clipai_refresh_token", active_refresh_cookie)
        stale_refresh = await client.post("/api/v1/auth/refresh")
        assert stale_refresh.status_code == status.HTTP_401_UNAUTHORIZED

        # Old password fails, new password succeeds
        old_pw_login = await client.post(
            "/api/v1/auth/login",
            json={"email": "fallen@clipai.com.br", "password": "StrongPass!2026"},
        )
        assert old_pw_login.status_code == status.HTTP_401_UNAUTHORIZED

        new_pw_login = await client.post(
            "/api/v1/auth/login",
            json={"email": "fallen@clipai.com.br", "password": "BrandNewPassword!99"},
        )
        assert new_pw_login.status_code == status.HTTP_200_OK


async def test_rate_limiting_and_validation_errors_in_pt_br(
    auth_test_env: tuple,
    test_settings: Settings,
) -> None:
    """Enforce rate limiting (429 + Retry-After) and PT-BR validation error details."""
    application, _email_mock, store = auth_test_env
    async with AsyncClient(
        transport=ASGITransport(app=application),
        base_url="http://testserver",
    ) as client:
        # Weak password and invalid username return 422 with PT-BR messages
        invalid_reg = await client.post(
            "/api/v1/auth/register",
            json={
                "username": "a",
                "email": "valid@clipai.com.br",
                "password": "weak",
            },
        )
        assert invalid_reg.status_code == 422
        assert invalid_reg.json()["error"]["code"] == "VALIDATION_ERROR"

        # 5 requests allowed per minute on register, 6th triggers 429
        for idx in range(4):
            resp = await client.post(
                "/api/v1/auth/register",
                json={
                    "username": f"player_{idx}",
                    "email": f"player_{idx}@clipai.com.br",
                    "password": "StrongPass!2026",
                },
            )
            assert resp.status_code == status.HTTP_201_CREATED

        limited_resp = await client.post(
            "/api/v1/auth/register",
            json={
                "username": "player_6",
                "email": "player_6@clipai.com.br",
                "password": "StrongPass!2026",
            },
            headers={"X-Forwarded-For": "127.0.0.1"},
        )
        assert limited_resp.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert limited_resp.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
        assert "retry-after" in limited_resp.headers

        # Expired verification token returns 401 TOKEN_EXPIRED
        expired_verify = create_jwt_token(
            subject=uuid4(),
            token_type="email_verification",
            expires_delta=timedelta(seconds=-10),
            settings=test_settings,
        )
        exp_resp = await client.post(
            "/api/v1/auth/verify-email",
            json={"token": expired_verify},
        )
        assert exp_resp.status_code == status.HTTP_401_UNAUTHORIZED
        assert exp_resp.json()["error"]["code"] == "TOKEN_EXPIRED"

        # get_verified_user blocks unverified users with 403 EMAIL_NOT_VERIFIED
        unverified_user = next(iter(store.users.values()))
        await get_verified_user(unverified_user) if unverified_user.is_email_verified else None
        with pytest.raises(Exception) as verified_exc:
            await get_verified_user(unverified_user)
        assert verified_exc.value.status_code == status.HTTP_403_FORBIDDEN
        assert verified_exc.value.code == "EMAIL_NOT_VERIFIED"


async def test_remember_me_session_vs_persistent_cookie_and_refresh_preservation(
    auth_test_env: tuple,
) -> None:
    """Verify Set-Cookie Max-Age/Expires and DB expires_at for remember_me=False vs True."""
    application, email_mock, store = auth_test_env
    async with AsyncClient(
        transport=ASGITransport(app=application),
        base_url="http://testserver",
    ) as client:
        await _register_and_verify(client, email_mock)

        # 1. Login with remember_me=False: session cookie (no Max-Age/Expires) + ~24h DB TTL
        before_session = datetime.now(UTC)
        session_login = await client.post(
            "/api/v1/auth/login",
            json={
                "email": "fallen@clipai.com.br",
                "password": "StrongPass!2026",
                "remember_me": False,
            },
        )
        assert session_login.status_code == status.HTTP_200_OK
        session_cookie_header = session_login.headers["set-cookie"].lower()
        assert "httponly" in session_cookie_header
        assert "max-age=" not in session_cookie_header
        assert "expires=" not in session_cookie_header

        session_records = list(store.refresh_tokens.values())
        assert len(session_records) == 1
        assert session_records[0].remember_me is False
        assert (
            timedelta(hours=23, minutes=59)
            <= session_records[0].expires_at - before_session
            <= timedelta(hours=24, minutes=1)
        )

        # Rotate session refresh token -> must remain a session cookie (no Max-Age/Expires)
        client.cookies.set("clipai_refresh_token", session_login.cookies["clipai_refresh_token"])
        session_refresh = await client.post("/api/v1/auth/refresh")
        assert session_refresh.status_code == status.HTTP_200_OK
        rotated_session_header = session_refresh.headers["set-cookie"].lower()
        assert "max-age=" not in rotated_session_header
        assert "expires=" not in rotated_session_header

        active_session_records = [
            rec for rec in store.refresh_tokens.values() if rec.revoked_at is None
        ]
        assert len(active_session_records) == 1
        assert active_session_records[0].remember_me is False
        assert active_session_records[0].family_id == session_records[0].family_id

        # 2. Login with remember_me=True: persistent cookie (Max-Age=2592000) + ~30d DB TTL
        before_remember = datetime.now(UTC)
        remember_login = await client.post(
            "/api/v1/auth/login",
            json={
                "email": "fallen@clipai.com.br",
                "password": "StrongPass!2026",
                "remember_me": True,
            },
        )
        assert remember_login.status_code == status.HTTP_200_OK
        remember_cookie_header = remember_login.headers["set-cookie"].lower()
        assert "httponly" in remember_cookie_header
        assert f"max-age={30 * 86400}" in remember_cookie_header

        newest_record = max(store.refresh_tokens.values(), key=lambda rec: rec.created_at)
        assert newest_record.remember_me is True
        assert (
            timedelta(days=29, hours=23, minutes=59)
            <= newest_record.expires_at - before_remember
            <= timedelta(days=30, minutes=1)
        )

        # Rotate persistent refresh token -> must preserve Max-Age=2592000 and remember_me=True
        client.cookies.set("clipai_refresh_token", remember_login.cookies["clipai_refresh_token"])
        remember_refresh = await client.post("/api/v1/auth/refresh")
        assert remember_refresh.status_code == status.HTTP_200_OK
        rotated_remember_header = remember_refresh.headers["set-cookie"].lower()
        assert f"max-age={30 * 86400}" in rotated_remember_header

        rotated_record = max(
            (rec for rec in store.refresh_tokens.values() if rec.revoked_at is None),
            key=lambda rec: rec.expires_at,
        )
        assert rotated_record.remember_me is True
        assert rotated_record.family_id == newest_record.family_id
        assert (
            timedelta(days=29, hours=23, minutes=59)
            <= rotated_record.expires_at - before_remember
            <= timedelta(days=30, minutes=1)
        )


async def test_desktop_auth_bridge_code_exchange_refresh_and_logout_flow(
    auth_test_env: tuple,
) -> None:
    """Verify full desktop auth bridge lifecycle without weakening web HttpOnly cookies."""
    application, email_mock, store = auth_test_env
    async with AsyncClient(
        transport=ASGITransport(app=application),
        base_url="http://testserver",
    ) as client:
        # 1. /desktop/code requires authentication
        unauth_code = await client.post("/api/v1/auth/desktop/code")
        assert unauth_code.status_code == status.HTTP_401_UNAUTHORIZED
        assert unauth_code.json()["error"]["code"] == "INVALID_TOKEN"

        await _register_and_verify(client, email_mock)
        login_resp = await client.post(
            "/api/v1/auth/login",
            json={"email": "fallen@clipai.com.br", "password": "StrongPass!2026"},
        )
        web_access_token = login_resp.json()["access_token"]
        headers = {"Authorization": f"Bearer {web_access_token}"}

        # 2. Generate single-use desktop code (only SHA-256 hash persisted)
        code_resp = await client.post("/api/v1/auth/desktop/code", headers=headers)
        assert code_resp.status_code == status.HTTP_200_OK
        code_data = code_resp.json()
        plain_code = code_data["code"]
        assert plain_code
        assert code_data["expires_in"] == 60
        assert len(store.desktop_auth_codes) == 1
        stored_code = next(iter(store.desktop_auth_codes.values()))
        assert stored_code.code_hash == hash_token(plain_code)
        assert stored_code.code_hash != plain_code

        # 3. Exchange code -> returns access_token, refresh_token, user matching /auth/me, no cookie
        exchange_resp = await client.post(
            "/api/v1/auth/desktop/exchange",
            json={"code": plain_code},
            headers={"User-Agent": "clipai-desktop/0.1.0"},
        )
        assert exchange_resp.status_code == status.HTTP_200_OK
        assert "set-cookie" not in {k.lower() for k in exchange_resp.headers}
        exchange_data = exchange_resp.json()
        assert exchange_data["access_token"]
        assert exchange_data["refresh_token"]
        assert exchange_data["token_type"] == "bearer"
        assert exchange_data["expires_in"] == 900

        me_resp = await client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {exchange_data['access_token']}"},
        )
        assert me_resp.status_code == status.HTTP_200_OK
        assert exchange_data["user"] == me_resp.json()

        # 4. Single-use enforcement: second exchange of same code fails with 400
        reused_code_resp = await client.post(
            "/api/v1/auth/desktop/exchange",
            json={"code": plain_code},
        )
        assert reused_code_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert reused_code_resp.json()["error"]["code"] == "INVALID_DESKTOP_CODE"
        assert "já foi utilizado" in reused_code_resp.json()["error"]["message"]

        # 5. Desktop refresh rotates token and reuse detection revokes entire family
        first_desktop_refresh = exchange_data["refresh_token"]
        refresh_resp = await client.post(
            "/api/v1/auth/desktop/refresh",
            json={"refresh_token": first_desktop_refresh},
        )
        assert refresh_resp.status_code == status.HTTP_200_OK
        assert "set-cookie" not in {k.lower() for k in refresh_resp.headers}
        refresh_data = refresh_resp.json()
        second_desktop_refresh = refresh_data["refresh_token"]
        assert refresh_data["access_token"]
        assert second_desktop_refresh != first_desktop_refresh
        assert refresh_data["token_type"] == "bearer"
        assert refresh_data["expires_in"] == 900

        # Web /auth/refresh must still reject JSON body without HttpOnly cookie
        web_client = AsyncClient(
            transport=ASGITransport(app=application),
            base_url="http://testserver",
        )
        async with web_client:
            web_refresh_without_cookie = await web_client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": second_desktop_refresh},
            )
            assert web_refresh_without_cookie.status_code == status.HTTP_401_UNAUTHORIZED

        # Reuse of first desktop refresh token revokes family (including second token)
        reuse_refresh_resp = await client.post(
            "/api/v1/auth/desktop/refresh",
            json={"refresh_token": first_desktop_refresh},
        )
        assert reuse_refresh_resp.status_code == status.HTTP_401_UNAUTHORIZED
        assert reuse_refresh_resp.json()["error"]["code"] == "INVALID_TOKEN"

        compromised_resp = await client.post(
            "/api/v1/auth/desktop/refresh",
            json={"refresh_token": second_desktop_refresh},
        )
        assert compromised_resp.status_code == status.HTTP_401_UNAUTHORIZED
        assert compromised_resp.json()["error"]["code"] == "INVALID_TOKEN"

        # 6. Fresh desktop session + idempotent /desktop/logout
        second_code = (await client.post("/api/v1/auth/desktop/code", headers=headers)).json()[
            "code"
        ]
        second_exchange = (
            await client.post("/api/v1/auth/desktop/exchange", json={"code": second_code})
        ).json()
        fresh_refresh = second_exchange["refresh_token"]

        logout_resp = await client.post(
            "/api/v1/auth/desktop/logout",
            json={"refresh_token": fresh_refresh},
        )
        assert logout_resp.status_code == status.HTTP_204_NO_CONTENT

        idempotent_logout = await client.post(
            "/api/v1/auth/desktop/logout",
            json={"refresh_token": fresh_refresh},
        )
        assert idempotent_logout.status_code == status.HTTP_204_NO_CONTENT

        after_logout_refresh = await client.post(
            "/api/v1/auth/desktop/refresh",
            json={"refresh_token": fresh_refresh},
        )
        assert after_logout_refresh.status_code == status.HTTP_401_UNAUTHORIZED


async def test_desktop_auth_bridge_rejections_and_rate_limits(
    auth_test_env: tuple,
) -> None:
    """Verify expired/unknown/blank desktop codes and rate limits on code & exchange."""
    application, email_mock, store = auth_test_env
    async with AsyncClient(
        transport=ASGITransport(app=application),
        base_url="http://testserver",
    ) as client:
        await _register_and_verify(client, email_mock)
        login_resp = await client.post(
            "/api/v1/auth/login",
            json={"email": "fallen@clipai.com.br", "password": "StrongPass!2026"},
        )
        headers = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}

        # Expired code fails with 400 INVALID_DESKTOP_CODE
        code_resp = await client.post("/api/v1/auth/desktop/code", headers=headers)
        expired_plain = code_resp.json()["code"]
        stored = next(iter(store.desktop_auth_codes.values()))
        stored.expires_at = datetime.now(UTC) - timedelta(seconds=1)

        expired_exchange = await client.post(
            "/api/v1/auth/desktop/exchange",
            json={"code": expired_plain},
            headers={"X-Forwarded-For": "10.0.0.1"},
        )
        assert expired_exchange.status_code == status.HTTP_400_BAD_REQUEST
        assert expired_exchange.json()["error"]["code"] == "INVALID_DESKTOP_CODE"
        assert "expirou" in expired_exchange.json()["error"]["message"]

        # Blank whitespace code fails 422 VALIDATION_ERROR
        blank_exchange = await client.post(
            "/api/v1/auth/desktop/exchange",
            json={"code": "   "},
            headers={"X-Forwarded-For": "10.0.0.1"},
        )
        assert blank_exchange.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert blank_exchange.json()["error"]["code"] == "VALIDATION_ERROR"

        # Strict rate limit on /desktop/exchange (5 req/min per IP -> 6th returns 429)
        for _ in range(3):
            resp = await client.post(
                "/api/v1/auth/desktop/exchange",
                json={"code": "unknown-code"},
                headers={"X-Forwarded-For": "10.0.0.1"},
            )
            assert resp.status_code == status.HTTP_400_BAD_REQUEST

        limited_exchange = await client.post(
            "/api/v1/auth/desktop/exchange",
            json={"code": "unknown-code"},
            headers={"X-Forwarded-For": "10.0.0.1"},
        )
        assert limited_exchange.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert limited_exchange.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
        assert "retry-after" in limited_exchange.headers

        # User rate limit on /desktop/code (10 req/min -> 11th returns 429)
        for _ in range(9):
            ok_code = await client.post("/api/v1/auth/desktop/code", headers=headers)
            assert ok_code.status_code == status.HTTP_200_OK

        limited_code = await client.post("/api/v1/auth/desktop/code", headers=headers)
        assert limited_code.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert limited_code.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
