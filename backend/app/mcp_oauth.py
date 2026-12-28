"""
OAuth 2.1 Authorization Server Provider for ReplyLink MCP
=======================================================

Enables web & cloud MCP clients (such as claude.ai Custom Connectors) to
authenticate via standard OAuth 2.1 + PKCE, while preserving Bearer-token
compatibility for `MCP_API_TOKEN` and Supabase JWTs.

Endpoints exposed automatically by MCPServer when attached:
- `GET /.well-known/oauth-protected-resource/mcp`
- `GET /.well-known/oauth-authorization-server`
- `POST /register` (Dynamic Client Registration, RFC 7591)
- `GET /authorize` -> redirects to `/mcp/oauth/login`
- `POST /token` (Authorization Code + PKCE & Refresh Token exchange)
- `POST /revoke` (Token revocation, RFC 7009)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import ipaddress
import json
import os
import secrets
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx2
import jwt
from mcp.server.auth.handlers.authorize import construct_redirect_uri
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from app.services.supabase_service import supabase

ACCESS_TOKEN_TTL_SECONDS = 3600  # 1 hour
REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600  # 30 days
AUTH_CODE_TTL_SECONDS = 300  # 5 minutes
PENDING_TX_TTL_SECONDS = 600  # 10 minutes
DEFAULT_SCOPE = "replylink"


@dataclass
class PendingAuthTransaction:
    tx_id: str
    client: OAuthClientInformationFull
    params: AuthorizationParams
    created_at: float
    supa_code_verifier: str | None = None


def _get_signing_secret() -> str:
    explicit = os.getenv("MCP_OAUTH_SECRET") or os.getenv("SECRET_KEY")
    if explicit:
        return explicit
    supa_key = os.getenv("SUPABASE_SERVICE_KEY", "")
    if supa_key:
        return hashlib.sha256(f"replylink-mcp-oauth:{supa_key}".encode()).hexdigest()
    return _EPHEMERAL_FALLBACK_SECRET


_EPHEMERAL_FALLBACK_SECRET = secrets.token_hex(32)


def _client_cache_path() -> Path:
    return Path(tempfile.gettempdir()) / "replylink_mcp_oauth_clients.json"


def _is_safe_cimd_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False
    except ValueError:
        pass
    return True


def _render_login_page(
    *,
    tx_id: str,
    client_name: str,
    scopes: list[str],
    email: str = "",
    error_message: str = "",
) -> str:
    safe_tx = html.escape(tx_id, quote=True)
    safe_client = html.escape(client_name or "MCP Client")
    safe_email = html.escape(email, quote=True)
    safe_scopes = ", ".join(html.escape(s) for s in (scopes or [DEFAULT_SCOPE]))
    error_block = (
        f'<div class="err">{html.escape(error_message)}</div>'
        if error_message
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Authorize {safe_client} | ReplyLink</title>
  <style>
    * {{ box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
    body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center; background: #0f172a; color: #f8fafc; padding: 16px; }}
    .card {{ width: 100%; max-width: 420px; background: #1e293b; border: 1px solid #334155; border-radius: 14px; padding: 28px; box-shadow: 0 20px 50px rgba(0,0,0,0.45); }}
    h1 {{ margin: 0 0 8px; font-size: 20px; font-weight: 700; }}
    p {{ margin: 0 0 18px; color: #94a3b8; font-size: 14px; line-height: 1.5; }}
    .badge {{ display: inline-block; background: #0f172a; border: 1px solid #334155; color: #38bdf8; border-radius: 6px; padding: 4px 10px; font-size: 12px; margin-bottom: 18px; }}
    label {{ display: block; font-size: 13px; color: #cbd5e1; margin-bottom: 6px; }}
    input {{ width: 100%; padding: 10px 12px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #f8fafc; font-size: 14px; margin-bottom: 14px; }}
    input:focus {{ outline: none; border-color: #38bdf8; }}
    button {{ width: 100%; padding: 11px 14px; border: 0; border-radius: 8px; background: #0ea5e9; color: #082f49; font-weight: 700; font-size: 14px; cursor: pointer; }}
    button:hover {{ background: #38bdf8; }}
    .err {{ background: rgba(239,68,68,0.15); border: 1px solid #ef4444; color: #fecaca; padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-bottom: 14px; }}
    .google-btn {{ display: flex; align-items: center; justify-content: center; gap: 10px; width: 100%; padding: 11px 14px; border-radius: 8px; border: 1px solid #334155; background: #ffffff; color: #0f172a; font-weight: 700; font-size: 14px; text-decoration: none; cursor: pointer; }}
    .google-btn:hover {{ background: #f1f5f9; }}
    .divider {{ display: flex; align-items: center; text-align: center; color: #64748b; font-size: 12px; margin: 16px 0; }}
    .divider::before, .divider::after {{ content: ""; flex: 1; border-bottom: 1px solid #334155; }}
    .divider span {{ padding: 0 10px; }}
    .meta {{ margin-top: 14px; font-size: 12px; color: #64748b; text-align: center; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Connect ReplyLink</h1>
    <p><strong>{safe_client}</strong> is requesting access to your ReplyLink Instagram automations, leads, knowledge base, and AI agent settings.</p>
    <div class="badge">Requested scope: {safe_scopes}</div>
    {error_block}
    <a class="google-btn" href="/mcp/oauth/google?tx={safe_tx}">
      <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true">
        <path d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z" fill="#4285F4"/>
        <path d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z" fill="#34A853"/>
        <path d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.07H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.93l2.85-2.22.81-.62z" fill="#FBBC05"/>
        <path d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.07l3.66 2.84c.87-2.6 3.3-4.53 6.16-4.53z" fill="#EA4335"/>
      </svg>
      Continue with Google
    </a>
    <div class="divider"><span>or sign in with email</span></div>
    <form method="POST" action="/mcp/oauth/login">
      <input type="hidden" name="tx" value="{safe_tx}" />
      <label for="email">ReplyLink Email</label>
      <input id="email" name="email" type="email" value="{safe_email}" required autocomplete="email" placeholder="you@example.com" />
      <label for="password">Password</label>
      <input id="password" name="password" type="password" required autocomplete="current-password" placeholder="••••••••" />
      <button type="submit">Sign In &amp; Authorize</button>
    </form>
    <div class="meta">Secured by ReplyLink OAuth 2.1 + PKCE</div>
  </div>
</body>
</html>"""


class ReplyLinkOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """
    OAuth 2.1 Authorization Server Provider backed by Supabase Auth + HS256 JWTs.
    """

    def __init__(self) -> None:
        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._pending_txs: dict[str, PendingAuthTransaction] = {}
        self._auth_codes: dict[str, AuthorizationCode] = {}
        self._revoked_jtis: set[str] = set()
        self._load_cached_clients()

    def _load_cached_clients(self) -> None:
        path = _client_cache_path()
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for cid, payload in raw.items():
                    self._clients[cid] = OAuthClientInformationFull.model_validate(payload)
        except Exception as exc:
            print(f"[MCP OAuth] Could not load cached clients: {exc}")

    def _save_cached_clients(self) -> None:
        try:
            serializable = {
                cid: client.model_dump(mode="json")
                for cid, client in self._clients.items()
            }
            _client_cache_path().write_text(
                json.dumps(serializable), encoding="utf-8"
            )
        except Exception as exc:
            print(f"[MCP OAuth] Could not persist cached clients: {exc}")

    def _cleanup_expired(self) -> None:
        now = time.time()
        expired_txs = [
            tid for tid, tx in self._pending_txs.items()
            if now - tx.created_at > PENDING_TX_TTL_SECONDS
        ]
        for tid in expired_txs:
            self._pending_txs.pop(tid, None)

        expired_codes = [
            code for code, ac in self._auth_codes.items() if ac.expires_at < now
        ]
        for code in expired_codes:
            self._auth_codes.pop(code, None)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if client_id in self._clients:
            return self._clients[client_id]

        # Support Client ID Metadata Documents (CIMD), e.g., Claude's HTTPS client_id URL
        if _is_safe_cimd_url(client_id):
            try:
                async with httpx2.AsyncClient(timeout=5.0) as client:
                    resp = await client.get(client_id)
                if resp.status_code == 200:
                    data = resp.json()
                    if data.get("client_id") == client_id:
                        data.setdefault("token_endpoint_auth_method", "none")
                        if data["token_endpoint_auth_method"] == "none":
                            info = OAuthClientInformationFull.model_validate(data)
                            self._clients[client_id] = info
                            return info
            except Exception as exc:
                print(f"[MCP OAuth] CIMD fetch failed for {client_id}: {exc}")

        return None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self._clients[client_info.client_id] = client_info
        self._save_cached_clients()

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        self._cleanup_expired()
        tx_id = secrets.token_urlsafe(24)
        self._pending_txs[tx_id] = PendingAuthTransaction(
            tx_id=tx_id,
            client=client,
            params=params,
            created_at=time.time(),
        )
        base_url = os.getenv("BACKEND_URL", "").strip().rstrip("/")
        if base_url:
            return f"{base_url}/mcp/oauth/login?tx={tx_id}"
        return f"/mcp/oauth/login?tx={tx_id}"

    def _issue_oauth_token(
        self,
        *,
        client_id: str,
        subject: str,
        scopes: list[str],
        resource: str | None,
    ) -> OAuthToken:
        now = int(time.time())
        access_jti = secrets.token_urlsafe(16)
        refresh_jti = secrets.token_urlsafe(16)
        secret = _get_signing_secret()
        granted_scopes = scopes or [DEFAULT_SCOPE]

        access_payload = {
            "typ": "mcp_access",
            "jti": access_jti,
            "sub": subject,
            "client_id": client_id,
            "scopes": granted_scopes,
            "resource": resource,
            "iat": now,
            "exp": now + ACCESS_TOKEN_TTL_SECONDS,
        }
        refresh_payload = {
            "typ": "mcp_refresh",
            "jti": refresh_jti,
            "sub": subject,
            "client_id": client_id,
            "scopes": granted_scopes,
            "resource": resource,
            "iat": now,
            "exp": now + REFRESH_TOKEN_TTL_SECONDS,
        }

        access_jwt = jwt.encode(access_payload, secret, algorithm="HS256")
        refresh_jwt = jwt.encode(refresh_payload, secret, algorithm="HS256")

        return OAuthToken(
            access_token=access_jwt,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            scope=" ".join(granted_scopes),
            refresh_token=refresh_jwt,
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        self._cleanup_expired()
        record = self._auth_codes.get(authorization_code)
        if not record or record.client_id != client.client_id:
            return None
        if record.expires_at < time.time():
            self._auth_codes.pop(authorization_code, None)
            return None
        return record

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        consumed = self._auth_codes.pop(authorization_code.code, None)
        if not consumed or consumed.client_id != client.client_id:
            raise TokenError(
                error="invalid_grant",
                error_description="Authorization code is invalid or already used.",
            )
        if not consumed.subject:
            raise TokenError(
                error="invalid_grant",
                error_description="Authorization code is missing user subject.",
            )

        return self._issue_oauth_token(
            client_id=client.client_id,
            subject=consumed.subject,
            scopes=consumed.scopes,
            resource=consumed.resource,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        try:
            payload = jwt.decode(
                refresh_token, _get_signing_secret(), algorithms=["HS256"]
            )
        except jwt.PyJWTError:
            return None

        if payload.get("typ") != "mcp_refresh":
            return None
        if payload.get("jti") in self._revoked_jtis:
            return None
        if payload.get("client_id") != client.client_id:
            return None

        return RefreshToken(
            token=refresh_token,
            client_id=str(payload["client_id"]),
            scopes=list(payload.get("scopes") or [DEFAULT_SCOPE]),
            expires_at=payload.get("exp"),
            resource=payload.get("resource"),
            subject=payload.get("sub"),
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        try:
            payload = jwt.decode(
                refresh_token.token, _get_signing_secret(), algorithms=["HS256"]
            )
        except jwt.PyJWTError as exc:
            raise TokenError(
                error="invalid_grant",
                error_description="Refresh token is invalid or expired.",
            ) from exc

        jti = payload.get("jti")
        if jti:
            self._revoked_jtis.add(str(jti))

        if not refresh_token.subject:
            raise TokenError(
                error="invalid_grant",
                error_description="Refresh token is missing user subject.",
            )

        effective_scopes = scopes or refresh_token.scopes
        return self._issue_oauth_token(
            client_id=client.client_id,
            subject=refresh_token.subject,
            scopes=effective_scopes,
            resource=refresh_token.resource,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        if not token:
            return None

        # 1. OAuth-issued HS256 JWT (claude.ai & OAuth clients)
        try:
            payload = jwt.decode(token, _get_signing_secret(), algorithms=["HS256"])
            if payload.get("typ") == "mcp_access":
                jti = payload.get("jti")
                if jti and str(jti) in self._revoked_jtis:
                    return None
                return AccessToken(
                    token=token,
                    client_id=str(payload.get("client_id", "")),
                    scopes=list(payload.get("scopes") or [DEFAULT_SCOPE]),
                    expires_at=payload.get("exp"),
                    resource=payload.get("resource"),
                    subject=str(payload.get("sub", "")),
                )
        except jwt.PyJWTError:
            pass

        # 2. Static dev/API token (MCP_API_TOKEN + REPLYLINK_USER_ID)
        configured_api_token = os.getenv("MCP_API_TOKEN")
        configured_user_id = os.getenv("REPLYLINK_USER_ID")
        if configured_api_token and configured_user_id:
            if hmac.compare_digest(token, configured_api_token):
                return AccessToken(
                    token=token,
                    client_id=configured_user_id,
                    subject=configured_user_id,
                    scopes=[DEFAULT_SCOPE],
                )

        # 3. Direct Supabase Auth JWT
        try:
            user_response = supabase.auth.get_user(token)
            if user_response and user_response.user:
                user_id = str(user_response.user.id)
                return AccessToken(
                    token=token,
                    client_id=user_id,
                    subject=user_id,
                    scopes=[DEFAULT_SCOPE],
                )
        except Exception as exc:
            print(f"[MCP Auth] Supabase token verification failed: {exc}")

        return None

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        raw = token.token
        try:
            payload = jwt.decode(
                raw,
                _get_signing_secret(),
                algorithms=["HS256"],
                options={"verify_exp": False},
            )
            jti = payload.get("jti")
            if jti:
                self._revoked_jtis.add(str(jti))
        except jwt.PyJWTError:
            pass

    async def _authenticate_user(self, email: str, password: str) -> str:
        """
        Verifies ReplyLink email/password against Supabase Auth without mutating
        the global service-role `supabase` singleton's Authorization headers.
        """
        supabase_url = os.getenv("SUPABASE_URL", "").rstrip("/")
        supabase_key = os.getenv("SUPABASE_SERVICE_KEY", "")
        if not supabase_url or not supabase_key:
            raise ValueError("Supabase credentials are not configured.")

        async with httpx2.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{supabase_url}/auth/v1/token?grant_type=password",
                headers={
                    "apikey": supabase_key,
                    "Content-Type": "application/json",
                },
                json={"email": email, "password": password},
            )

        if resp.status_code != 200:
            detail = "Invalid email or password."
            try:
                err_json = resp.json()
                detail = err_json.get("error_description") or err_json.get("msg") or detail
            except Exception:
                pass
            raise ValueError(detail)

        data = resp.json()
        user_id = (data.get("user") or {}).get("id")
        if not user_id:
            raise ValueError("Invalid email or password.")
        return str(user_id)

    def _complete_authorization(
        self, tx: PendingAuthTransaction, user_id: str
    ) -> RedirectResponse:
        self._pending_txs.pop(tx.tx_id, None)
        scopes = tx.params.scopes or [DEFAULT_SCOPE]
        code = secrets.token_urlsafe(32)
        self._auth_codes[code] = AuthorizationCode(
            code=code,
            scopes=scopes,
            expires_at=time.time() + AUTH_CODE_TTL_SECONDS,
            client_id=tx.client.client_id,
            code_challenge=tx.params.code_challenge,
            redirect_uri=tx.params.redirect_uri,
            redirect_uri_provided_explicitly=tx.params.redirect_uri_provided_explicitly,
            resource=tx.params.resource,
            subject=user_id,
        )

        redirect_params: dict[str, str] = {"code": code}
        if tx.params.state is not None:
            redirect_params["state"] = tx.params.state

        redirect_url = construct_redirect_uri(
            str(tx.params.redirect_uri), **redirect_params
        )
        return RedirectResponse(
            url=redirect_url,
            status_code=302,
            headers={"Cache-Control": "no-store"},
        )

    async def _exchange_supabase_pkce_code(
        self, auth_code: str, code_verifier: str
    ) -> str:
        supabase_url = os.getenv("SUPABASE_URL", "").rstrip("/")
        supabase_key = os.getenv("SUPABASE_SERVICE_KEY", "")
        if not supabase_url or not supabase_key:
            raise ValueError("Supabase credentials are not configured.")

        async with httpx2.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{supabase_url}/auth/v1/token?grant_type=pkce",
                headers={
                    "apikey": supabase_key,
                    "Content-Type": "application/json",
                },
                json={"auth_code": auth_code, "code_verifier": code_verifier},
            )

        if resp.status_code != 200:
            detail = "Google sign-in code exchange failed."
            try:
                err_json = resp.json()
                detail = err_json.get("error_description") or err_json.get("msg") or detail
            except Exception:
                pass
            raise ValueError(detail)

        data = resp.json()
        user_id = (data.get("user") or {}).get("id")
        if not user_id:
            raise ValueError("Google sign-in did not return a ReplyLink user.")
        return str(user_id)

    async def handle_google_login(self, request: Request) -> Response:
        self._cleanup_expired()
        tx_id = request.query_params.get("tx", "")
        tx = self._pending_txs.get(tx_id)
        if not tx:
            return HTMLResponse(
                "<h3>Authorization session expired or invalid. Please retry from your MCP client.</h3>",
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )

        supabase_url = os.getenv("SUPABASE_URL", "").rstrip("/")
        if not supabase_url:
            return HTMLResponse(
                "<h3>SUPABASE_URL is not configured on the server.</h3>",
                status_code=500,
                headers={"Cache-Control": "no-store"},
            )

        supa_verifier = secrets.token_urlsafe(48)
        supa_challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(supa_verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        tx.supa_code_verifier = supa_verifier

        backend_url = os.getenv("BACKEND_URL", "").strip().rstrip("/")
        if not backend_url:
            backend_url = str(request.base_url).rstrip("/")
        callback_url = f"{backend_url}/mcp/oauth/google/callback"

        authorize_qs = urlencode(
            {
                "provider": "google",
                "redirect_to": callback_url,
                "code_challenge": supa_challenge,
                "code_challenge_method": "s256",
            }
        )
        response = RedirectResponse(
            url=f"{supabase_url}/auth/v1/authorize?{authorize_qs}",
            status_code=302,
            headers={"Cache-Control": "no-store"},
        )
        response.set_cookie(
            key="rl_mcp_tx",
            value=tx_id,
            max_age=PENDING_TX_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=backend_url.startswith("https://"),
        )
        return response

    async def handle_google_callback(self, request: Request) -> Response:
        self._cleanup_expired()
        tx_id = request.query_params.get("tx") or request.cookies.get("rl_mcp_tx", "")
        tx = self._pending_txs.get(tx_id)
        if not tx:
            return HTMLResponse(
                "<h3>Authorization session expired or invalid. Please retry from your MCP client.</h3>",
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )

        client_name = tx.client.client_name or tx.client.client_id
        scopes = tx.params.scopes or [DEFAULT_SCOPE]

        error = request.query_params.get("error")
        if error:
            desc = request.query_params.get("error_description") or error
            return HTMLResponse(
                _render_login_page(
                    tx_id=tx_id,
                    client_name=client_name,
                    scopes=scopes,
                    error_message=f"Google sign-in cancelled or failed: {desc}",
                ),
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )

        auth_code = request.query_params.get("code", "")
        if not auth_code or not tx.supa_code_verifier:
            return HTMLResponse(
                _render_login_page(
                    tx_id=tx_id,
                    client_name=client_name,
                    scopes=scopes,
                    error_message="Missing Google authorization code from Supabase.",
                ),
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )

        try:
            user_id = await self._exchange_supabase_pkce_code(
                auth_code, tx.supa_code_verifier
            )
        except Exception as exc:
            return HTMLResponse(
                _render_login_page(
                    tx_id=tx_id,
                    client_name=client_name,
                    scopes=scopes,
                    error_message=f"Google sign-in failed: {exc}",
                ),
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )

        redirect_resp = self._complete_authorization(tx, user_id)
        redirect_resp.delete_cookie("rl_mcp_tx")
        return redirect_resp

    async def handle_login_page(self, request: Request) -> Response:
        self._cleanup_expired()

        if request.method == "GET":
            tx_id = request.query_params.get("tx", "")
            tx = self._pending_txs.get(tx_id)
            if not tx:
                return HTMLResponse(
                    "<h3>Authorization session expired or invalid. Please retry from your MCP client.</h3>",
                    status_code=400,
                    headers={"Cache-Control": "no-store"},
                )
            client_name = tx.client.client_name or tx.client.client_id
            return HTMLResponse(
                _render_login_page(
                    tx_id=tx_id,
                    client_name=client_name,
                    scopes=tx.params.scopes or [DEFAULT_SCOPE],
                ),
                headers={"Cache-Control": "no-store"},
            )

        form = await request.form()
        tx_id = str(form.get("tx", ""))
        email = str(form.get("email", "")).strip()
        password = str(form.get("password", ""))

        tx = self._pending_txs.get(tx_id)
        if not tx:
            return HTMLResponse(
                "<h3>Authorization session expired or invalid. Please retry from your MCP client.</h3>",
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )

        client_name = tx.client.client_name or tx.client.client_id
        scopes = tx.params.scopes or [DEFAULT_SCOPE]

        try:
            user_id = await self._authenticate_user(email, password)
        except Exception as exc:
            return HTMLResponse(
                _render_login_page(
                    tx_id=tx_id,
                    client_name=client_name,
                    scopes=scopes,
                    email=email,
                    error_message=f"Sign-in failed: {exc}",
                ),
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )

        return self._complete_authorization(tx, user_id)
