"""Continue with Google: the link to Google's sign-in, and the person it sends back.

The browser goes to Google with auth_url and comes back to /auth/google/callback with a one-time code; exchange swaps
the code for the person's Google ID, address and name. Standard library only, and no Google script on our pages.
GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET come from the Google Auth Platform client (redirect URI
https://<your-domain>/auth/google/callback).
"""
import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")


class Refused(Exception):
    """Google's answer cannot sign anyone in. `reason` is "failed" or "unverified" (Google has not checked the
    address, so it proves nothing)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _client_id() -> str:
    return os.environ.get("GOOGLE_CLIENT_ID", "").strip()


def configured() -> bool:
    return bool(_client_id() and os.environ.get("GOOGLE_CLIENT_SECRET", "").strip())


def auth_url(state: str, redirect_uri: str) -> str:
    return AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": _client_id(), "redirect_uri": redirect_uri, "response_type": "code",
        "scope": "openid email profile", "state": state, "prompt": "select_account"})


def exchange(code: str, redirect_uri: str) -> dict:
    """The person behind a one-time code: {"sub", "email", "name"}, or Refused."""
    body = urllib.parse.urlencode({
        "code": code, "client_id": _client_id(), "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", "").strip(),
        "redirect_uri": redirect_uri, "grant_type": "authorization_code"}).encode()
    request = urllib.request.Request(TOKEN_URL, data=body, headers={
        "Content-Type": "application/x-www-form-urlencoded", "User-Agent": "papertight"})
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            return claims(json.loads(answer.read()))
    except (urllib.error.URLError, TimeoutError, ValueError) as e:  # HTTPError is a URLError
        raise Refused("failed") from e


def claims(token_response: dict, *, now: float | None = None) -> dict:
    """Reads the ID token in the token endpoint's answer. Its signature is not checked: the token came straight from
    Google's token endpoint over TLS, which OpenID Connect Core 3.1.3.7 accepts in place of the signature. Who it was
    issued by and for, and when it expires, are still checked."""
    try:
        payload = token_response["id_token"].split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (KeyError, IndexError, AttributeError, ValueError) as e:  # binascii.Error and JSON errors are ValueErrors
        raise Refused("failed") from e
    if (not isinstance(data, dict) or data.get("iss") not in ISSUERS or not _client_id()
            or data.get("aud") != _client_id() or not isinstance(data.get("exp"), (int, float))
            or data["exp"] <= (time.time() if now is None else now) or not data.get("sub") or not data.get("email")):
        raise Refused("failed")
    if data.get("email_verified") is not True:
        raise Refused("unverified")
    return {"sub": str(data["sub"]), "email": str(data["email"]).strip().lower(),
            "name": " ".join(str(data.get("name") or "").split()), "hd": str(data.get("hd") or "").strip().lower()}


def owns_address(person: dict) -> bool:
    """Whether Google's word proves the person holds the address today: a Gmail address, or a Google Workspace account
    on its own domain (`hd`). A Google account made on any other address stays "verified" after that mailbox changes
    hands, so it may open a new account but never step into an existing one."""
    email = person["email"]
    hd = person.get("hd")
    return email.endswith(("@gmail.com", "@googlemail.com")) or bool(hd and email.endswith("@" + hd))
