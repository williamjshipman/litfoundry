"""Login attempt throttling with sliding window and exponential backoff."""

import math
from datetime import datetime, timedelta, timezone
from typing import TypedDict

from sqlalchemy import text
from sqlalchemy.orm import Session

from litfoundry.catalog import LoginThrottle
from litfoundry.catalog.models import LoginReservation

DEFAULT_AD_IDENTIFIER_MAX_ATTEMPTS = 3
# Time allowed for password hashing and catalogue writes, excluding directory I/O.
LOCAL_RESERVATION_SECONDS = 120


class ThrottleResult(TypedDict):
    """Result of a login throttle check."""

    throttled: bool
    retry_after_seconds: int | None


class ThrottlingPolicy:
    """Represents a throttling policy with configurable limits and backoff."""

    def __init__(
        self,
        max_attempts: int,
        window_minutes: int,
        backoff_base_seconds: float = 1.0,
        backoff_max_seconds: float = 900,
    ):
        """Initialize throttling policy.

        Args:
            max_attempts: Maximum attempts allowed in the window
            window_minutes: Duration of sliding window in minutes
            backoff_base_seconds: Initial backoff time in seconds (default 1s)
            backoff_max_seconds: Maximum backoff time in seconds (default 15 min = 900s)

        """
        self.max_attempts = max_attempts
        self.window_minutes = window_minutes
        self.backoff_base_seconds = backoff_base_seconds
        self.backoff_max_seconds = backoff_max_seconds

    @classmethod
    def from_policy_dict(cls, policy_dict: dict) -> "ThrottlingPolicy":
        """Create policy from dictionary.

        Args:
            policy_dict: Dictionary with keys:
                - per_ip_max_attempts: max attempts per IP per window
                - per_identifier_max_attempts: max attempts per identifier per window
                - window_minutes: sliding window duration
                - backoff_base_seconds: initial backoff (default 1)
                - backoff_max_seconds: max backoff (default 900)

        """
        return cls(
            max_attempts=policy_dict.get("per_ip_max_attempts", 10),
            window_minutes=policy_dict.get("window_minutes", 15),
            backoff_base_seconds=policy_dict.get("backoff_base_seconds", 1.0),
            backoff_max_seconds=policy_dict.get("backoff_max_seconds", 900),
        )


class LoginThrottler:
    """Manages login throttling with sliding window and exponential backoff."""

    def __init__(
        self,
        ip_policy: ThrottlingPolicy,
        identifier_policy: ThrottlingPolicy,
        provider: str = "local",
        reservation_seconds: float = LOCAL_RESERVATION_SECONDS,
    ):
        """Initialize throttler with separate policies for IP and identifier.

        Args:
            ip_policy: Policy for per-IP throttling
            identifier_policy: Policy for per-identifier (username) throttling
            provider: Namespace for provider-specific identifier counters
            reservation_seconds: Lifetime of a pending sign-in. It must exceed the
                slowest live verification, because an expired reservation is
                treated as abandoned and stops counting towards the limits.

        """
        self.ip_policy = ip_policy
        self.identifier_policy = identifier_policy
        self.provider = provider
        self.reservation_seconds = reservation_seconds

    def identifier_key(self, identifier: str) -> str:
        """Return the normalized provider-specific throttle key."""
        normalized = identifier.lower() if self.provider == "local" else identifier.casefold()
        return f"id:{self.provider}:{normalized.strip()}"

    def _capacity(
        self, session: Session, key: str, policy: ThrottlingPolicy, column, now: datetime
    ) -> ThrottleResult:
        """Check failures and outstanding reservations under the writer lock."""
        row = session.get(LoginThrottle, key)
        attempts = 0
        window_end = now
        if row and row.expires_at.replace(tzinfo=timezone.utc) > now:
            attempts = row.attempts
            window_end = row.expires_at.replace(tzinfo=timezone.utc)
        pending = [
            expires_at.replace(tzinfo=timezone.utc)
            for (expires_at,) in session.query(LoginReservation.expires_at).filter(column == key)
        ]

        def has_capacity(moment: datetime) -> bool:
            failures = attempts if window_end > moment else 0
            return failures + sum(end > moment for end in pending) < policy.max_attempts

        if has_capacity(now):
            return {"throttled": False, "retry_after_seconds": None}
        # Capacity returns when failures or abandoned reservations expire. Everything
        # has expired by the last of these moments, so one always qualifies.
        available_at = next(end for end in sorted([window_end, *pending]) if has_capacity(end))
        wait = math.ceil((available_at - now).total_seconds())
        return {"throttled": True, "retry_after_seconds": max(1, wait)}

    @staticmethod
    def _lock_reservations(session: Session) -> datetime:
        session.execute(text("BEGIN IMMEDIATE"))
        now = datetime.now(timezone.utc)
        session.query(LoginReservation).filter(LoginReservation.expires_at <= now).delete()
        return now

    def reserve(
        self, session: Session, reservation_id: str, ip: str, identifier: str, is_admin: bool
    ) -> ThrottleResult:
        """Admit one request atomically; caller supplies an independent short session."""
        now = self._lock_reservations(session)
        ip_key = f"ip:{ip}"
        key = None if is_admin else self.identifier_key(identifier)
        result = self._capacity(session, ip_key, self.ip_policy, LoginReservation.ip_key, now)
        if key is not None:
            by_identifier = self._capacity(
                session, key, self.identifier_policy, LoginReservation.identifier_key, now
            )
            # Report whichever block lasts longer.
            if (by_identifier["retry_after_seconds"] or 0) > (result["retry_after_seconds"] or 0):
                result = by_identifier
        if not result["throttled"]:
            session.add(
                LoginReservation(
                    id=reservation_id,
                    ip_key=ip_key,
                    identifier_key=key,
                    expires_at=now + timedelta(seconds=self.reservation_seconds),
                )
            )
        session.commit()
        return result

    def transfer(self, session: Session, reservation_id: str, identifier: str) -> ThrottleResult:
        """Atomically move the pending identifier to a resolved AD SID."""
        now = self._lock_reservations(session)
        reservation = session.get(LoginReservation, reservation_id)
        if reservation is None:
            session.commit()
            return {"throttled": True, "retry_after_seconds": 1}
        key = self.identifier_key(identifier)
        if reservation.identifier_key == key:
            reservation.expires_at = now + timedelta(seconds=self.reservation_seconds)
            session.commit()
            return {"throttled": False, "retry_after_seconds": None}
        result = self._capacity(
            session, key, self.identifier_policy, LoginReservation.identifier_key, now
        )
        if result["throttled"]:
            session.delete(reservation)
        else:
            reservation.identifier_key = key
            reservation.expires_at = now + timedelta(seconds=self.reservation_seconds)
        session.commit()
        return result

    def settle(self, session: Session, reservation_id: str, success: bool) -> bool:
        """Turn a pending reservation into a failure, or release it on success."""
        self._lock_reservations(session)
        reservation = session.get(LoginReservation, reservation_id)
        if reservation is None:
            session.commit()
            return False
        if success:
            if reservation.identifier_key is not None:
                session.query(LoginThrottle).filter_by(key=reservation.identifier_key).delete()
        else:
            self._record_key(session, reservation.ip_key, self.ip_policy)
            if reservation.identifier_key is not None:
                self._record_key(session, reservation.identifier_key, self.identifier_policy)
        session.delete(reservation)
        session.commit()
        return True

    def release(self, session: Session, reservation_id: str) -> None:
        """Drop a reservation whose password was never checked, keeping all counters."""
        self._lock_reservations(session)
        session.query(LoginReservation).filter_by(id=reservation_id).delete()
        session.commit()

    @staticmethod
    def _record_key(session: Session, key: str, policy: ThrottlingPolicy) -> None:
        now = datetime.now(timezone.utc)
        row = session.get(LoginThrottle, key)
        if row is None:
            session.add(
                LoginThrottle(
                    key=key,
                    attempts=1,
                    last_attempt_at=now,
                    expires_at=now + timedelta(minutes=policy.window_minutes),
                )
            )
        else:
            if row.expires_at.replace(tzinfo=timezone.utc) > now:
                row.attempts += 1
            else:
                row.attempts = 1
                row.expires_at = now + timedelta(minutes=policy.window_minutes)
            row.last_attempt_at = now
