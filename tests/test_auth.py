import base64
import hashlib
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from aiohttp import ClientResponseError, ContentTypeError

from pytboss.auth import (
    API_URL,
    AUTH0_AUDIENCE,
    AUTH0_CLIENT_ID,
    AUTH0_DOMAIN,
    AUTH0_REDIRECT_URI,
    AUTH0_SCOPES,
    Auth0Tokens,
    PKCEAuthorization,
    async_authenticate_auth0,
    async_exchange_auth0_code,
    async_login,
    async_login_auth0,
    async_login_legacy,
    async_login_with_refresh_token,
    async_refresh_auth0_token,
    create_auth0_authorization_url,
    parse_auth0_callback,
)
from pytboss.exceptions import Unauthorized


def make_response(
    *,
    status: int = 200,
    response_json: dict | None = None,
    json_side_effect=None,
    text: str = "",
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
) -> MagicMock:
    response = MagicMock()
    response.status = status
    response.headers = headers or {}
    cookie_jar: SimpleCookie = SimpleCookie()
    for key, value in (cookies or {}).items():
        cookie_jar[key] = value
    response.cookies = cookie_jar
    response.json = AsyncMock(return_value=response_json, side_effect=json_side_effect)
    response.text = AsyncMock(return_value=text)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=response)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


def make_session(
    response_json: dict | None = None,
    json_side_effect=None,
    status: int = 200,
) -> MagicMock:
    session = MagicMock()
    session.post.return_value = make_response(
        status=status,
        response_json=response_json,
        json_side_effect=json_side_effect,
    )
    return session


async def test_async_login_uses_auth0():
    session = MagicMock()
    tokens = Auth0Tokens(access_token="auth0-jwt", refresh_token="auth0-refresh")
    expected_headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": "Bearer dansons-token",
    }
    with (
        patch(
            "pytboss.auth.async_authenticate_auth0",
            AsyncMock(return_value=tokens),
        ) as auth_mock,
        patch(
            "pytboss.auth.async_login_auth0",
            AsyncMock(return_value=expected_headers),
        ) as exchange_mock,
    ):
        headers = await async_login(session, "me@example.com", "hunter2")
    assert headers == expected_headers
    auth_mock.assert_awaited_once_with(session, "me@example.com", "hunter2")
    exchange_mock.assert_awaited_once_with(session, "auth0-jwt")


async def test_async_login_legacy_success():
    session = make_session(
        {
            "status": "success",
            "message": None,
            "data": {"token": "abc123", "token_expiration": "2026-01-01T00:00:00Z"},
            "errors": None,
        }
    )
    headers = await async_login_legacy(session, "me@example.com", "hunter2")
    assert headers == {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": "Bearer abc123",
    }
    session.post.assert_called_once_with(
        f"{API_URL}/login/app",
        json={"email": "me@example.com", "password": "hunter2"},
    )


async def test_async_login_legacy_bad_credentials():
    # Live API shape: HTTP 404 with an "errors" (plural) object.
    session = make_session(
        {
            "status": "error",
            "error_code": "UNIDENTIFIED_CUSTOMER",
            "message": "Error",
            "errors": {
                "message": (
                    "Customer not found or password entered incorrectly. "
                    "Please try again."
                )
            },
        }
    )
    with pytest.raises(Unauthorized, match="Customer not found"):
        await async_login_legacy(session, "me@example.com", "wrong")


async def test_async_login_legacy_non_json_response():
    session = make_session(
        json_side_effect=ContentTypeError(request_info=None, history=())
    )
    with pytest.raises(Unauthorized, match="non-JSON"):
        await async_login_legacy(session, "me@example.com", "hunter2")


async def test_async_login_legacy_non_json_http_error():
    session = make_session(
        json_side_effect=ContentTypeError(request_info=None, history=())
    )
    response = session.post.return_value.__aenter__.return_value
    response.raise_for_status.side_effect = ClientResponseError(
        request_info=None, history=(), status=502
    )
    with pytest.raises(ClientResponseError):
        await async_login_legacy(session, "me@example.com", "hunter2")


def test_create_auth0_authorization_url():
    auth = create_auth0_authorization_url()
    parsed = urlparse(auth.url)
    assert parsed.scheme == "https"
    assert parsed.netloc == AUTH0_DOMAIN
    assert parsed.path == "/authorize"

    params = parse_qs(parsed.query)
    assert params["response_type"] == ["code"]
    assert params["client_id"] == [AUTH0_CLIENT_ID]
    assert params["redirect_uri"] == [AUTH0_REDIRECT_URI]
    assert params["scope"] == [AUTH0_SCOPES]
    assert params["audience"] == [AUTH0_AUDIENCE]
    assert params["code_challenge_method"] == ["S256"]
    assert params["state"] == [auth.state]
    assert params["prompt"] == ["login"]

    expected_challenge = (
        base64.urlsafe_b64encode(
            hashlib.sha256(auth.code_verifier.encode("ascii")).digest()
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    assert params["code_challenge"] == [expected_challenge]


def test_create_auth0_authorization_url_without_prompt():
    auth = create_auth0_authorization_url(prompt=None)
    params = parse_qs(urlparse(auth.url).query)
    assert "prompt" not in params


def test_parse_auth0_callback_success():
    callback = f"{AUTH0_REDIRECT_URI}?code=auth-code-123&state=expected-state"
    assert parse_auth0_callback(callback, expected_state="expected-state") == (
        "auth-code-123"
    )


def test_parse_auth0_callback_state_mismatch():
    callback = f"{AUTH0_REDIRECT_URI}?code=auth-code-123&state=wrong-state"
    with pytest.raises(Unauthorized, match="State mismatch"):
        parse_auth0_callback(callback, expected_state="expected-state")


def test_parse_auth0_callback_error():
    callback = (
        f"{AUTH0_REDIRECT_URI}?error=access_denied&error_description=User%20cancelled"
    )
    with pytest.raises(Unauthorized, match="User cancelled"):
        parse_auth0_callback(callback)


def test_parse_auth0_callback_missing_code():
    callback = f"{AUTH0_REDIRECT_URI}?state=expected-state"
    with pytest.raises(Unauthorized, match="Missing authorization code"):
        parse_auth0_callback(callback, expected_state="expected-state")


async def test_async_authenticate_auth0_success():
    fixed_auth = PKCEAuthorization(
        url=f"https://{AUTH0_DOMAIN}/authorize?state=csrf-state",
        code_verifier="pkce-verifier",
        state="csrf-state",
        redirect_uri=AUTH0_REDIRECT_URI,
    )
    session = MagicMock()
    session.get.side_effect = [
        # 1. GET /authorize -> 302 /u/login + sets cookies
        make_response(
            status=302,
            headers={"Location": "/u/login?state=form-state-1"},
            cookies={"did": "did-val", "auth0": "auth0-val"},
        ),
        # 2. GET /u/login -> 200 HTML form
        make_response(
            status=200,
            text=(
                '<form method="POST">'
                '<input type="hidden" name="state" value="form-state-1"/>'
                "</form>"
            ),
        ),
        # 4. GET /authorize/resume -> 302 custom scheme callback
        make_response(
            status=302,
            headers={
                "Location": f"{AUTH0_REDIRECT_URI}?code=auth-code-xyz&state=csrf-state"
            },
        ),
    ]
    session.post.side_effect = [
        # 3. POST /u/login -> 302 /authorize/resume
        make_response(
            status=302,
            headers={"Location": "/authorize/resume?state=form-state-1"},
        ),
        # 5. POST /oauth/token -> Auth0 tokens
        make_response(
            status=200,
            response_json={
                "access_token": "auth0-access-jwt",
                "refresh_token": "auth0-refresh-1",
                "id_token": "auth0-id-jwt",
                "token_type": "Bearer",
                "expires_in": 86400,
            },
        ),
    ]

    with patch("pytboss.auth.create_auth0_authorization_url", return_value=fixed_auth):
        tokens = await async_authenticate_auth0(session, "me@example.com", "hunter2")

    assert tokens == Auth0Tokens(
        access_token="auth0-access-jwt",
        refresh_token="auth0-refresh-1",
        id_token="auth0-id-jwt",
        token_type="Bearer",
        expires_in=86400,
    )
    # Verify cookies from /authorize were forwarded to /u/login POST and /authorize/resume.
    form_post_call = session.post.call_args_list[0]
    assert (
        form_post_call.args[0] == f"https://{AUTH0_DOMAIN}/u/login?state=form-state-1"
    )
    assert form_post_call.kwargs["data"] == {
        "state": "form-state-1",
        "username": "me@example.com",
        "password": "hunter2",
        "action": "default",
    }
    assert form_post_call.kwargs["cookies"] == {"did": "did-val", "auth0": "auth0-val"}


async def test_async_authenticate_auth0_wrong_credentials():
    fixed_auth = PKCEAuthorization(
        url=f"https://{AUTH0_DOMAIN}/authorize?state=csrf-state",
        code_verifier="pkce-verifier",
        state="csrf-state",
        redirect_uri=AUTH0_REDIRECT_URI,
    )
    error_html = (
        '<span class="ulp-input-error-message screen-reader-only" '
        'data-error-code="wrong-email-credentials">SR text</span>'
        '<span id="error-element-password" class="ulp-input-error-message" '
        'data-error-code="wrong-email-credentials">'
        "<svg><title>Error</title></svg>Wrong email or password</span>"
    )
    session = MagicMock()
    session.get.return_value = make_response(
        status=200,
        text='<input type="hidden" name="state" value="form-state-1"/>',
    )
    session.post.return_value = make_response(status=400, text=error_html)

    with (
        patch("pytboss.auth.create_auth0_authorization_url", return_value=fixed_auth),
        pytest.raises(Unauthorized, match="Wrong email or password"),
    ):
        await async_authenticate_auth0(session, "me@example.com", "wrong")


async def test_async_authenticate_auth0_captcha_required():
    fixed_auth = PKCEAuthorization(
        url=f"https://{AUTH0_DOMAIN}/authorize?state=csrf-state",
        code_verifier="pkce-verifier",
        state="csrf-state",
        redirect_uri=AUTH0_REDIRECT_URI,
    )
    session = MagicMock()
    session.get.return_value = make_response(
        status=200,
        text=(
            '<input type="hidden" name="state" value="form-state-1"/>'
            '<div data-captcha-sitekey="site-key-123"></div>'
        ),
    )

    with (
        patch("pytboss.auth.create_auth0_authorization_url", return_value=fixed_auth),
        pytest.raises(Unauthorized, match="CAPTCHA"),
    ):
        await async_authenticate_auth0(session, "me@example.com", "hunter2")
    session.post.assert_not_called()


async def test_async_authenticate_auth0_missing_form_state():
    fixed_auth = PKCEAuthorization(
        url=f"https://{AUTH0_DOMAIN}/authorize?state=csrf-state",
        code_verifier="pkce-verifier",
        state="csrf-state",
        redirect_uri=AUTH0_REDIRECT_URI,
    )
    session = MagicMock()
    session.get.return_value = make_response(status=200, text="<html>no form</html>")

    with (
        patch("pytboss.auth.create_auth0_authorization_url", return_value=fixed_auth),
        pytest.raises(Unauthorized, match="state field"),
    ):
        await async_authenticate_auth0(session, "me@example.com", "hunter2")


async def test_async_exchange_auth0_code_success():
    session = make_session(
        {
            "access_token": "auth0-access-jwt",
            "refresh_token": "auth0-refresh-1",
            "id_token": "auth0-id-jwt",
            "token_type": "Bearer",
            "expires_in": 86400,
        }
    )
    tokens = await async_exchange_auth0_code(session, "code-123", "verifier-456")
    assert tokens == Auth0Tokens(
        access_token="auth0-access-jwt",
        refresh_token="auth0-refresh-1",
        id_token="auth0-id-jwt",
        token_type="Bearer",
        expires_in=86400,
    )
    session.post.assert_called_once_with(
        f"https://{AUTH0_DOMAIN}/oauth/token",
        json={
            "grant_type": "authorization_code",
            "client_id": AUTH0_CLIENT_ID,
            "code": "code-123",
            "code_verifier": "verifier-456",
            "redirect_uri": AUTH0_REDIRECT_URI,
        },
    )


async def test_async_exchange_auth0_code_error():
    session = make_session(
        {
            "error": "invalid_grant",
            "error_description": "Invalid authorization code",
        },
        status=403,
    )
    with pytest.raises(Unauthorized, match="Invalid authorization code"):
        await async_exchange_auth0_code(session, "bad-code", "verifier-456")


async def test_async_exchange_auth0_code_non_json_response():
    session = make_session(
        json_side_effect=ContentTypeError(request_info=None, history=())
    )
    with pytest.raises(Unauthorized, match="non-JSON"):
        await async_exchange_auth0_code(session, "code-123", "verifier-456")


async def test_async_exchange_auth0_code_missing_access_token():
    session = make_session({"token_type": "Bearer"})
    with pytest.raises(Unauthorized, match="did not include an access token"):
        await async_exchange_auth0_code(session, "code-123", "verifier-456")


async def test_async_refresh_auth0_token_rotated():
    session = make_session(
        {
            "access_token": "auth0-access-2",
            "refresh_token": "auth0-refresh-2",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
    )
    tokens = await async_refresh_auth0_token(session, "auth0-refresh-1")
    assert tokens == Auth0Tokens(
        access_token="auth0-access-2",
        refresh_token="auth0-refresh-2",
        id_token=None,
        token_type="Bearer",
        expires_in=3600,
    )
    session.post.assert_called_once_with(
        f"https://{AUTH0_DOMAIN}/oauth/token",
        json={
            "grant_type": "refresh_token",
            "client_id": AUTH0_CLIENT_ID,
            "refresh_token": "auth0-refresh-1",
        },
    )


async def test_async_refresh_auth0_token_preserves_existing_when_unrotated():
    session = make_session(
        {
            "access_token": "auth0-access-2",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
    )
    tokens = await async_refresh_auth0_token(session, "auth0-refresh-1")
    assert tokens.access_token == "auth0-access-2"
    assert tokens.refresh_token == "auth0-refresh-1"


async def test_async_refresh_auth0_token_invalid():
    session = make_session(
        {
            "error": "invalid_grant",
            "error_description": "Unknown or invalid refresh token.",
        },
        status=403,
    )
    with pytest.raises(Unauthorized, match="Unknown or invalid refresh token"):
        await async_refresh_auth0_token(session, "bad-refresh")


async def test_async_login_auth0_success():
    session = make_session(
        {
            "status": "success",
            "message": None,
            "data": {"token": "dansons-token-123"},
            "errors": None,
        }
    )
    headers = await async_login_auth0(session, "auth0-access-jwt")
    assert headers == {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": "Bearer dansons-token-123",
    }
    session.post.assert_called_once_with(
        f"{API_URL}/login/auth0",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": "Bearer auth0-access-jwt",
        },
    )


async def test_async_login_auth0_invalid_token():
    # Live API shape returned by POST /api/v1/login/auth0 on invalid JWT.
    session = make_session(
        {
            "status": "failed",
            "message": "The Auth0 access token is malformed.",
            "data": None,
            "errors": {
                "code": "auth0_invalid_token",
                "message": "The Auth0 access token is malformed.",
            },
        },
        status=401,
    )
    with pytest.raises(Unauthorized, match="malformed"):
        await async_login_auth0(session, "invalid")


async def test_async_login_auth0_email_verification_required():
    session = make_session(
        {
            "status": "failed",
            "message": "Email verification required.",
            "data": None,
            "errors": {
                "code": "email_verification_required",
                "message": "Please verify your email address.",
            },
        },
        status=403,
    )
    with pytest.raises(Unauthorized, match="verify your email"):
        await async_login_auth0(session, "auth0-access-jwt")


async def test_async_login_auth0_202_rejected():
    session = make_session(
        {
            "status": "success",
            "message": "Pending account provisioning",
            "data": {"token": "dansons-token-123"},
        },
        status=202,
    )
    with pytest.raises(Unauthorized, match="Pending account provisioning"):
        await async_login_auth0(session, "auth0-access-jwt")


async def test_async_login_auth0_non_json_response():
    session = make_session(
        json_side_effect=ContentTypeError(request_info=None, history=())
    )
    with pytest.raises(Unauthorized, match="non-JSON"):
        await async_login_auth0(session, "auth0-access-jwt")


async def test_async_login_auth0_non_json_http_error():
    session = make_session(
        json_side_effect=ContentTypeError(request_info=None, history=())
    )
    response = session.post.return_value.__aenter__.return_value
    response.raise_for_status.side_effect = ClientResponseError(
        request_info=None, history=(), status=502
    )
    with pytest.raises(ClientResponseError):
        await async_login_auth0(session, "auth0-access-jwt")


async def test_async_login_with_refresh_token():
    session = MagicMock()
    session.post.side_effect = [
        make_response(
            status=200,
            response_json={
                "access_token": "auth0-access-jwt",
                "refresh_token": "auth0-refresh-2",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        ),
        make_response(
            status=200,
            response_json={
                "status": "success",
                "data": {"token": "dansons-token-999"},
            },
        ),
    ]

    headers, tokens = await async_login_with_refresh_token(session, "auth0-refresh-1")
    assert headers == {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": "Bearer dansons-token-999",
    }
    assert tokens == Auth0Tokens(
        access_token="auth0-access-jwt",
        refresh_token="auth0-refresh-2",
        id_token=None,
        token_type="Bearer",
        expires_in=3600,
    )
