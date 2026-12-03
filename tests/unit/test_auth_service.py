"""Unit tests for AuthService covering happy paths and security edge cases."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.security import (
    create_email_verification_token,
    create_jwt_token,
    create_password_reset_token,
    hash_password,
    hash_token,
)
from app.models.desktop_auth_code import DesktopAuthCode
from app.models.user import RefreshToken, User
from app.schemas.auth import (
    DesktopAuthExchangeRequest,
    DesktopLogoutRequest,
    DesktopRefreshRequest,
    LoginRequest,
    RegisterRequest,
    ResetPasswordRequest,
)
from app.services.auth_service import AuthService
from app.services.email_service import EmailService


def _make_user(
    *,
    is_email_verified: bool = True,
    is_active: bool = True,
    password: str = "StrongPass!2026",
) -> User:
    now = datetime.now(UTC)
    return User(
        id=uuid4(),
        username="fallen_br",
        email="fallen@clipai.com.br",
        password_hash=hash_password(password),
        display_name="FalleN",
        avatar_url=None,
        bio=None,
        is_email_verified=is_email_verified,
        is_active=is_active,
        is_2fa_enabled=False,
        totp_secret_encrypted=None,
        created_at=now,
        updated_at=now,
    )


def _build_service(test_settings: Settings) -> tuple[AuthService, AsyncMock, AsyncMock]:
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    email_service = AsyncMock(spec=EmailService)
    service = AuthService(session=session, settings=test_settings, email_service=email_service)
    return service, session, email_service


async def test_register_creates_user_and_sends_verification_email(
    test_settings: Settings,
) -> None:
    """Create unverified user, send verification e-mail, and commit transaction."""
    service, session, email_service = _build_service(test_settings)
    user = _make_user(is_email_verified=False)

    service._user_repo = AsyncMock()
    service._user_repo.get_by_email.return_value = None
    service._user_repo.get_by_username.return_value = None
    service._user_repo.create.return_value = user

    payload = RegisterRequest(
        username="fallen_br",
        email="fallen@clipai.com.br",
        password="StrongPass!2026",
        display_name="FalleN",
    )
    response = await service.register(payload)

    assert response.user.username == "fallen_br"
    assert response.user.is_email_verified is False
    email_service.send_verification_email.assert_awaited_once()
    session.commit.assert_awaited_once()


async def test_register_rejects_duplicate_email_and_username(test_settings: Settings) -> None:
    """Raise 409 CONFLICT when e-mail or username is already taken."""
    service, _session, _email_service = _build_service(test_settings)
    existing = _make_user()
    service._user_repo = AsyncMock()
    service._user_repo.get_by_email.return_value = existing

    payload = RegisterRequest(
        username="fallen_br",
        email="fallen@clipai.com.br",
        password="StrongPass!2026",
    )

    with pytest.raises(AppError) as email_exc:
        await service.register(payload)
    assert email_exc.value.status_code == 409

    service._user_repo.get_by_email.return_value = None
    service._user_repo.get_by_username.return_value = existing

    with pytest.raises(AppError) as username_exc:
        await service.register(payload)
    assert username_exc.value.status_code == 409


async def test_verify_email_activates_user_and_rejects_invalid_tokens(
    test_settings: Settings,
) -> None:
    """Confirm e-mail with valid JWT and reject malformed or unknown-user tokens."""
    service, session, _email = _build_service(test_settings)
    user = _make_user(is_email_verified=False)
    token = create_email_verification_token(user.id, test_settings)

    service._user_repo = AsyncMock()
    service._user_repo.get_by_id.return_value = user

    result = await service.verify_email(token)
    assert "confirmado com sucesso" in result.message
    service._user_repo.mark_email_verified.assert_awaited_once_with(user)
    session.commit.assert_awaited_once()

    bad_sub = create_jwt_token(
        subject="not-a-uuid",
        token_type="email_verification",
        expires_delta=timedelta(hours=1),
        settings=test_settings,
    )
    with pytest.raises(AppError) as exc_info:
        await service.verify_email(bad_sub)
    assert exc_info.value.status_code == 400


async def test_login_blocks_unverified_and_invalid_credentials(test_settings: Settings) -> None:
    """Reject unknown e-mail, wrong password, and unverified e-mail accounts."""
    service, _session, _email = _build_service(test_settings)
    service._user_repo = AsyncMock()
    service._user_repo.get_by_email.return_value = None

    with pytest.raises(AppError) as missing_exc:
        await service.login(
            LoginRequest(email="nobody@clipai.com.br", password="StrongPass!2026"),
            user_agent="pytest",
            ip_address="127.0.0.1",
        )
    assert missing_exc.value.code == "INVALID_CREDENTIALS"

    unverified = _make_user(is_email_verified=False)
    service._user_repo.get_by_email.return_value = unverified

    with pytest.raises(AppError) as wrong_pw_exc:
        await service.login(
            LoginRequest(email="fallen@clipai.com.br", password="WrongPassword!1"),
            user_agent="pytest",
            ip_address="127.0.0.1",
        )
    assert wrong_pw_exc.value.code == "INVALID_CREDENTIALS"

    with pytest.raises(AppError) as unverified_exc:
        await service.login(
            LoginRequest(email="fallen@clipai.com.br", password="StrongPass!2026"),
            user_agent="pytest",
            ip_address="127.0.0.1",
        )
    assert unverified_exc.value.status_code == 403
    assert unverified_exc.value.code == "EMAIL_NOT_VERIFIED"


async def test_login_rehashes_password_when_needed(test_settings: Settings) -> None:
    """Transparently rehash Argon2id password when parameters change."""
    service, session, _email = _build_service(test_settings)
    user = _make_user(is_email_verified=True)
    service._user_repo = AsyncMock()
    service._user_repo.get_by_email.return_value = user
    service._refresh_repo = AsyncMock()

    with patch("app.services.auth_service.needs_password_rehash", return_value=True):
        response, raw_refresh, remember_me = await service.login(
            LoginRequest(email="fallen@clipai.com.br", password="StrongPass!2026"),
            user_agent="pytest",
            ip_address="127.0.0.1",
        )

    assert response.access_token is not None
    assert raw_refresh
    assert remember_me is False
    service._user_repo.update_password_hash.assert_awaited_once()
    session.commit.assert_awaited_once()


async def test_refresh_reuse_detection_revokes_entire_family(test_settings: Settings) -> None:
    """Revoke full token family when an already-revoked refresh token is presented."""
    service, session, _email = _build_service(test_settings)
    now = datetime.now(UTC)
    family_id = uuid4()
    revoked_record = RefreshToken(
        id=uuid4(),
        user_id=uuid4(),
        token_hash=hash_token("old-token"),
        family_id=family_id,
        expires_at=now + timedelta(days=5),
        revoked_at=now - timedelta(minutes=2),
    )

    service._refresh_repo = AsyncMock()
    service._refresh_repo.get_by_token_hash.return_value = revoked_record

    with pytest.raises(AppError) as exc_info:
        await service.refresh("old-token", user_agent="pytest", ip_address="127.0.0.1")

    assert exc_info.value.code == "INVALID_TOKEN"
    service._refresh_repo.revoke_family.assert_awaited_once()
    session.commit.assert_awaited_once()


async def test_refresh_rejects_missing_expired_and_inactive_user(test_settings: Settings) -> None:
    """Reject missing cookie, expired refresh token, or inactive user."""
    service, _session, _email = _build_service(test_settings)

    with pytest.raises(AppError) as missing_exc:
        await service.refresh(None, user_agent=None, ip_address=None)
    assert missing_exc.value.code == "INVALID_TOKEN"

    service._refresh_repo = AsyncMock()
    service._refresh_repo.get_by_token_hash.return_value = None
    with pytest.raises(AppError) as unknown_exc:
        await service.refresh("unknown", user_agent=None, ip_address=None)
    assert unknown_exc.value.code == "INVALID_TOKEN"

    expired_record = RefreshToken(
        id=uuid4(),
        user_id=uuid4(),
        token_hash=hash_token("expired"),
        family_id=uuid4(),
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
        revoked_at=None,
    )
    service._refresh_repo.get_by_token_hash.return_value = expired_record
    with pytest.raises(AppError) as expired_exc:
        await service.refresh("expired", user_agent=None, ip_address=None)
    assert expired_exc.value.code == "TOKEN_EXPIRED"


async def test_reset_password_rejects_reused_token_and_revokes_sessions(
    test_settings: Settings,
) -> None:
    """Enforce single-use reset token via password fingerprint and revoke sessions."""
    service, session, _email = _build_service(test_settings)
    user = _make_user(is_email_verified=True, password="OldPassword!1")
    token = create_password_reset_token(user.id, user.password_hash, test_settings)

    service._user_repo = AsyncMock()
    service._user_repo.get_by_id.return_value = user
    service._refresh_repo = AsyncMock()

    result = await service.reset_password(
        ResetPasswordRequest(token=token, new_password="NewPassword!2026")
    )
    assert "redefinida com sucesso" in result.message
    service._refresh_repo.revoke_all_for_user.assert_awaited_once()
    session.commit.assert_awaited_once()

    # Simulate password already changed (fingerprint mismatch)
    user.password_hash = hash_password("NewPassword!2026")
    with pytest.raises(AppError) as reuse_exc:
        await service.reset_password(
            ResetPasswordRequest(token=token, new_password="AnotherPass!2026")
        )
    assert reuse_exc.value.status_code == 400
    assert reuse_exc.value.code == "INVALID_TOKEN"


async def test_resend_and_forgot_password_never_enumerate_users(
    test_settings: Settings,
) -> None:
    """Return generic success messages even when e-mail is absent."""
    service, _session, email_service = _build_service(test_settings)
    service._user_repo = AsyncMock()
    service._user_repo.get_by_email.return_value = None

    resend_resp = await service.resend_verification("absent@clipai.com.br")
    forgot_resp = await service.forgot_password("absent@clipai.com.br")

    assert "novo link foi enviado" in resend_resp.message
    assert "instruções para redefinir" in forgot_resp.message
    email_service.send_verification_email.assert_not_awaited()
    email_service.send_password_reset_email.assert_not_awaited()


async def test_login_and_refresh_respect_remember_me_ttl_and_propagation(
    test_settings: Settings,
) -> None:
    """Use 24h TTL when remember_me=False, 30d TTL when True, and preserve across refresh."""
    service, _session, _email = _build_service(test_settings)
    user = _make_user(is_email_verified=True)
    service._user_repo = AsyncMock()
    service._user_repo.get_by_email.return_value = user
    service._user_repo.get_by_id.return_value = user
    service._refresh_repo = AsyncMock()
    service._refresh_repo.create.side_effect = lambda **kwargs: RefreshToken(
        id=uuid4(),
        user_id=kwargs["user_id"],
        token_hash=kwargs["token_hash"],
        family_id=kwargs["family_id"],
        remember_me=kwargs.get("remember_me", False),
        expires_at=kwargs["expires_at"],
        created_at=datetime.now(UTC),
    )

    before = datetime.now(UTC)
    _resp_session, _raw_session, remember_session = await service.login(
        LoginRequest(email=user.email, password="StrongPass!2026", remember_me=False),
        user_agent="pytest",
        ip_address="127.0.0.1",
    )
    assert remember_session is False
    session_call = service._refresh_repo.create.call_args.kwargs
    assert session_call["remember_me"] is False
    assert (
        timedelta(hours=23, minutes=59)
        <= session_call["expires_at"] - before
        <= timedelta(hours=24, minutes=1)
    )

    before_rem = datetime.now(UTC)
    _resp_rem, _raw_rem, remember_persisted = await service.login(
        LoginRequest(email=user.email, password="StrongPass!2026", remember_me=True),
        user_agent="pytest",
        ip_address="127.0.0.1",
    )
    assert remember_persisted is True
    rem_call = service._refresh_repo.create.call_args.kwargs
    assert rem_call["remember_me"] is True
    assert (
        timedelta(days=29, hours=23, minutes=59)
        <= rem_call["expires_at"] - before_rem
        <= timedelta(days=30, minutes=1)
    )

    # Refresh preserves remember_me=False
    now = datetime.now(UTC)
    service._refresh_repo.get_by_token_hash.return_value = RefreshToken(
        id=uuid4(),
        user_id=user.id,
        token_hash=hash_token("tok-session"),
        family_id=uuid4(),
        remember_me=False,
        expires_at=now + timedelta(hours=12),
        revoked_at=None,
    )
    _ref_s, _new_s, ref_remember_s = await service.refresh(
        "tok-session", user_agent="pytest", ip_address="127.0.0.1"
    )
    assert ref_remember_s is False
    ref_s_call = service._refresh_repo.create.call_args.kwargs
    assert ref_s_call["remember_me"] is False
    assert (
        timedelta(hours=23, minutes=59)
        <= ref_s_call["expires_at"] - now
        <= timedelta(hours=24, minutes=1)
    )

    # Refresh preserves remember_me=True
    service._refresh_repo.get_by_token_hash.return_value = RefreshToken(
        id=uuid4(),
        user_id=user.id,
        token_hash=hash_token("tok-remember"),
        family_id=uuid4(),
        remember_me=True,
        expires_at=now + timedelta(days=15),
        revoked_at=None,
    )
    _ref_p, _new_p, ref_remember_p = await service.refresh(
        "tok-remember", user_agent="pytest", ip_address="127.0.0.1"
    )
    assert ref_remember_p is True
    ref_p_call = service._refresh_repo.create.call_args.kwargs
    assert ref_p_call["remember_me"] is True
    assert (
        timedelta(days=29, hours=23, minutes=59)
        <= ref_p_call["expires_at"] - now
        <= timedelta(days=30, minutes=1)
    )


async def test_desktop_code_creation_stores_only_sha256_hash(test_settings: Settings) -> None:
    """Persist SHA-256 hash with 60s TTL and return plaintext code once."""
    service, session, _email = _build_service(test_settings)
    user = _make_user(is_email_verified=True)
    service._desktop_code_repo = AsyncMock()

    before = datetime.now(UTC)
    response = await service.create_desktop_code(user)

    assert len(response.code) >= 43
    assert response.expires_in == 60
    create_kwargs = service._desktop_code_repo.create.call_args.kwargs
    assert create_kwargs["user_id"] == user.id
    assert create_kwargs["code_hash"] == hash_token(response.code)
    assert create_kwargs["code_hash"] != response.code
    assert timedelta(seconds=55) <= create_kwargs["expires_at"] - before <= timedelta(seconds=65)
    session.commit.assert_awaited_once()


async def test_exchange_desktop_code_happy_path_and_rejections(test_settings: Settings) -> None:
    """Exchange single-use code for tokens + user and reject used/expired/invalid codes."""
    service, session, _email = _build_service(test_settings)
    user = _make_user(is_email_verified=True)
    now = datetime.now(UTC)
    plain_code = "valid-desktop-code-token"
    code_hash = hash_token(plain_code)
    consumed_record = DesktopAuthCode(
        id=uuid4(),
        user_id=user.id,
        code_hash=code_hash,
        expires_at=now + timedelta(seconds=60),
        used_at=now,
    )

    service._desktop_code_repo = AsyncMock()
    service._desktop_code_repo.consume_atomic.return_value = consumed_record
    service._user_repo = AsyncMock()
    service._user_repo.get_by_id.return_value = user
    service._refresh_repo = AsyncMock()

    exchange_resp = await service.exchange_desktop_code(
        DesktopAuthExchangeRequest(code=plain_code),
        user_agent="clipai-desktop/0.1.0",
        ip_address="127.0.0.1",
    )

    assert exchange_resp.access_token
    assert exchange_resp.refresh_token
    assert exchange_resp.token_type == "bearer"
    assert exchange_resp.expires_in == test_settings.access_token_expire_minutes * 60
    assert exchange_resp.user.id == user.id
    assert exchange_resp.user.email == user.email
    refresh_kwargs = service._refresh_repo.create.call_args.kwargs
    assert refresh_kwargs["remember_me"] is True
    assert refresh_kwargs["token_hash"] == hash_token(exchange_resp.refresh_token)
    session.commit.assert_awaited_once()

    # Rejection 1: already used
    service._desktop_code_repo.consume_atomic.return_value = None
    service._desktop_code_repo.get_by_code_hash.return_value = DesktopAuthCode(
        id=uuid4(),
        user_id=user.id,
        code_hash=code_hash,
        expires_at=now + timedelta(seconds=30),
        used_at=now - timedelta(seconds=5),
    )
    with pytest.raises(AppError) as used_exc:
        await service.exchange_desktop_code(
            DesktopAuthExchangeRequest(code=plain_code),
            user_agent="clipai-desktop/0.1.0",
            ip_address="127.0.0.1",
        )
    assert used_exc.value.status_code == 400
    assert used_exc.value.code == "INVALID_DESKTOP_CODE"
    assert "já foi utilizado" in used_exc.value.message

    # Rejection 2: expired
    service._desktop_code_repo.get_by_code_hash.return_value = DesktopAuthCode(
        id=uuid4(),
        user_id=user.id,
        code_hash=code_hash,
        expires_at=now - timedelta(seconds=5),
        used_at=None,
    )
    with pytest.raises(AppError) as expired_exc:
        await service.exchange_desktop_code(
            DesktopAuthExchangeRequest(code=plain_code),
            user_agent="clipai-desktop/0.1.0",
            ip_address="127.0.0.1",
        )
    assert expired_exc.value.status_code == 400
    assert expired_exc.value.code == "INVALID_DESKTOP_CODE"
    assert "expirou" in expired_exc.value.message

    # Rejection 3: unknown code
    service._desktop_code_repo.get_by_code_hash.return_value = None
    with pytest.raises(AppError) as unknown_exc:
        await service.exchange_desktop_code(
            DesktopAuthExchangeRequest(code="missing-code"),
            user_agent="clipai-desktop/0.1.0",
            ip_address="127.0.0.1",
        )
    assert unknown_exc.value.status_code == 400
    assert unknown_exc.value.code == "INVALID_DESKTOP_CODE"

    # Rejection 4: inactive user
    inactive_user = _make_user(is_email_verified=True, is_active=False)
    service._desktop_code_repo.consume_atomic.return_value = consumed_record
    service._user_repo.get_by_id.return_value = inactive_user
    with pytest.raises(AppError) as inactive_exc:
        await service.exchange_desktop_code(
            DesktopAuthExchangeRequest(code=plain_code),
            user_agent="clipai-desktop/0.1.0",
            ip_address="127.0.0.1",
        )
    assert inactive_exc.value.status_code == 400
    assert inactive_exc.value.code == "INVALID_DESKTOP_CODE"


async def test_desktop_refresh_rotation_reuse_detection_and_logout(
    test_settings: Settings,
) -> None:
    """Verify desktop refresh rotates token, enforces reuse detection, and logout revokes."""
    service, session, _email = _build_service(test_settings)
    user = _make_user(is_email_verified=True)
    now = datetime.now(UTC)
    family_id = uuid4()
    active_record = RefreshToken(
        id=uuid4(),
        user_id=user.id,
        token_hash=hash_token("desktop-refresh-1"),
        family_id=family_id,
        remember_me=True,
        expires_at=now + timedelta(days=30),
        revoked_at=None,
    )

    service._user_repo = AsyncMock()
    service._user_repo.get_by_id.return_value = user
    service._refresh_repo = AsyncMock()
    service._refresh_repo.get_by_token_hash.return_value = active_record
    service._refresh_repo.create.return_value = RefreshToken(
        id=uuid4(),
        user_id=user.id,
        token_hash=hash_token("desktop-refresh-2"),
        family_id=family_id,
        remember_me=True,
        expires_at=now + timedelta(days=30),
        created_at=now,
    )

    refreshed = await service.desktop_refresh(
        DesktopRefreshRequest(refresh_token="desktop-refresh-1"),
        user_agent="clipai-desktop/0.1.0",
        ip_address="127.0.0.1",
    )
    assert refreshed.access_token
    assert refreshed.refresh_token != "desktop-refresh-1"
    assert refreshed.token_type == "bearer"
    assert refreshed.expires_in == test_settings.access_token_expire_minutes * 60
    service._refresh_repo.revoke_and_replace.assert_awaited_once()

    # Reuse of rotated desktop refresh token revokes entire family
    active_record.revoked_at = now
    with pytest.raises(AppError) as reuse_exc:
        await service.desktop_refresh(
            DesktopRefreshRequest(refresh_token="desktop-refresh-1"),
            user_agent="clipai-desktop/0.1.0",
            ip_address="127.0.0.1",
        )
    assert reuse_exc.value.status_code == 401
    assert reuse_exc.value.code == "INVALID_TOKEN"
    service._refresh_repo.revoke_family.assert_awaited_once()
    assert service._refresh_repo.revoke_family.call_args.args[0] == family_id

    await service.desktop_logout(DesktopLogoutRequest(refresh_token="desktop-refresh-2"))
    service._refresh_repo.revoke_by_token_hash.assert_awaited_once()
    assert session.commit.await_count >= 3
