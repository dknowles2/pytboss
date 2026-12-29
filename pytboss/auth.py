"""Functions to log in to the PitBoss cloud API."""

import base64
import hashlib
import secrets
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from aiohttp import ClientSession, ContentTypeError

from .exceptions import Unauthorized

API_URL = "https://api-prod.dansonscorp.com/api/v1"

AUTH0_DOMAIN = "login.pitboss-grills.com"
AUTH0_CLIENT_ID = "xJR3s23r6ihYQx5dR8q2ZhmswnqV25fC"
AUTH0_AUDIENCE = "https://api-prod.dansonscorp.com"
AUTH0_SCOPES = "openid profile email offline_access"
AUTH0_REDIRECT_URI = (
    "com.pitbossgrills.app.auth0://login.pitboss-grills.com"
    "/android/com.pitbossgrills.app/callback"
)

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 10


@dataclass(frozen=True)
class PKCEAuthorization:
    """PKCE authorization request parameters for Auth0 Universal Login."""

    url: str
    code_verifier: str
    state: str
    redirect_uri: str


@dataclass(frozen=True)
class Auth0Tokens:
    """Tokens returned by Auth0's ``/oauth/token`` endpoint."""

    access_token: str
    refresh_token: str | None = None
    id_token: str | None = None
    token_type: str = "Bearer"
    expires_in: int | None = None


class _Auth0LoginPageParser(HTMLParser):
    """Extracts the form ``state``, CAPTCHA presence, and error text from Auth0 HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.form_state: str | None = None
        self.has_captcha: bool = False
        self.error_code: str | None = None
        self._error_depth: int = 0
        self._in_svg: int = 0
        self._error_chunks: list[str] = []

    @property
    def error_message(self) -> str | None:
        text = " ".join("".join(self._error_chunks).split())
        if text:
            return text
        return self.error_code

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "input" and attr_map.get("name") == "state" and not self.form_state:
            value = attr_map.get("value")
            if value:
                self.form_state = value
        if attr_map.get("data-captcha-sitekey"):
            self.has_captcha = True
        if self._error_depth > 0:
            self._error_depth += 1
            if tag == "svg":
                self._in_svg += 1
        elif (
            self.error_code is None
            and (code := attr_map.get("data-error-code"))
            and "screen-reader-only" not in (attr_map.get("class") or "")
        ):
            self.error_code = code
            self._error_depth = 1

    def handle_endtag(self, tag: str) -> None:
        if self._error_depth > 0:
            if tag == "svg" and self._in_svg > 0:
                self._in_svg -= 1
            self._error_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._error_depth > 0 and self._in_svg == 0:
            self._error_chunks.append(data)


def _dansons_auth_headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }


def _pkce_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def create_auth0_authorization_url(
    *,
    redirect_uri: str = AUTH0_REDIRECT_URI,
    scope: str = AUTH0_SCOPES,
    audience: str = AUTH0_AUDIENCE,
    domain: str = AUTH0_DOMAIN,
    client_id: str = AUTH0_CLIENT_ID,
    prompt: str | None = "login",
) -> PKCEAuthorization:
    """Build an Auth0 PKCE authorization URL for interactive sign-in.

    The PitBoss Auth0 native client only enables the ``authorization_code``
    (PKCE) and ``refresh_token`` grant types. Callers open the returned
    :attr:`PKCEAuthorization.url` in a browser, capture the redirect to
    ``redirect_uri``, pass it to :func:`parse_auth0_callback`, and exchange
    the authorization code with :func:`async_exchange_auth0_code`.
    """
    code_verifier = secrets.token_urlsafe(32)
    state = secrets.token_urlsafe(32)
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "audience": audience,
        "code_challenge": _pkce_challenge(code_verifier),
        "code_challenge_method": "S256",
        "state": state,
    }
    if prompt is not None:
        params["prompt"] = prompt
    url = f"https://{domain}/authorize?{urlencode(params)}"
    return PKCEAuthorization(
        url=url,
        code_verifier=code_verifier,
        state=state,
        redirect_uri=redirect_uri,
    )


def parse_auth0_callback(
    callback_url: str, *, expected_state: str | None = None
) -> str:
    """Extract and validate the authorization code from an Auth0 callback URL.

    :param callback_url: Full redirect URL captured from the browser.
    :param expected_state: Optional ``state`` value from
        :class:`PKCEAuthorization` to verify against CSRF.
    :return: The authorization code to pass to :func:`async_exchange_auth0_code`.
    :raise pytboss.exceptions.Unauthorized: If the callback reports an error,
        fails state validation, or omits ``code``.
    """
    params = parse_qs(urlparse(callback_url).query)
    if "error" in params:
        description = params.get("error_description", params["error"])[0]
        raise Unauthorized(description)
    if expected_state is not None:
        state_values = params.get("state")
        if not state_values or not secrets.compare_digest(
            state_values[0], expected_state
        ):
            raise Unauthorized("State mismatch in Auth0 callback")
    codes = params.get("code")
    if not codes or not codes[0]:
        raise Unauthorized("Missing authorization code in Auth0 callback")
    return codes[0]


async def _async_auth0_token_request(
    session: ClientSession, domain: str, payload: dict[str, str]
) -> Auth0Tokens:
    async with session.post(f"https://{domain}/oauth/token", json=payload) as response:
        try:
            response_json: Any = await response.json()
        except ContentTypeError:
            response.raise_for_status()
            raise Unauthorized("Unexpected non-JSON response from Auth0 token endpoint")
        if not isinstance(response_json, dict):
            raise Unauthorized("Unexpected response from Auth0 token endpoint")
        if "error" in response_json or response.status >= 400:
            message = response_json.get("error_description") or response_json.get(
                "error", "Auth0 token request failed"
            )
            raise Unauthorized(str(message))
        access_token = response_json.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise Unauthorized("Auth0 token response did not include an access token")
        refresh_token = response_json.get("refresh_token")
        id_token = response_json.get("id_token")
        token_type = response_json.get("token_type", "Bearer")
        expires_in = response_json.get("expires_in")
        return Auth0Tokens(
            access_token=access_token,
            refresh_token=refresh_token if isinstance(refresh_token, str) else None,
            id_token=id_token if isinstance(id_token, str) else None,
            token_type=token_type if isinstance(token_type, str) else "Bearer",
            expires_in=expires_in if isinstance(expires_in, int) else None,
        )


async def async_exchange_auth0_code(
    session: ClientSession,
    code: str,
    code_verifier: str,
    *,
    redirect_uri: str = AUTH0_REDIRECT_URI,
    domain: str = AUTH0_DOMAIN,
    client_id: str = AUTH0_CLIENT_ID,
) -> Auth0Tokens:
    """Exchange an Auth0 authorization code and PKCE verifier for tokens.

    :param session: An open aiohttp session to send the request on.
    :param code: Authorization code from :func:`parse_auth0_callback`.
    :param code_verifier: PKCE verifier from :class:`PKCEAuthorization`.
    :param redirect_uri: Redirect URI matching the authorization request.
    :param domain: Auth0 tenant domain.
    :param client_id: Auth0 native application client ID.
    :raise pytboss.exceptions.Unauthorized: If Auth0 rejects the code.
    """
    payload = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
    }
    return await _async_auth0_token_request(session, domain, payload)


async def async_refresh_auth0_token(
    session: ClientSession,
    refresh_token: str,
    *,
    domain: str = AUTH0_DOMAIN,
    client_id: str = AUTH0_CLIENT_ID,
) -> Auth0Tokens:
    """Use an Auth0 refresh token to obtain a fresh access token.

    If Auth0 does not rotate the refresh token, the returned
    :class:`Auth0Tokens` retains ``refresh_token``.

    :param session: An open aiohttp session to send the request on.
    :param refresh_token: Previously obtained Auth0 refresh token.
    :param domain: Auth0 tenant domain.
    :param client_id: Auth0 native application client ID.
    :raise pytboss.exceptions.Unauthorized: If Auth0 rejects the refresh token.
    """
    payload = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_token,
    }
    tokens = await _async_auth0_token_request(session, domain, payload)
    if tokens.refresh_token is None:
        return Auth0Tokens(
            access_token=tokens.access_token,
            refresh_token=refresh_token,
            id_token=tokens.id_token,
            token_type=tokens.token_type,
            expires_in=tokens.expires_in,
        )
    return tokens


async def async_authenticate_auth0(
    session: ClientSession,
    email: str,
    password: str,
    *,
    redirect_uri: str = AUTH0_REDIRECT_URI,
    scope: str = AUTH0_SCOPES,
    audience: str = AUTH0_AUDIENCE,
    domain: str = AUTH0_DOMAIN,
    client_id: str = AUTH0_CLIENT_ID,
) -> Auth0Tokens:
    """Authenticate headlessly with Auth0 Universal Login using email and password.

    Performs the Auth0 PKCE ``authorization_code`` flow by loading the
    Universal Login page, submitting the login form, following redirects to
    ``redirect_uri``, and exchanging the resulting code at ``/oauth/token``.
    Cookies are tracked explicitly across redirects so this works even when
    ``session`` uses a :class:`aiohttp.DummyCookieJar`.

    :param session: An open aiohttp session to send the requests on.
    :param email: The PitBoss account email address.
    :param password: The PitBoss account password.
    :param redirect_uri: Redirect URI registered on the Auth0 client.
    :param scope: Space-delimited OAuth scopes.
    :param audience: Target API audience.
    :param domain: Auth0 tenant domain.
    :param client_id: Auth0 native application client ID.
    :raise pytboss.exceptions.Unauthorized: If credentials are rejected,
        CAPTCHA/interactive verification is required, or the flow fails.
    """
    auth = create_auth0_authorization_url(
        redirect_uri=redirect_uri,
        scope=scope,
        audience=audience,
        domain=domain,
        client_id=client_id,
    )
    cookies: dict[str, str] = {}

    def _collect_cookies(response: Any) -> None:
        for name, morsel in response.cookies.items():
            cookies[name] = morsel.value

    # Step 1: Follow /authorize redirects until we land on the login form.
    current_url = auth.url
    login_html = ""
    for _ in range(_MAX_REDIRECTS):
        async with session.get(
            current_url, cookies=cookies, allow_redirects=False
        ) as response:
            _collect_cookies(response)
            location = response.headers.get("Location")
            if response.status in _REDIRECT_STATUSES and location:
                current_url = urljoin(current_url, location)
                continue
            if response.status >= 400:
                raise Unauthorized(
                    f"Auth0 authorization failed with HTTP {response.status}"
                )
            login_html = await response.text()
            break
    else:
        raise Unauthorized("Too many redirects while loading Auth0 login page")

    parser = _Auth0LoginPageParser()
    parser.feed(login_html)
    if parser.has_captcha:
        raise Unauthorized("Auth0 login requires interactive CAPTCHA verification")
    if not parser.form_state:
        raise Unauthorized("Could not find state field on Auth0 login page")

    # Step 2: Submit credentials and follow redirects to the app callback URI.
    callback_url: str | None = None
    async with session.post(
        current_url,
        data={
            "state": parser.form_state,
            "username": email,
            "password": password,
            "action": "default",
        },
        cookies=cookies,
        allow_redirects=False,
    ) as response:
        _collect_cookies(response)
        status = response.status
        location = response.headers.get("Location")
        post_html = (
            "" if (status in _REDIRECT_STATUSES and location) else await response.text()
        )

    if not (status in _REDIRECT_STATUSES and location):
        err_parser = _Auth0LoginPageParser()
        err_parser.feed(post_html)
        raise Unauthorized(err_parser.error_message or "Auth0 login failed")

    next_url = urljoin(current_url, location)
    for _ in range(_MAX_REDIRECTS):
        if next_url.startswith(redirect_uri):
            callback_url = next_url
            break
        async with session.get(
            next_url, cookies=cookies, allow_redirects=False
        ) as response:
            _collect_cookies(response)
            location = response.headers.get("Location")
            if response.status in _REDIRECT_STATUSES and location:
                next_url = urljoin(next_url, location)
                continue
            err_parser = _Auth0LoginPageParser()
            err_parser.feed(await response.text())
            raise Unauthorized(err_parser.error_message or "Auth0 login failed")

    if callback_url is None:
        raise Unauthorized("Too many redirects while completing Auth0 login")

    code = parse_auth0_callback(callback_url, expected_state=auth.state)
    return await async_exchange_auth0_code(
        session,
        code,
        auth.code_verifier,
        redirect_uri=auth.redirect_uri,
        domain=domain,
        client_id=client_id,
    )


async def async_login_auth0(
    session: ClientSession, auth0_access_token: str
) -> dict[str, str]:
    """Exchange an Auth0 access token for Dansons cloud API auth headers.

    Calls ``POST /api/v1/login/auth0`` with the Auth0 access token in the
    ``Authorization: Bearer`` header, matching the PitBoss mobile app's
    ``AuthService.loginWithAuth0Tokens``.

    :param session: An open aiohttp session to send the request on.
    :param auth0_access_token: Auth0 JWT access token for
        :data:`AUTH0_AUDIENCE`.
    :raise pytboss.exceptions.Unauthorized: If the token is rejected, the
        account requires email verification, or the response omits a token.
    """
    async with session.post(
        f"{API_URL}/login/auth0",
        headers=_dansons_auth_headers(auth0_access_token),
    ) as response:
        try:
            response_json: Any = await response.json()
        except ContentTypeError:
            response.raise_for_status()
            raise Unauthorized("Unexpected non-JSON response from login endpoint")
        if not isinstance(response_json, dict):
            raise Unauthorized("Unexpected response from login endpoint")
        data = response_json.get("data")
        token = data.get("token") if isinstance(data, dict) else None
        if (
            response.status >= 400
            or response.status == 202
            or response_json.get("status") != "success"
            or not isinstance(token, str)
            or not token
        ):
            errors = response_json.get("errors")
            if isinstance(errors, dict) and errors.get("message"):
                message = str(errors["message"])
            elif response_json.get("message"):
                message = str(response_json["message"])
            else:
                message = "Auth0 login failed"
            raise Unauthorized(message)
        return _dansons_auth_headers(token)


async def async_login_with_refresh_token(
    session: ClientSession,
    refresh_token: str,
    *,
    domain: str = AUTH0_DOMAIN,
    client_id: str = AUTH0_CLIENT_ID,
) -> tuple[dict[str, str], Auth0Tokens]:
    """Refresh an Auth0 session and exchange it for Dansons API auth headers.

    Returns ``(headers, tokens)`` so callers can persist a rotated
    ``tokens.refresh_token`` if Auth0 issued a new one.

    :param session: An open aiohttp session to send the request on.
    :param refresh_token: Previously obtained Auth0 refresh token.
    :param domain: Auth0 tenant domain.
    :param client_id: Auth0 native application client ID.
    :raise pytboss.exceptions.Unauthorized: If refreshing or exchanging fails.
    """
    tokens = await async_refresh_auth0_token(
        session, refresh_token, domain=domain, client_id=client_id
    )
    headers = await async_login_auth0(session, tokens.access_token)
    return headers, tokens


async def async_login(
    session: ClientSession, email: str, password: str
) -> dict[str, str]:
    """Logs in to the PitBoss cloud API via Auth0 and returns the auth headers.

    Authenticates with Auth0 Universal Login using PKCE
    (:func:`async_authenticate_auth0`) and exchanges the resulting access token
    at ``/api/v1/login/auth0`` (:func:`async_login_auth0`).

    :param session: An open aiohttp session to send the requests on.
    :param email: The PitBoss account email address.
    :param password: The PitBoss account password.
    :raise pytboss.exceptions.Unauthorized: If the credentials are rejected.
    """
    tokens = await async_authenticate_auth0(session, email, password)
    return await async_login_auth0(session, tokens.access_token)


async def async_login_legacy(
    session: ClientSession, email: str, password: str
) -> dict[str, str]:
    """Logs in using the vendor's legacy ``/login/app`` endpoint.

    :param session: An open aiohttp session to send the request on.
    :param email: The PitBoss account email address.
    :param password: The PitBoss account password.
    :raise pytboss.exceptions.Unauthorized: If the credentials are rejected.
    """
    payload = {"email": email, "password": password}
    async with session.post(f"{API_URL}/login/app", json=payload) as response:
        try:
            response_json = await response.json()
        except ContentTypeError:
            response.raise_for_status()
            raise Unauthorized("Unexpected non-JSON response from login endpoint")
        if response_json.get("status") != "success":
            errors = response_json.get("errors") or {}
            raise Unauthorized(errors.get("message", "Login failed"))
        token = response_json["data"]["token"]
        return _dansons_auth_headers(token)
