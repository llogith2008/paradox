"""REST routes for owner authentication, TOTP 2FA, and Ed25519 device pairing."""

from __future__ import annotations

import hmac
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from paradox.config import get_api_token
from paradox.server.auth import AuthStore, LoginRateLimiter

ACCESS_COOKIE = "paradox_access"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_loopback_host(host: str | None) -> bool:
    if host in _LOOPBACK_HOSTS:
        return True
    # Only treat Starlette's synthetic TestClient host as loopback during pytest runs.
    return host == "testclient" and bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _is_https_request(request: Request) -> bool:
    if request.url.scheme.lower() == "https":
        return True
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return forwarded_proto == "https"


class BootstrapRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)
    totp_code: str = Field(default="", max_length=16)
    device_label: str = Field(default="", max_length=120)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=1, max_length=512)


class TotpEnableRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=16)


class TotpDisableRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)
    code: str = Field(..., min_length=1, max_length=16)


class PairDeviceRequest(BaseModel):
    device_name: str = Field(..., min_length=1, max_length=120)
    os: str = Field(default="unknown", max_length=64)
    arch: str = Field(default="unknown", max_length=32)
    ed25519_pub_b64: str = Field(..., min_length=1, max_length=256)
    capabilities: list[str] = Field(default_factory=list, max_length=64)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client and request.client.host else "unknown"


def _has_valid_api_token(request: Request) -> bool:
    api_token = get_api_token()
    if not api_token:
        return False
    auth_hdr = str(request.headers.get("authorization") or "")
    if auth_hdr.lower().startswith("bearer "):
        cand = auth_hdr[7:].strip()
        if hmac.compare_digest(cand, api_token):
            return True
    return False


def _extract_access_token(request: Request) -> str:
    auth_hdr = str(request.headers.get("authorization") or "")
    if auth_hdr.lower().startswith("bearer "):
        cand = auth_hdr[7:].strip()
        if cand.startswith("p1."):
            return cand
    c_tok = str(request.cookies.get(ACCESS_COOKIE) or "").strip()
    if c_tok.startswith("p1."):
        return c_tok
    return ""


def _require_owner_auth(request: Request, auth_store: AuthStore) -> tuple[dict[str, Any] | None, str]:
    """Require valid p1.* session token or PARADOX_API_TOKEN; never silent localhost bypass."""
    tok = _extract_access_token(request)
    if tok:
        claims = auth_store.verify_access_token(tok)
        if claims is not None:
            return claims, str(claims["sub"])
    if _has_valid_api_token(request):
        owner = auth_store.get_owner_summary()
        return None, (owner["username"] if owner else "api_token")
    raise HTTPException(status_code=401, detail="Authentication required.")


def build_auth_router(
    auth_store: AuthStore,
    *,
    node_bridge: Any | None = None,
    rate_limiter: LoginRateLimiter | None = None,
) -> APIRouter:
    router = APIRouter(tags=["auth"])
    limiter = rate_limiter if rate_limiter is not None else LoginRateLimiter(max_attempts=5, window_sec=60.0)
    refresh_limiter = LoginRateLimiter(max_attempts=10, window_sec=60.0)
    totp_limiter = LoginRateLimiter(max_attempts=5, window_sec=60.0)

    @router.get("/api/auth/server-key")
    async def server_key() -> dict[str, Any]:
        return auth_store.server_key_info()

    @router.post("/api/auth/bootstrap")
    async def bootstrap(req: BootstrapRequest, request: Request) -> dict[str, Any]:
        ip = _client_ip(request)
        if not _is_loopback_host(ip) and not _has_valid_api_token(request):
            raise HTTPException(
                status_code=403,
                detail="Bootstrap requires loopback access or valid PARADOX_API_TOKEN.",
            )
        if auth_store.is_bootstrapped():
            raise HTTPException(status_code=409, detail="Owner account is already bootstrapped.")
        try:
            return auth_store.bootstrap_owner(req.username, req.password, client_ip=ip)
        except ValueError as exc:
            msg = str(exc)
            if "already bootstrapped" in msg.lower():
                raise HTTPException(status_code=409, detail=msg) from exc
            raise HTTPException(status_code=400, detail=msg) from exc

    @router.post("/api/auth/login")
    async def login(req: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        ip = _client_ip(request)
        allowed, retry_after = limiter.check(ip, "/api/auth/login")
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many login attempts. Please wait before retrying.",
                headers={"Retry-After": str(retry_after)},
            )
        try:
            res = auth_store.login(
                req.username,
                req.password,
                totp_code=req.totp_code,
                device_label=req.device_label,
                client_ip=ip,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        response.set_cookie(
            ACCESS_COOKIE,
            res["access_token"],
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            max_age=res["expires_in"],
        )
        return res

    @router.post("/api/auth/refresh")
    async def refresh(req: RefreshRequest, request: Request, response: Response) -> dict[str, Any]:
        ip = _client_ip(request)
        allowed, retry_after = refresh_limiter.check(ip, "/api/auth/refresh")
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many refresh attempts. Please wait before retrying.",
                headers={"Retry-After": str(retry_after)},
            )
        try:
            res = auth_store.refresh(req.refresh_token, client_ip=ip)
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        response.set_cookie(
            ACCESS_COOKIE,
            res["access_token"],
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            max_age=res["expires_in"],
        )
        return res

    @router.post("/api/auth/logout")
    async def logout(request: Request, response: Response) -> dict[str, Any]:
        claims, _actor = _require_owner_auth(request, auth_store)
        revoked = False
        if claims is not None:
            revoked = auth_store.logout(str(claims["sid"]), client_ip=_client_ip(request))
        response.delete_cookie(
            ACCESS_COOKIE,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
        )
        return {"ok": True, "revoked": revoked}

    @router.post("/api/auth/totp/setup")
    async def totp_setup(request: Request) -> dict[str, Any]:
        _claims, username = _require_owner_auth(request, auth_store)
        try:
            return auth_store.setup_totp(username, client_ip=_client_ip(request))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/api/auth/totp/enable")
    async def totp_enable(req: TotpEnableRequest, request: Request) -> dict[str, Any]:
        _claims, username = _require_owner_auth(request, auth_store)
        ip = _client_ip(request)
        allowed, retry_after = totp_limiter.check(ip, "/api/auth/totp/enable")
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many TOTP verification attempts. Please wait before retrying.",
                headers={"Retry-After": str(retry_after)},
            )
        try:
            return auth_store.enable_totp(username, req.code, client_ip=ip)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @router.post("/api/auth/totp/disable")
    async def totp_disable(req: TotpDisableRequest, request: Request) -> dict[str, Any]:
        _claims, username = _require_owner_auth(request, auth_store)
        ip = _client_ip(request)
        allowed, retry_after = totp_limiter.check(ip, "/api/auth/totp/disable")
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many TOTP disable attempts. Please wait before retrying.",
                headers={"Retry-After": str(retry_after)},
            )
        try:
            return auth_store.disable_totp(username, req.password, req.code, client_ip=ip)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @router.post("/api/devices/pair")
    async def pair_device(req: PairDeviceRequest, request: Request) -> dict[str, Any]:
        _require_owner_auth(request, auth_store)
        try:
            return auth_store.pair_device(
                device_name=req.device_name,
                os_name=req.os,
                arch=req.arch,
                ed25519_pub_b64=req.ed25519_pub_b64,
                capabilities=req.capabilities,
                client_ip=_client_ip(request),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/devices")
    async def list_devices(request: Request) -> dict[str, Any]:
        _require_owner_auth(request, auth_store)
        return {"devices": auth_store.list_devices()}

    @router.post("/api/devices/{device_id}/revoke")
    async def revoke_device(device_id: str, request: Request) -> dict[str, Any]:
        _require_owner_auth(request, auth_store)
        ok = auth_store.revoke_device(device_id, client_ip=_client_ip(request))
        if not ok:
            raise HTTPException(status_code=404, detail="Device not found.")
        disconnected = False
        if node_bridge is not None:
            disconnected = await node_bridge.revoke_disconnect(device_id)
        return {"ok": True, "device_id": device_id, "revoked": True, "disconnected": disconnected}

    @router.get("/api/auth/audit")
    async def audit_log(request: Request, limit: int = 100) -> dict[str, Any]:
        _require_owner_auth(request, auth_store)
        return {"entries": auth_store.list_audit_log(limit=limit)}

    return router
