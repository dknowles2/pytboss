#!/usr/bin/env python3
"""Interactive helper to obtain an Auth0 refresh token for the PitBoss API.

Run with:
    uv run python -m scripts.auth0_login

Open the printed URL in a browser and sign in. After signing in, the browser
will attempt to redirect to ``com.pitbossgrills.app.auth0://...``; copy that
full callback URL from the browser address bar or DevTools network tab and
paste it when prompted.
"""

import asyncio
import sys

from aiohttp import ClientSession

from pytboss.auth import (
    async_exchange_auth0_code,
    async_login_auth0,
    create_auth0_authorization_url,
    parse_auth0_callback,
)


async def main() -> None:
    auth = create_auth0_authorization_url()
    print("Open this URL in your browser and sign in:\n")
    print(auth.url)
    print(
        "\nAfter signing in, copy the full callback URL "
        f"({auth.redirect_uri}?code=...&state=...) from your browser and paste it here:"
    )
    raw = input("Callback URL: ").strip()
    if not raw:
        print("No callback URL provided.", file=sys.stderr)
        sys.exit(1)

    code = parse_auth0_callback(raw, expected_state=auth.state)
    async with ClientSession(headers={"x-country": "US"}) as session:
        tokens = await async_exchange_auth0_code(
            session, code, auth.code_verifier, redirect_uri=auth.redirect_uri
        )
        # Verify the Auth0 access token is accepted by Dansons /login/auth0.
        await async_login_auth0(session, tokens.access_token)

    print("\nAuth0 login verified with Dansons API.")
    if tokens.refresh_token:
        print("\nAdd this to ~/.pitboss under [pitboss]:")
        print(f"refresh_token = {tokens.refresh_token}")
    else:
        print(
            "\nWarning: Auth0 did not return a refresh_token.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    asyncio.run(main())
