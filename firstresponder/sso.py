"""Single sign-on with OpenID Connect: Sign in with Slack, Okta, Microsoft
Entra ID, Google Workspace, or any other OIDC provider.

Authorization code flow with PKCE, a random state bound to the browser by
a cookie, and a nonce. The ID token's signature is verified with the keys the
provider publishes (jwks_uri, cached, refetched when a new key ID appears),
using an asymmetric algorithm the provider advertises; unsigned and HMAC
tokens are refused. Its issuer, audience (and azp), expiry, not-before, issue
time and nonce are checked too. Only verified email addresses are accepted."""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlencode

SLACK_USER_CLAIM = "https://slack.com/user_id"
STATE_TTL = 600  # seconds to finish signing in
CLOCK_SKEW = 120
KEYS_TTL = 3600          # cache the provider's signing keys this long
KEYS_REFRESH_GAP = 60    # an unknown key ID triggers a refetch at most this often (key rotation)
# Asymmetric algorithms only: "none" and HMAC (which would use the client secret as the key) are refused.
SIGNING_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA")


class SsoError(Exception):
    """Sign-in failed; the message is safe to show."""


@dataclass(frozen=True)
class Identity:
    subject: str          # "<issuer>|<sub>": unique and stable
    email: str
    name: str
    slack_user_id: str | None


@dataclass(frozen=True)
class Pending:
    state: str
    nonce: str
    verifier: str
    next: str
    expires: float


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()




class OidcClient:
    def __init__(self, settings, *, client_secret: str, redirect_uri: str, session=None, clock=time.time):
        if session is None:
            import requests

            session = requests.Session()
        self.settings = settings
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.session = session
        self.clock = clock
        self._metadata: tuple[float, dict] | None = None
        self._keys: tuple[float, dict] | None = None     # (fetched at, kid -> PyJWK)
        self._last_forced_refresh = float("-inf")
        self._pending: dict[str, Pending] = {}
        self._lock = threading.Lock()

    def metadata(self) -> dict:
        if self._metadata and self._metadata[0] > self.clock():
            return self._metadata[1]
        url = f"{self.settings.issuer}/.well-known/openid-configuration"
        try:
            resp = self.session.get(url, timeout=10)
            data = resp.json() if resp.status_code == 200 else None
        except Exception:
            data = None
        if not isinstance(data, dict) or not data.get("authorization_endpoint") or not data.get("token_endpoint"):
            raise SsoError("Could not reach the identity provider. Try again in a minute.")
        if data.get("issuer", "").rstrip("/") != self.settings.issuer:
            raise SsoError("The identity provider's issuer does not match web.sso.issuer.")
        if not data.get("jwks_uri"):
            raise SsoError("The identity provider publishes no signing keys (jwks_uri).")
        for key in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint", "jwks_uri"):
            if data.get(key) and not str(data[key]).startswith("https://"):
                raise SsoError("The identity provider must use https.")
        self._metadata = (self.clock() + 3600, data)
        return data

    # ---- step 1: send the browser to the provider ------------------------------------

    def start(self, next_url: str = "/") -> tuple[str, str]:
        """(authorization URL, state). Put the state in a short-lived cookie."""
        meta = self.metadata()
        pending = Pending(state=secrets.token_urlsafe(24), nonce=secrets.token_urlsafe(24),
                          verifier=secrets.token_urlsafe(48), next=next_url, expires=self.clock() + STATE_TTL)
        with self._lock:
            now = self.clock()
            self._pending = {k: v for k, v in self._pending.items() if v.expires > now}
            if len(self._pending) > 10000:
                raise SsoError("Too many sign-ins in progress. Try again shortly.")
            self._pending[pending.state] = pending
        query = {
            "response_type": "code", "client_id": self.settings.client_id, "redirect_uri": self.redirect_uri,
            "scope": " ".join(self.settings.scopes), "state": pending.state, "nonce": pending.nonce,
            "code_challenge": _b64url(hashlib.sha256(pending.verifier.encode()).digest()),
            "code_challenge_method": "S256",
        }
        return f"{meta['authorization_endpoint']}?{urlencode(query)}", pending.state

    # ---- step 2: the provider sends the browser back ---------------------------------------

    def finish(self, *, code: str | None, state: str | None, cookie_state: str | None,
               error: str | None = None) -> tuple[Identity, str]:
        """(identity, where to go next)."""
        if error:
            raise SsoError(f"The identity provider refused the sign-in ({error[:60]}).")
        if not state or not cookie_state or not secrets.compare_digest(state, cookie_state):
            raise SsoError("This sign-in link does not belong to this browser. Start again.")
        with self._lock:
            pending = self._pending.pop(state, None)
        if pending is None or pending.expires < self.clock():
            raise SsoError("The sign-in took too long or was already used. Start again.")
        if not code:
            raise SsoError("The identity provider sent no code.")
        meta = self.metadata()
        try:
            resp = self.session.post(meta["token_endpoint"], data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
                "client_id": self.settings.client_id, "client_secret": self.client_secret,
                "code_verifier": pending.verifier,
            }, headers={"Accept": "application/json"}, timeout=10, allow_redirects=False)
            tokens = resp.json()
        except Exception:
            raise SsoError("Could not finish signing in with the identity provider.") from None
        if resp.status_code != 200 or not isinstance(tokens, dict) or not tokens.get("id_token") \
                or tokens.get("ok") is False:
            raise SsoError("The identity provider did not accept the sign-in.")
        claims = self._check(self._verify(str(tokens["id_token"]), meta), pending.nonce)
        if not claims.get("email") and tokens.get("access_token") and meta.get("userinfo_endpoint"):
            claims.update(self._userinfo(meta["userinfo_endpoint"], tokens["access_token"], claims["sub"]))
        return self._identity(claims), pending.next

    # ---- signature ----------------------------------------------------------------------

    def _signing_keys(self, meta: dict, *, refresh: bool = False) -> dict:
        """kid -> key, from the provider's JWKS (cached; refetched on rotation)."""
        import jwt

        now = self.clock()
        if self._keys and not refresh and self._keys[0] + KEYS_TTL > now:
            return self._keys[1]
        if refresh:
            # An unknown key ID: the provider may have rotated its keys. Refetch, but not
            # more than once a minute, so forged tokens cannot make us hammer the provider.
            if self._keys and now - self._last_forced_refresh < KEYS_REFRESH_GAP:
                return self._keys[1]
            self._last_forced_refresh = now
        try:
            resp = self.session.get(meta["jwks_uri"], timeout=10)
            data = resp.json() if resp.status_code == 200 else None
            keyset = jwt.PyJWKSet.from_dict(data)
        except Exception:
            raise SsoError("Could not get the identity provider's signing keys. Try again in a minute.") from None
        keys = {}
        for key in keyset.keys:
            if (key.public_key_use or "sig") != "sig":
                continue
            keys[key.key_id or ""] = key
        self._keys = (now, keys)
        return keys

    def _verify(self, id_token: str, meta: dict) -> dict:
        """The ID token's claims, after checking its signature with the provider's published keys."""
        import jwt

        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError:
            raise SsoError("The identity provider sent an unreadable ID token.") from None
        alg = header.get("alg")
        advertised = meta.get("id_token_signing_alg_values_supported") or ["RS256"]
        if alg not in SIGNING_ALGORITHMS or alg not in advertised:
            raise SsoError("The ID token is not signed with an algorithm FirstResponder accepts.")
        kid = header.get("kid") or ""
        keys = self._signing_keys(meta)
        if kid not in keys:
            keys = self._signing_keys(meta, refresh=True)
        key = keys.get(kid) if kid else (next(iter(keys.values())) if len(keys) == 1 else None)
        if key is None:
            raise SsoError("The ID token was signed with a key the identity provider does not publish.")
        try:
            # The signature only: issuer, audience, expiry and nonce are checked in _check.
            return jwt.decode(id_token, key=key.key, algorithms=[alg],
                              options={"verify_signature": True, "verify_aud": False, "verify_iss": False,
                                       "verify_exp": False, "verify_iat": False, "verify_nbf": False})
        except jwt.PyJWTError:
            raise SsoError("The ID token's signature is not valid.") from None

    def _check(self, claims: dict, nonce: str) -> dict:
        now = self.clock()
        if str(claims.get("iss", "")).rstrip("/") != self.settings.issuer:
            raise SsoError("The ID token was issued by someone else.")
        aud = claims.get("aud")
        audiences = aud if isinstance(aud, list) else [aud]
        if self.settings.client_id not in audiences:
            raise SsoError("The ID token is not meant for FirstResponder.")
        if len(audiences) > 1 and claims.get("azp") != self.settings.client_id:
            raise SsoError("The ID token is not meant for FirstResponder.")
        try:
            exp, iat = float(claims["exp"]), float(claims.get("iat", now))
        except (KeyError, TypeError, ValueError):
            raise SsoError("The ID token has no valid expiry.") from None
        if exp < now - CLOCK_SKEW or iat > now + CLOCK_SKEW:
            raise SsoError("The ID token has expired. Start again.")
        try:
            nbf = float(claims.get("nbf", now))
        except (TypeError, ValueError):
            raise SsoError("The ID token has an invalid start time.") from None
        if nbf > now + CLOCK_SKEW:
            raise SsoError("The ID token is not valid yet.")
        if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
            raise SsoError("The ID token does not match this sign-in.")
        if not claims.get("sub"):
            raise SsoError("The ID token has no subject.")
        return dict(claims)

    def _userinfo(self, url: str, access_token: str, sub: str) -> dict:
        try:
            data = self.session.get(url, headers={"Authorization": f"Bearer {access_token}"}, timeout=10).json()
        except Exception:
            return {}
        if not isinstance(data, dict) or data.get("sub") != sub:
            return {}  # must describe the same person
        return {k: data[k] for k in ("email", "email_verified", "name", SLACK_USER_CLAIM) if k in data}

    def _identity(self, claims: dict) -> Identity:
        email = str(claims.get("email") or "").strip().lower()
        verified = claims.get("email_verified")
        if not email or "@" not in email:
            raise SsoError("The identity provider did not share an email address. Add the email scope.")
        if verified is not True and str(verified).lower() != "true":
            raise SsoError("Your email address is not verified with the identity provider.")
        domains = self.settings.allowed_domains
        if domains and email.rsplit("@", 1)[1] not in domains:
            raise SsoError("Your account's email domain is not allowed to sign in here.")
        slack_id = claims.get(SLACK_USER_CLAIM)
        return Identity(subject=f"{self.settings.issuer}|{claims['sub']}", email=email,
                        name=str(claims.get("name") or email), slack_user_id=str(slack_id) if slack_id else None)
