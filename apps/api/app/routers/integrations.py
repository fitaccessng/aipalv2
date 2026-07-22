"""Third-party integrations."""

import base64
import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..config import get_settings
from ..db import get_db
from ..models import ConnectedAccount, IntegrationToken, User
from ..services.audit_service import record_audit
from ..services.connectors_service import create_connected_account, delete_connected_account, update_connected_account
from ..services.privacy_crypto import decrypt_value

router = APIRouter(prefix="/integrations", tags=["integrations"])
settings = get_settings()

_oauth_states: dict[str, str] = {}
_google_oauth_states: dict[str, dict[str, str]] = {}


class SpotifyAuthResponse(BaseModel):
    authorization_url: str
    state: str


class SpotifyCallbackRequest(BaseModel):
    code: str
    state: str


class PlayMusicRequest(BaseModel):
    provider: str = "spotify"
    query: str | None = None
    playlist_id: str | None = None


class GoogleConnectResponse(BaseModel):
    authorization_url: str
    state: str
    pkce: bool
    offline_access: bool
    scopes: list[str]


def _google_scopes() -> list[str]:
    return [scope for scope in settings.google_calendar_scopes.split() if scope]


def _google_configured() -> bool:
    return bool(
        settings.google_oauth_client_id
        and settings.google_oauth_client_secret
        and settings.google_oauth_redirect_uri
    )


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


async def _google_account(db: AsyncSession, user_id) -> ConnectedAccount | None:
    result = await db.execute(
        select(ConnectedAccount)
        .where(ConnectedAccount.user_id == user_id, ConnectedAccount.provider == "google_calendar")
        .order_by(ConnectedAccount.created_at.desc())
    )
    return result.scalars().first()


async def _refresh_google_access_token(db: AsyncSession, user_id, account: ConnectedAccount) -> tuple[bool, str | None]:
    refresh_token = decrypt_value(account.refresh_token_encrypted)
    if not refresh_token:
        return False, "missing_refresh_token"
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": settings.google_oauth_client_id,
                "client_secret": settings.google_oauth_client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
    if response.status_code == 401:
        await update_connected_account(db, user_id, account.id, {"status": "expired"})
        return False, "refresh_rejected"
    if response.status_code >= 400:
        return False, "refresh_failed"
    payload = response.json()
    await update_connected_account(
        db,
        user_id,
        account.id,
        {
            "access_token": payload.get("access_token"),
            "status": "active",
            "scopes": {
                "granted": str(payload.get("scope") or "").split(),
                "expires_at": (
                    datetime.now(UTC)
                    + timedelta(seconds=int(payload.get("expires_in") or 3600))
                ).isoformat(),
            },
        },
    )
    return True, None


@router.get("/google/status")
async def google_status(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    account = await _google_account(db, user.id)
    configured_scopes = _google_scopes()
    granted = []
    if account and isinstance(account.scopes, dict):
        granted = list(account.scopes.get("granted") or account.scopes.get("requested") or [])
    missing = [scope for scope in configured_scopes if scope not in granted]
    refresh_ready = bool(account and account.refresh_token_encrypted)
    connected = bool(account and account.status == "active")
    reconnect_required = bool(
        settings.google_calendar_enabled
        and (not account or account.status in {"expired", "error", "revoked"})
    )
    return {
        "enabled": settings.google_calendar_enabled,
        "configured": _google_configured(),
        "connected": connected,
        "reconnect_required": reconnect_required,
        "status": account.status if account else "not_connected",
        "account_id": str(account.id) if account else None,
        "scopes_configured": configured_scopes,
        "scopes_granted": granted,
        "granted_scopes": granted,
        "scopes_missing": missing,
        "offline_access": refresh_ready,
        "token_encrypted": bool(account and account.access_token_encrypted),
        "refresh_token_encrypted": refresh_ready,
        "access_token_refresh_supported": refresh_ready,
        "last_success_at": (
            account.last_sync_at.isoformat()
            if account and account.last_sync_at
            else None
        ),
        "last_error_code": None if connected else (
            "google_oauth_not_configured"
            if not _google_configured()
            else "google_calendar_not_connected"
        ),
    }


@router.post("/google/connect", response_model=GoogleConnectResponse)
async def google_connect(user: User = Depends(get_current_user)):
    if not _google_configured():
        raise HTTPException(status_code=501, detail="Google Calendar OAuth is not configured")
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    scopes = _google_scopes()
    _google_oauth_states[state] = {
        "user_id": str(user.id),
        "code_verifier": verifier,
        "created_at": datetime.now(UTC).isoformat(),
    }
    params = urlencode(
        {
            "client_id": settings.google_oauth_client_id,
            "response_type": "code",
            "redirect_uri": settings.google_oauth_redirect_uri,
            "scope": " ".join(scopes),
            "state": state,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
        }
    )
    return GoogleConnectResponse(
        authorization_url=f"https://accounts.google.com/o/oauth2/v2/auth?{params}",
        state=state,
        pkce=True,
        offline_access=True,
        scopes=scopes,
    )


@router.get("/google/callback")
async def google_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    if error:
        raise HTTPException(status_code=400, detail=f"Google authorization failed: {error}")
    if not code or not state:
        raise HTTPException(status_code=400, detail="Missing OAuth code or state")
    oauth_state = _google_oauth_states.pop(state, None)
    if oauth_state is None:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")
    user_id = UUID(oauth_state["user_id"])
    async with httpx.AsyncClient(timeout=20) as client:
        token_response = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": settings.google_oauth_client_id,
                "client_secret": settings.google_oauth_client_secret,
                "code": code,
                "code_verifier": oauth_state["code_verifier"],
                "grant_type": "authorization_code",
                "redirect_uri": settings.google_oauth_redirect_uri,
            },
        )
    if token_response.status_code >= 400:
        raise HTTPException(status_code=400, detail="Google token exchange failed")
    payload = token_response.json()
    granted_scopes = str(payload.get("scope") or "").split()
    required_scopes = _google_scopes()
    missing = [scope for scope in required_scopes if scope not in granted_scopes]
    if missing:
        raise HTTPException(status_code=400, detail="Required Google Calendar scopes were not granted")
    existing = await _google_account(db, user_id)
    data = {
        "provider": "google_calendar",
        "account_label": "Google Calendar",
        "status": "active",
        "access_token": payload.get("access_token"),
        "refresh_token": payload.get("refresh_token"),
        "scopes": {
            "requested": required_scopes,
            "granted": granted_scopes,
            "expires_at": (
                datetime.now(UTC) + timedelta(seconds=int(payload.get("expires_in") or 3600))
            ).isoformat(),
        },
    }
    if existing is None:
        account = await create_connected_account(db, user_id, data)
    else:
        if not data["refresh_token"]:
            data.pop("refresh_token")
        account = await update_connected_account(db, user_id, existing.id, data)
    await record_audit(db, user_id, "google.oauth.callback", "google_calendar", str(account.id))
    return {
        "ok": True,
        "provider": "google_calendar",
        "connected": True,
        "account_id": str(account.id),
        "scopes_granted": granted_scopes,
    }


@router.post("/google/disconnect")
async def google_disconnect(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    account = await _google_account(db, user.id)
    if account is None:
        return {"ok": True, "provider": "google_calendar", "connected": False, "revoked": False}
    token = decrypt_value(account.refresh_token_encrypted) or decrypt_value(account.access_token_encrypted)
    revoked = False
    if token:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                "https://oauth2.googleapis.com/revoke",
                params={"token": token},
            )
        revoked = response.status_code in {200, 400}
    await delete_connected_account(db, user.id, account.id)
    return {"ok": True, "provider": "google_calendar", "connected": False, "revoked": revoked}


@router.get("/spotify/authorize", response_model=SpotifyAuthResponse)
async def spotify_authorize(user: User = Depends(get_current_user)):
    if not settings.spotify_client_id:
        raise HTTPException(status_code=501, detail="Spotify not configured on server")
    state = secrets.token_urlsafe(16)
    _oauth_states[state] = str(user.id)
    params = urlencode(
        {
            "client_id": settings.spotify_client_id,
            "response_type": "code",
            "redirect_uri": settings.spotify_redirect_uri,
            "scope": "user-read-playback-state streaming",
            "state": state,
        }
    )
    return SpotifyAuthResponse(
        authorization_url=f"https://accounts.spotify.com/authorize?{params}",
        state=state,
    )


@router.post("/spotify/callback")
async def spotify_callback(
    body: SpotifyCallbackRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    expected_user = _oauth_states.pop(body.state, None)
    if expected_user != str(user.id):
        raise HTTPException(status_code=400, detail="Invalid OAuth state")
    db.add(
        IntegrationToken(
            user_id=user.id,
            provider="spotify",
            access_token=body.code,
            refresh_token=None,
        )
    )
    await db.commit()
    return {"ok": True, "provider": "spotify"}


@router.post("/play-music")
async def play_music(
    body: PlayMusicRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(IntegrationToken).where(
            IntegrationToken.user_id == user.id,
            IntegrationToken.provider == body.provider,
        )
    )
    token = result.scalar_one_or_none()
    if not token:
        raise HTTPException(status_code=400, detail=f"{body.provider} not connected")
    target = body.playlist_id or body.query or "focus"
    return {
        "ok": True,
        "message": f"Would play {target} on {body.provider}",
        "deep_link": f"spotify:search:{target}",
    }
