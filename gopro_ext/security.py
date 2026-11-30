# -*- coding: utf-8 -*-
"""Security utilities for GoPro Store Bot extensions.

Provides:
- Cryptographically secure API key generation and SHA-256 verification
- Authenticated encryption/decryption for external supplier credentials
- Secret masking and log redaction
- SSRF validation for external supplier & webhook URLs
- HMAC-SHA256 webhook signing and replay-protected verification
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import socket
import time
from typing import Iterable, Optional, Tuple
from urllib.parse import urlparse

try:
    from cryptography.fernet import Fernet, InvalidToken
    _HAS_CRYPTOGRAPHY = True
except ImportError:
    Fernet = None  # type: ignore
    InvalidToken = Exception  # type: ignore
    _HAS_CRYPTOGRAPHY = False

_WARNED_MISSING_KEY = False
_WEAK_KEY_PLACEHOLDERS = {
    "changeme",
    "default",
    "secret",
    "password",
    "gopro_encryption_key",
    "your_encryption_key_here",
}


class EncryptionNotConfiguredError(RuntimeError):
    """Raised when GOPRO_ENCRYPTION_KEY is missing or invalid."""


_SECRET_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
    re.compile(r"(Basic\s+)[A-Za-z0-9+/=]+", re.IGNORECASE),
    re.compile(r"\bgp_live_[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bwhsec_[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"([?&](?:api_key|apikey|token|access_token|secret|key|password)=)[^&\s]+", re.IGNORECASE),
    re.compile(r'("(?:api_key|apikey|token|access_token|secret|password|authorization)"\s*:\s*")[^"]+(")', re.IGNORECASE),
]


def utc_timestamp() -> int:
    """Return current Unix timestamp as integer seconds."""
    return int(time.time())


def is_encryption_key_configured() -> bool:
    """Return True when GOPRO_ENCRYPTION_KEY is securely configured in environment."""
    env_key = os.getenv("GOPRO_ENCRYPTION_KEY", "").strip()
    if len(env_key) < 16:
        return False
    if env_key.lower() in _WEAK_KEY_PLACEHOLDERS:
        return False
    return True


def _get_master_secret_bytes() -> bytes:
    """Return master encryption secret bytes from environment; never uses a default key."""
    global _WARNED_MISSING_KEY
    env_key = os.getenv("GOPRO_ENCRYPTION_KEY", "").strip()
    if not is_encryption_key_configured():
        if not _WARNED_MISSING_KEY:
            _WARNED_MISSING_KEY = True
            print(
                "[SECURITY WARNING] GOPRO_ENCRYPTION_KEY is missing or weak (<16 chars). "
                "Encrypted supplier credentials and signed webhooks are safely disabled "
                "until GOPRO_ENCRYPTION_KEY is configured."
            )
        raise EncryptionNotConfiguredError(
            "مفتاح التشفير GOPRO_ENCRYPTION_KEY غير مضبوط في متغيرات البيئة (16 حرفاً على الأقل)؛ "
            "تم تعطيل الميزات المعتمدة على الأسرار المشفرة بأمان."
        )
    return env_key.encode("utf-8")


def _derive_fernet_key(master: bytes) -> bytes:
    """Derive a valid 32-byte urlsafe base64 Fernet key."""
    if len(master) == 44:
        try:
            decoded = base64.urlsafe_b64decode(master)
            if len(decoded) == 32:
                return master
        except Exception:
            pass
    digest = hashlib.sha256(master).digest()
    return base64.urlsafe_b64encode(digest)


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    """Generate a deterministic SHA-256 counter-mode keystream."""
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_secret(plaintext: Optional[str]) -> str:
    """Encrypt a confidential credential using environment-managed key."""
    if plaintext is None or plaintext == "":
        return ""
    master = _get_master_secret_bytes()
    data = plaintext.encode("utf-8")
    if _HAS_CRYPTOGRAPHY and Fernet is not None:
        token = Fernet(_derive_fernet_key(master)).encrypt(data).decode("ascii")
        return f"v1_fernet:{token}"

    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", master, salt, 100_000, dklen=64)
    enc_key, mac_key = derived[:32], derived[32:]
    stream = _keystream(enc_key, nonce, len(data))
    cipher = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(mac_key, b"v1_hmac" + salt + nonce + cipher, hashlib.sha256).digest()
    payload = base64.urlsafe_b64encode(salt + nonce + tag + cipher).decode("ascii")
    return f"v1_hmac:{payload}"


def decrypt_secret(ciphertext: Optional[str]) -> str:
    """Decrypt a credential encrypted by encrypt_secret."""
    if not ciphertext:
        return ""
    master = _get_master_secret_bytes()
    if ciphertext.startswith("v1_fernet:"):
        if not (_HAS_CRYPTOGRAPHY and Fernet is not None):
            raise RuntimeError("cryptography package is required to decrypt v1_fernet secrets.")
        token = ciphertext[len("v1_fernet:"):].encode("ascii")
        try:
            return Fernet(_derive_fernet_key(master)).decrypt(token).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Unable to decrypt secret with current GOPRO_ENCRYPTION_KEY.") from exc

    if ciphertext.startswith("v1_hmac:"):
        raw = base64.urlsafe_b64decode(ciphertext[len("v1_hmac:"):].encode("ascii"))
        if len(raw) < 64:
            raise ValueError("Corrupted encrypted payload.")
        salt, nonce, tag, cipher = raw[:16], raw[16:32], raw[32:64], raw[64:]
        derived = hashlib.pbkdf2_hmac("sha256", master, salt, 100_000, dklen=64)
        enc_key, mac_key = derived[:32], derived[32:]
        expected = hmac.new(mac_key, b"v1_hmac" + salt + nonce + cipher, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise ValueError("Secret integrity verification failed.")
        stream = _keystream(enc_key, nonce, len(cipher))
        plain = bytes(a ^ b for a, b in zip(cipher, stream))
        return plain.decode("utf-8")

    raise ValueError("Unsupported encrypted secret format.")


def generate_api_key(prefix: str = "gp_live_") -> Tuple[str, str, str]:
    """Generate a new API key returning (raw_key, key_prefix, key_hash)."""
    raw_secret = secrets.token_urlsafe(32)
    raw_key = f"{prefix}{raw_secret}"
    key_prefix = raw_key[:14]
    key_hash = hash_api_key(raw_key)
    return raw_key, key_prefix, key_hash


def generate_webhook_secret() -> str:
    """Generate a cryptographically random webhook signing secret."""
    return f"whsec_{secrets.token_urlsafe(32)}"


def hash_api_key(raw_key: str) -> str:
    """Compute deterministic SHA-256 hash of an API key (with optional pepper)."""
    pepper = os.getenv("GOPRO_API_KEY_PEPPER", "").encode("utf-8")
    return hashlib.sha256(pepper + raw_key.encode("utf-8")).hexdigest()


def verify_api_key(raw_key: str, expected_hash: str) -> bool:
    """Constant-time verification of an incoming API key against stored hash."""
    if not raw_key or not expected_hash:
        return False
    actual_hash = hash_api_key(raw_key)
    return hmac.compare_digest(actual_hash, expected_hash)


def mask_secret(value: Optional[str], visible_prefix: int = 4, visible_suffix: int = 4) -> str:
    """Mask a secret for safe display in admin interfaces."""
    if not value:
        return "غير مضبوط"
    if len(value) <= visible_prefix + visible_suffix + 2:
        return "*" * len(value)
    return f"{value[:visible_prefix]}...{value[-visible_suffix:]}"


def redact_secrets(text: Optional[str], extra_secrets: Optional[Iterable[str]] = None) -> str:
    """Redact credentials, tokens, and explicit secret values from text/logs."""
    if not text:
        return ""
    sanitized = str(text)
    if extra_secrets:
        for secret in extra_secrets:
            if secret and len(str(secret)) >= 4:
                sanitized = sanitized.replace(str(secret), "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            sanitized = pattern.sub(r"\1[REDACTED]\2", sanitized)
        elif pattern.groups == 1:
            sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
        else:
            sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized


def _is_forbidden_ip(ip_obj: ipaddress._BaseAddress, allow_loopback: bool = False) -> bool:
    """Check whether a resolved IP address is unsafe for outbound SSRF."""
    if ip_obj.is_loopback:
        return not allow_loopback
    return (
        ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_external_url(url: str, allow_local_http: Optional[bool] = None) -> str:
    """Validate an external supplier or webhook URL against SSRF and insecure schemes.

    Requires HTTPS by default and rejects private/link-local/metadata/loopback targets.
    When ``allow_local_http`` is True (or ``GOPRO_ALLOW_LOCAL_HTTP=1`` for isolated
    local mock testing), ``http://localhost`` or ``http://127.0.0.1`` is permitted,
    while private RFC1918 and cloud metadata IPs remain blocked.
    """
    if not url or not isinstance(url, str):
        raise ValueError("URL must be a non-empty string.")
    cleaned = url.strip()
    parsed = urlparse(cleaned)

    if allow_local_http is None:
        allow_local_http = os.getenv("GOPRO_ALLOW_LOCAL_HTTP", "0") == "1"

    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        if not (allow_local_http and scheme == "http"):
            raise ValueError("Only HTTPS URLs are permitted for production external connections.")

    if parsed.username or parsed.password:
        raise ValueError("Embedded credentials in URL are not allowed.")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError("URL must include a valid hostname.")

    if hostname in {"metadata.google.internal", "169.254.169.254"}:
        raise ValueError("Access to cloud metadata endpoints is forbidden.")

    # Direct IP literal check
    try:
        ip_literal = ipaddress.ip_address(hostname)
        if _is_forbidden_ip(ip_literal, allow_loopback=allow_local_http):
            raise ValueError(f"Target IP {hostname} is forbidden by SSRF policy.")
        return cleaned
    except ValueError as ip_err:
        if "forbidden" in str(ip_err):
            raise

    # Resolve hostname and verify all returned addresses
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_info = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Unable to resolve hostname '{hostname}': {exc}") from exc

    if not addr_info:
        raise ValueError(f"No DNS records returned for '{hostname}'.")

    for entry in addr_info:
        ip_str = entry[4][0].split("%")[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if _is_forbidden_ip(ip_obj, allow_loopback=allow_local_http):
            raise ValueError(f"Resolved IP {ip_str} for '{hostname}' is forbidden by SSRF policy.")

    return cleaned


def sign_webhook_payload(secret: str, timestamp: int | str, body_bytes: bytes) -> str:
    """Compute HMAC-SHA256 signature for webhook notifications."""
    ts_str = str(timestamp).encode("utf-8")
    message = ts_str + b"." + body_bytes
    digest = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"v1={digest}"


def verify_webhook_signature(
    secret: str,
    timestamp: int | str,
    body_bytes: bytes,
    signature: str,
    max_age_seconds: int = 300,
    now_ts: Optional[int] = None,
) -> bool:
    """Verify HMAC-SHA256 webhook signature and enforce timestamp replay window."""
    if not secret or not signature:
        return False
    try:
        ts_int = int(timestamp)
    except (TypeError, ValueError):
        return False

    current = utc_timestamp() if now_ts is None else int(now_ts)
    if abs(current - ts_int) > max_age_seconds:
        return False

    expected = sign_webhook_payload(secret, ts_int, body_bytes)
    return hmac.compare_digest(expected, signature.strip())
