"""Web Push (phone notification tray) helpers."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from django.conf import settings

logger = logging.getLogger(__name__)


def _b64url(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _vapid_signer(private: str):
    """Build a py_vapid.Vapid instance from PEM or base64url DER/raw key material."""
    from py_vapid import Vapid

    key = (private or "").strip()
    if not key:
        raise ValueError("empty VAPID private key")
    if "BEGIN" in key:
        return Vapid.from_pem(key.encode("utf-8"))
    return Vapid.from_string(key)


def _private_key_for_storage(vapid) -> str:
    """Format pywebpush accepts via Vapid.from_string (base64url PKCS#8 DER)."""
    der = vapid.private_key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return _b64url(der)


_vapid_cache: tuple[float | None, str, str] | None = None


def _ensure_vapid_keys() -> tuple[str, str]:
    global _vapid_cache
    public = (getattr(settings, "WEBPUSH_VAPID_PUBLIC_KEY", "") or "").strip()
    private = (getattr(settings, "WEBPUSH_VAPID_PRIVATE_KEY", "") or "").strip()
    if public and private:
        return public, private

    path = Path(settings.BASE_DIR) / ".vapid.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = None
    if _vapid_cache is not None and _vapid_cache[0] == mtime:
        return _vapid_cache[1], _vapid_cache[2]

    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            public = (data.get("public_key") or "").strip()
            private = (data.get("private_key") or "").strip()
            if public and private:
                _vapid_cache = (mtime, public, private)
                return public, private
        except (OSError, json.JSONDecodeError, TypeError):
            logger.exception("Could not read %s", path)

    if not getattr(settings, "DEBUG", False):
        _vapid_cache = (mtime, "", "")
        return "", ""

    from py_vapid import Vapid

    vapid = Vapid()
    vapid.generate_keys()
    public_bytes = vapid.public_key.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    public = _b64url(public_bytes)
    private = _private_key_for_storage(vapid)
    try:
        path.write_text(
            json.dumps({"public_key": public, "private_key": private}, indent=2),
            encoding="utf-8",
        )
        mtime = path.stat().st_mtime
    except OSError:
        logger.exception("Could not write %s", path)
        mtime = None
    _vapid_cache = (mtime, public, private)
    return public, private


def webpush_enabled() -> bool:
    public, private = _ensure_vapid_keys()
    return bool(public and private)


def vapid_public_key() -> str:
    public, _private = _ensure_vapid_keys()
    return public


def vapid_private_key() -> str:
    _public, private = _ensure_vapid_keys()
    return private


def vapid_claims() -> dict:
    contact = (getattr(settings, "WEBPUSH_VAPID_CONTACT", "") or "mailto:admin@localhost").strip()
    if not contact.startswith("mailto:"):
        contact = f"mailto:{contact}"
    return {"sub": contact}


def send_web_push_to_user(user, *, title: str, body: str = "", url: str = "/") -> int:
    """Send a tray notification to every saved browser subscription for this user."""
    if not user or not getattr(user, "pk", None) or not webpush_enabled():
        return 0

    from pywebpush import WebPushException, webpush

    from core.models import PushSubscription

    payload = json.dumps(
        {
            "title": title[:120],
            "body": (body or "")[:180],
            "url": url or "/",
        }
    )
    private = vapid_private_key()
    try:
        signer = _vapid_signer(private)
    except Exception:
        logger.exception("Invalid WEBPUSH VAPID private key")
        return 0
    claims = vapid_claims()
    sent = 0
    stale_ids: list[int] = []
    for row in PushSubscription.objects.filter(user=user):
        try:
            webpush(
                subscription_info=row.as_subscription_info(),
                data=payload,
                vapid_private_key=signer,
                vapid_claims=claims,
            )
            sent += 1
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in {404, 410}:
                stale_ids.append(row.pk)
            else:
                logger.warning("Web push failed for user %s: %s", user.pk, exc)
        except Exception:
            logger.exception("Web push error for user %s", user.pk)
    if stale_ids:
        PushSubscription.objects.filter(pk__in=stale_ids).delete()
    return sent
