"""Authentication, signed session tokens, password hashing, and rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PBKDF2_ITERATIONS = 260_000
SESSION_TTL_SECONDS = 12 * 3600  # 12 hours
MAX_LOGIN_ATTEMPTS = 5
ATTEMPT_WINDOW_SECONDS = 300
LOCKOUT_SECONDS = 300


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    """Hash a password with PBKDF2-HMAC-SHA256."""
    if salt is None:
        salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256$%d$%s$%s" % (
        PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(dk).decode("ascii"),
    )


def verify_password(password: str, encoded: str) -> bool:
    """Verify a password against a stored PBKDF2 hash in constant time."""
    try:
        algo, iter_str, salt_b64, dk_b64 = encoded.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(dk_b64.encode("ascii"))
    except (ValueError, TypeError):
        return False

    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


@dataclass
class RateLimiter:
    """Per-IP failed login rate limiter with lockout."""

    max_attempts: int = MAX_LOGIN_ATTEMPTS
    window_seconds: int = ATTEMPT_WINDOW_SECONDS
    lockout_seconds: int = LOCKOUT_SECONDS
    _failures: Dict[str, List[float]] = field(default_factory=dict)
    _locked_until: Dict[str, float] = field(default_factory=dict)

    def check(self, ip: str, now: Optional[float] = None) -> Tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic() if now is None else now
        locked_until = self._locked_until.get(ip, 0.0)
        if now < locked_until:
            return False, max(1, int(locked_until - now))
        return True, 0

    def record_failure(self, ip: str, now: Optional[float] = None) -> Tuple[int, int]:
        """Record a failed attempt. Returns (remaining_attempts, lockout_seconds)."""
        now = time.monotonic() if now is None else now
        cutoff = now - self.window_seconds
        recent = [t for t in self._failures.get(ip, []) if t >= cutoff]
        recent.append(now)
        self._failures[ip] = recent

        if len(recent) >= self.max_attempts:
            self._locked_until[ip] = now + self.lockout_seconds
            self._failures[ip] = []
            return 0, self.lockout_seconds
        return self.max_attempts - len(recent), 0

    def record_success(self, ip: str) -> None:
        self._failures.pop(ip, None)
        self._locked_until.pop(ip, None)


class AuthManager:
    """Manages password verification, signed session tokens, and config storage."""

    def __init__(
        self,
        password_hash: str,
        signing_secret: Optional[bytes] = None,
        session_ttl: int = SESSION_TTL_SECONDS,
    ) -> None:
        self.password_hash = password_hash
        self.signing_secret = signing_secret or secrets.token_bytes(32)
        self.session_ttl = session_ttl
        self.rate_limiter = RateLimiter()
        self._revoked_before: float = 0.0

    @classmethod
    def from_config_or_env(
        cls,
        config_path: Path,
        env_password: Optional[str] = None,
    ) -> Tuple["AuthManager", Optional[str]]:
        """Load auth config, or fall back to env var / generated one-time password.

        Returns (AuthManager, ephemeral_plaintext_password_if_generated).
        """
        env_pw = env_password if env_password is not None else os.environ.get("REMOTE_DESKTOP_PASSWORD")
        if env_pw:
            return cls(password_hash=hash_password(env_pw)), None

        if config_path.exists():
            data = json.loads(config_path.read_text(encoding="utf-8"))
            pw_hash = data.get("password_hash")
            secret_b64 = data.get("signing_secret")
            if pw_hash:
                secret = base64.b64decode(secret_b64) if secret_b64 else secrets.token_bytes(32)
                return cls(password_hash=pw_hash, signing_secret=secret), None

        # Generate a strong ephemeral password for this run
        ephemeral = secrets.token_urlsafe(12)
        return cls(password_hash=hash_password(ephemeral)), ephemeral

    @staticmethod
    def save_password_config(config_path: Path, password: str) -> None:
        """Persist hashed password and signing secret to config.json."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "password_hash": hash_password(password),
            "signing_secret": base64.b64encode(secrets.token_bytes(32)).decode("ascii"),
            "updated_at": int(time.time()),
        }
        config_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        try:
            os.chmod(config_path, 0o600)
        except OSError:
            pass

    def authenticate(self, password: str, client_ip: str) -> Tuple[bool, Optional[str], str]:
        """Validate password with rate limiting.

        Returns (ok, session_token, error_message).
        """
        allowed, retry_after = self.rate_limiter.check(client_ip)
        if not allowed:
            return False, None, f"Too many failed attempts. Try again in {retry_after}s."

        if verify_password(password, self.password_hash):
            self.rate_limiter.record_success(client_ip)
            return True, self.create_token(), ""

        remaining, lockout = self.rate_limiter.record_failure(client_ip)
        if lockout > 0:
            return False, None, f"Too many failed attempts. Locked out for {lockout}s."
        return False, None, f"Invalid password ({remaining} attempts remaining)."

    def create_token(self, now: Optional[float] = None) -> str:
        """Create an HMAC-SHA256 signed session token."""
        ts = int(time.time() if now is None else now)
        nonce = secrets.token_urlsafe(16)
        payload = f"{ts}.{nonce}".encode("ascii")
        sig = hmac.new(self.signing_secret, payload, hashlib.sha256).digest()
        sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
        return f"{ts}.{nonce}.{sig_b64}"

    def verify_token(self, token: Optional[str], now: Optional[float] = None) -> bool:
        """Verify token signature, expiration, and revocation."""
        if not token or not isinstance(token, str):
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        ts_str, nonce, sig_b64 = parts
        try:
            ts = int(ts_str)
        except ValueError:
            return False

        current = time.time() if now is None else now
        if ts < self._revoked_before:
            return False
        if current - ts > self.session_ttl or ts > current + 60:
            return False

        payload = f"{ts_str}.{nonce}".encode("ascii")
        expected_sig = hmac.new(self.signing_secret, payload, hashlib.sha256).digest()
        expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
        return hmac.compare_digest(sig_b64, expected_b64)

    def revoke_all_sessions(self) -> None:
        self._revoked_before = time.time() + 1.0
