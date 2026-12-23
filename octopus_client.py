"""Planned smart-charge windows from Octopus Energy's Kraken GraphQL API.

Intelligent Octopus Go schedules a car's charging itself and publishes the
plan as "dispatches": absolute start/end times, usually a few hours ahead.
This module reads that plan and nothing else. It never asks Octopus to start,
stop or bump a charge; the only thing it feeds into voltage control is "a
charge is scheduled now", which can only narrow the operating band. See
docs/octopus-integration.md.

The wire protocol is the same one the Home Assistant Octopus Energy
integration (https://github.com/BottlecapDave/HomeAssistant-OctopusEnergy)
uses: `obtainKrakenToken` exchanges the account's API key for a JWT, and
`flexPlannedDispatches(deviceId)` returns the plan. `plannedDispatches`,
the older query, was withdrawn by Octopus in 2026.

The standard library's http.client is enough for a JSON POST, so this adds
no dependency. The HTTP call blocks, which the Modbus loop cannot afford, so
`OctopusScheduleMonitor` runs it on a background thread and the control loop
only ever reads an immutable snapshot.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_API_HOST = "api.octopus.energy"
_GRAPHQL_PATH = "/v1/graphql/"
_USER_AGENT = "solis-tools-octopus-client/1"

# Octopus's JWTs last an hour. Renewing five minutes early means a slow
# request never carries a token that expires in flight.
_TOKEN_RENEWAL_MARGIN_S = 300.0
_DEFAULT_TOKEN_LIFETIME_S = 3600.0

# Every value this client puts into a query is checked against one of these
# first, then embedded with json.dumps. The Home Assistant integration's
# queries embed literals rather than declaring variables, and those are the
# queries known to work against the live schema; the checks are what make
# embedding safe.
_API_KEY_PATTERN = re.compile(r"^sk_live_[A-Za-z0-9]{8,128}$")
_ACCOUNT_PATTERN = re.compile(r"^A-[0-9A-Z]{4,16}$")
_DEVICE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

# The codes the Home Assistant integration treats as a refused key. Octopus
# publishes no list, so a code that is missing here is reported, not guessed at.
_AUTHENTICATION_CODES = frozenset(
    {"KT-CT-1111", "KT-CT-1134", "KT-CT-1135", "KT-CT-1139", "KT-CT-1143", "OE-0103"}
)
_TOKEN_EXPIRED_CODE = "KT-CT-1124"
_TOKEN_CODES = _AUTHENTICATION_CODES | {_TOKEN_EXPIRED_CODE}
_RATE_LIMIT_CODE = "KT-CT-1199"

# States in which a device cannot have a plan. That integration also leaves out
# the test charge states, but the car draws current in those, and a state added
# or renamed by Octopus must not lose a working car: all others are read.
_NEVER_PLANNED_STATES = frozenset({"RETIRED", "AUTHENTICATION_PENDING", "AUTHENTICATION_FAILED"})

# The longest wait between refreshes that Octopus keeps rate-limiting. Charges
# are planned hours ahead, and a plan the hub hands over is good for as long.
RATE_LIMIT_MAX_DELAY_S = 15 * 60.0


class OctopusError(ConnectionError):
    """Base class for anything that stops this client reading the schedule."""


class OctopusAuthError(OctopusError):
    """The API key was refused, or the account or device could not be found."""


class OctopusProtocolError(OctopusError):
    """Octopus answered with something this client cannot interpret."""


class OctopusQueryError(OctopusError):
    """Octopus answered one query with an error."""


class OctopusRateLimitError(OctopusError):
    """Octopus asked for fewer requests."""


def _check(value: str, pattern: re.Pattern[str], what: str) -> str:
    if not pattern.match(value):
        raise OctopusAuthError(f"{what} is not in the expected format")
    return value


@dataclass
class OctopusCredentials:
    """What is persisted between runs.

    Octopus issues no long-lived refresh token to a personal API key (its
    refresh token expires within days), so the key itself is the credential.
    It can read the account and change Intelligent Octopus preferences, so it
    is stored at 0600 in the private state directory, like the Hypervolt
    refresh token, and never logged or streamed.

    `device_ids` is a cache of the account's enrolled devices, not a choice:
    every refresh lists the devices again and replaces it (see
    `OctopusClient.planned_dispatches`). `device_id` is the first of them,
    kept for readers of the file that predate the list.
    """

    api_key: str
    account_number: str | None = None
    device_ids: list[str] = field(default_factory=list)

    @property
    def device_id(self) -> str | None:
        return self.device_ids[0] if self.device_ids else None

    def validate(self) -> None:
        _check(self.api_key, _API_KEY_PATTERN, "Octopus API key")
        if self.account_number is not None:
            _check(self.account_number, _ACCOUNT_PATTERN, "Octopus account number")
        for device in self.device_ids:
            _check(device, _DEVICE_PATTERN, "Octopus device ID")

    @classmethod
    def load(cls, path: Path) -> OctopusCredentials:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise OctopusAuthError(
                f"no Octopus credentials at {path}; run octopus-login first"
            ) from None
        except (OSError, UnicodeDecodeError) as exc:
            raise OctopusAuthError(f"Octopus credentials file is unreadable: {exc}") from exc
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise OctopusAuthError(f"Octopus credentials file at {path} is corrupt: {exc}") from exc
        if not isinstance(value, dict) or not value.get("api_key"):
            raise OctopusAuthError(f"Octopus credentials file at {path} has no api_key")
        devices = value.get("device_ids")
        if not isinstance(devices, list):
            devices = [value["device_id"]] if value.get("device_id") else []
        credentials = cls(
            api_key=str(value["api_key"]),
            account_number=str(value["account_number"]) if value.get("account_number") else None,
            device_ids=[str(device) for device in devices if device],
        )
        credentials.validate()
        return credentials

    def save(self, path: Path) -> None:
        self.validate()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = json.dumps(
            {
                "api_key": self.api_key,
                "account_number": self.account_number,
                "device_id": self.device_id,
                "device_ids": self.device_ids,
            },
            indent=2,
        )
        temporary = path.with_suffix(path.suffix + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as destination:
                destination.write(payload)
            os.replace(temporary, path)
        except OSError:
            # A copy of the key under a name nobody will look for.
            with suppress(OSError):
                temporary.unlink()
            raise


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise OctopusProtocolError("dispatch time is missing")
    # datetime.fromisoformat only accepts a trailing "Z" from Python 3.11.
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise OctopusProtocolError(f"dispatch time {value!r} is not ISO 8601") from exc
    if parsed.tzinfo is None:
        # A naive time could be read as UTC or as local time; an hour's error
        # around a clock change would put the tightened band in the wrong slot.
        raise OctopusProtocolError(f"dispatch time {value!r} has no UTC offset")
    if not 2000 < parsed.year < 9999:
        # A stand-in for "no time". Changing its time zone or taking the lead time
        # from it can overflow, the second on the control loop.
        raise OctopusProtocolError(f"dispatch time {value!r} is out of range")
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class ChargeWindow:
    """One planned charge, in UTC. `kind` is Octopus's dispatch type, such as
    SMART or BOOST; every kind means the car is expected to draw current."""

    start: datetime
    end: datetime
    kind: str = "SMART"

    def stream_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.astimezone().isoformat(timespec="seconds"),
            "end": self.end.astimezone().isoformat(timespec="seconds"),
            "kind": self.kind,
        }


def merge_windows(windows: list[ChargeWindow]) -> tuple[ChargeWindow, ...]:
    """Sort and join windows that touch or overlap.

    Octopus returns a long charge as consecutive half-hour dispatches. Merged,
    the band is not relaxed for an instant at each half-hour boundary, and the
    dashboard shows one charge rather than six.
    """
    merged: list[ChargeWindow] = []
    for window in sorted(windows, key=lambda item: item.start):
        if merged and window.start <= merged[-1].end:
            last = merged[-1]
            merged[-1] = ChargeWindow(
                last.start,
                max(last.end, window.end),
                last.kind if last.kind == window.kind else "MIXED",
            )
        else:
            merged.append(window)
    return tuple(merged)


@dataclass(frozen=True)
class OctopusPlan:
    """One read of the plan. `error` says what is missing from it, if anything:
    the windows are still the best known. `fetched_at` is None for a plan read
    from Octopus just now."""

    windows: tuple[ChargeWindow, ...] = ()
    fetched_at: datetime | None = None
    error: str | None = None
    rate_limited: bool = False


@dataclass(frozen=True)
class OctopusSchedule:
    """An immutable view of the plan, safe to hand across threads.

    `windows` is what the voltage band follows: Octopus's plan, merged, with a
    charge already under way kept to its end even if Octopus drops or shortens
    it (see `OctopusScheduleMonitor.refresh`). `dispatches` is Octopus's plan
    exactly as it last sent it, unmerged, for anything that needs to know when
    Octopus is actually dispatching, such as pricing a half-hour or planning
    around the car: a kept window covers time Octopus no longer plans to
    charge in.
    """

    windows: tuple[ChargeWindow, ...] = ()
    fetched_at: datetime | None = None
    last_error: str | None = None
    dispatches: tuple[ChargeWindow, ...] = ()

    def active_window(self, now: datetime, lead_time_s: float) -> ChargeWindow | None:
        """The window whose tightened band applies at `now`, starting
        `lead_time_s` early so voltage is already inside the charger's limits
        when it tries to start drawing current."""
        lead = timedelta(seconds=lead_time_s)
        for window in self.windows:
            if window.start - lead <= now < window.end:
                return window
        return None

    def window_at(
        self, now: datetime, lead_time_s: float
    ) -> tuple[ChargeWindow | None, datetime | None]:
        """The active window, and when that answer next changes (the active
        window's end, or the next lead-in), or None if it never does. A caller
        that keeps the second value needs no rescan until then."""
        active = self.active_window(now, lead_time_s)
        if active is not None:
            return active, active.end
        following = self.next_window(now, lead_time_s)
        return None, following.start - timedelta(seconds=lead_time_s) if following else None

    def next_window(self, now: datetime, lead_time_s: float) -> ChargeWindow | None:
        lead = timedelta(seconds=lead_time_s)
        for window in self.windows:
            if window.start - lead > now:
                return window
        return None

    def upcoming(self, now: datetime) -> tuple[ChargeWindow, ...]:
        return tuple(window for window in self.windows if window.end > now)

    def stream_dict(self, now: datetime, lead_time_s: float) -> dict[str, Any]:
        active = self.active_window(now, lead_time_s)
        following = self.next_window(now, lead_time_s)
        return {
            "charge_window_active": active is not None,
            "active_window": active.stream_dict() if active else None,
            "next_window": following.stream_dict() if following else None,
            "planned_windows": [window.stream_dict() for window in self.upcoming(now)],
            "dispatches": [window.stream_dict() for window in self.dispatches if window.end > now],
            "lead_time_s": lead_time_s,
            "fetched_at": (
                self.fetched_at.astimezone().isoformat(timespec="seconds")
                if self.fetched_at
                else None
            ),
            "last_error": self.last_error,
        }


def _jwt_lifetime_s(token: str, now_wall: float) -> float:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        remaining = float(claims["exp"]) - now_wall
    except (IndexError, KeyError, TypeError, ValueError):
        return _DEFAULT_TOKEN_LIFETIME_S
    return max(0.0, min(remaining, _DEFAULT_TOKEN_LIFETIME_S))


class OctopusClient:
    """Blocking GraphQL client. Call it from OctopusScheduleMonitor's thread
    or from a one-shot command, never from the Modbus poll loop."""

    def __init__(
        self,
        credentials: OctopusCredentials,
        *,
        timeout: float = 10.0,
        host: str = _API_HOST,
        port: int = 443,
        use_tls: bool = True,
        on_devices_changed: Callable[[OctopusCredentials], None] | None = None,
    ):
        credentials.validate()
        self.credentials = credentials
        # Called, on the refreshing thread, when the account's device list
        # differs from the cached one, so the caller can save it.
        self.on_devices_changed = on_devices_changed
        self.timeout = timeout
        self.host = host
        self.port = port
        self.use_tls = use_tls
        self._token: str | None = None
        self._token_renew_at = 0.0
        # Built once: a default context loads the system CA bundle, which cost
        # more CPU than the request itself when every connection made its own.
        self._ssl_context: ssl.SSLContext | None = None
        if use_tls:
            self._ssl_context = ssl.create_default_context()
            self._ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._connection: http.client.HTTPConnection | None = None
        self._session_depth = 0
        # Whether, in the session under way, the token was issued, has been
        # answered, and has been refused something.
        self._token_new = False
        self._token_answered = False
        self._token_doubted = False
        # Each device's plan as last read, for when it cannot be.
        self._device_windows: dict[str, list[ChargeWindow]] = {}

    @contextmanager
    def _session(self) -> Iterator[None]:
        """Share one keep-alive connection between the requests of one
        operation, typically a token renewal and the query, so an hourly token
        renewal costs no second TLS handshake. It is closed afterwards rather
        than kept for the next refresh minutes later, when the server will
        have dropped it and the first request would fail.

        A token that had nothing but errors is dropped at the end too. The
        reason may be one this client does not know to mean the token, and the
        next operation is the time to find out, not the same one."""
        if self._session_depth == 0:
            self._token_new = self._token_answered = self._token_doubted = False
        self._session_depth += 1
        try:
            yield
        finally:
            self._session_depth -= 1
            if self._session_depth == 0:
                if self._token_doubted and not self._token_answered:
                    self._token = None
                if self._connection is not None:
                    self._connection.close()
                    self._connection = None

    def _open(self) -> http.client.HTTPConnection:
        if self._connection is None:
            if self._ssl_context is not None:
                self._connection = http.client.HTTPSConnection(
                    self.host, self.port, timeout=self.timeout, context=self._ssl_context
                )
            else:
                self._connection = http.client.HTTPConnection(
                    self.host, self.port, timeout=self.timeout
                )
        return self._connection

    def _post(self, query: str, token: str | None) -> dict[str, Any]:
        connection = self._open()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        }
        if token is not None:
            headers["Authorization"] = f"JWT {token}"
        try:
            connection.request(
                "POST", _GRAPHQL_PATH, body=json.dumps({"query": query}), headers=headers
            )
            response = connection.getresponse()
            body = response.read()
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            self._connection = None
            raise OctopusError(f"Octopus API unreachable: {exc}") from exc
        if self._session_depth == 0:
            connection.close()
            self._connection = None
        if response.status in (401, 403):
            self._token_doubted = True
            raise OctopusAuthError(f"Octopus refused the request (HTTP {response.status})")
        if response.status == 429:
            raise OctopusRateLimitError("Octopus API answered HTTP 429: too many requests")
        if response.status != 200:
            raise OctopusError(f"Octopus API answered HTTP {response.status}")
        try:
            value = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise OctopusProtocolError(f"Octopus API sent invalid JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise OctopusProtocolError("Octopus API response is not a JSON object")
        return value

    @staticmethod
    def _errors(value: dict[str, Any]) -> tuple[str | None, set[str]]:
        """What the reply's errors say, and their codes."""
        errors = value.get("errors")
        if not errors:
            return None, set()
        messages, codes = [], set()
        for error in errors if isinstance(errors, list) else [errors]:
            if isinstance(error, dict):
                extensions = error.get("extensions")
                code = extensions.get("errorCode") if isinstance(extensions, dict) else None
                message = str(error.get("message", "unknown error"))
                messages.append(f"{code}: {message}" if code else message)
                codes.add(str(code))
            else:
                messages.append(str(error))
        return "; ".join(messages), codes

    def _obtain_token(self) -> str:
        self._token = None
        query = (
            "mutation { obtainKrakenToken(input: { APIKey: "
            f"{json.dumps(self.credentials.api_key)} }}) {{ token }} }}"
        )
        value = self._post(query, None)
        errors, codes = self._errors(value)
        if _RATE_LIMIT_CODE in codes:
            raise OctopusRateLimitError(f"Octopus is limiting requests: {errors}")
        if codes & _AUTHENTICATION_CODES:
            raise OctopusAuthError(f"Octopus refused the API key: {errors}")
        token = ((value.get("data") or {}).get("obtainKrakenToken") or {}).get("token")
        if errors or not isinstance(token, str) or not token:
            raise OctopusError(f"Octopus issued no token: {errors or 'and gave no reason'}")
        self._token, self._token_new = token, True
        self._token_renew_at = (
            time.monotonic() + _jwt_lifetime_s(token, time.time()) - _TOKEN_RENEWAL_MARGIN_S
        )
        return token

    def _query(self, query: str) -> dict[str, Any]:
        """Run an authenticated query, renewing the token once if Octopus says
        the token is what is wrong: it can be revoked before its stated expiry.

        Any other error keeps it. Octopus limits token requests per account, so
        answering "Too many requests" with a new token made matters worse.
        """
        # A new token is used whatever its expiry says. With this machine's clock
        # wrong, every one looked expired, and each query asked for another.
        current = self._token_new or time.monotonic() < self._token_renew_at
        kept = self._token if current else None
        value = self._post(query, kept or self._obtain_token())
        errors, codes = self._errors(value)
        # A token issued a moment ago is not what is wrong, nor one that has just
        # been answered, unless it has expired since: "Unauthorized" for a single
        # device would otherwise cost a token at every refresh.
        suspect = {_TOKEN_EXPIRED_CODE} if self._token_answered else _TOKEN_CODES
        if codes & suspect and not self._token_new:
            value = self._post(query, self._obtain_token())
            errors, codes = self._errors(value)
        if _RATE_LIMIT_CODE in codes:
            raise OctopusRateLimitError(f"Octopus is limiting requests: {errors}")
        if errors:
            self._token_doubted = True
            raise OctopusQueryError(f"Octopus API query failed: {errors}")
        data = value.get("data")
        if not isinstance(data, dict):
            raise OctopusProtocolError("Octopus API response has no data")
        self._token_answered = True
        return data

    def discover_account_number(self) -> str:
        with self._session():
            return self._discover_account_number()

    def _discover_account_number(self) -> str:
        data = self._query("query { viewer { accounts { number } } }")
        accounts = (data.get("viewer") or {}).get("accounts") or []
        numbers = [
            account["number"]
            for account in accounts
            if isinstance(account, dict) and isinstance(account.get("number"), str)
        ]
        if not numbers:
            raise OctopusAuthError("this Octopus API key has no accounts")
        if len(numbers) > 1:
            raise OctopusAuthError(
                f"this API key has {len(numbers)} accounts ({', '.join(numbers)}); "
                "choose one with --account"
            )
        self.credentials.account_number = _check(numbers[0], _ACCOUNT_PATTERN, "account number")
        return self.credentials.account_number

    def discover_devices(self) -> list[str]:
        with self._session():
            return self._discover_devices()

    def _discover_devices(self) -> list[str]:
        return self._update_devices(self._list_devices())

    def _list_devices(self) -> list[str]:
        account = self.credentials.account_number or self._discover_account_number()
        data = self._query(
            f"query {{ devices(accountNumber: {json.dumps(account)}) "
            "{ id status { currentState } } }"
        )
        devices = []
        for device in data.get("devices") or []:
            if not isinstance(device, dict) or not isinstance(device.get("id"), str):
                continue
            status = device.get("status")
            state = status.get("currentState") if isinstance(status, dict) else None
            # An ID that cannot go into a query is one device lost, not all.
            if state not in _NEVER_PLANNED_STATES and _DEVICE_PATTERN.match(device["id"]):
                devices.append(device["id"])
        return devices

    def _update_devices(self, devices: list[str]) -> list[str]:
        """Save the account's devices as Octopus lists them now in the
        credentials, reporting them through `on_devices_changed` if they
        differ from the cached list.

        Octopus gives a car a new device ID when it is enrolled again and
        answers the old ID with an empty plan rather than an error, so a
        cached ID can't be trusted to still mean the car.
        """
        account = self.credentials.account_number
        if not devices:
            # Not an auth error: a car being re-enrolled is briefly listed
            # nowhere, and the monitor keeps the last good plan meanwhile.
            raise OctopusError(
                f"account {account} has no Intelligent Octopus device; "
                "is the car or charger enrolled?"
            )
        if devices != self.credentials.device_ids:
            self.credentials.device_ids = devices
            if self.on_devices_changed is not None:
                self.on_devices_changed(self.credentials)
        return devices

    def planned_dispatches(self) -> list[ChargeWindow]:
        return list(self.read_plan().windows)

    def read_plan(self) -> OctopusPlan:
        """Every enrolled device's plan together: a dispatch for any of them
        bills the whole house off-peak.

        The device list is read again every time. If that one query fails for
        a transient reason, the cached list is used rather than failing the
        refresh; a refused key still fails it. A device whose plan cannot be
        read keeps the windows it last had, and fails the refresh only when no
        other device could be read either.
        """
        with self._session():
            try:
                return self._read_plan()
            except (AttributeError, LookupError, TypeError, ValueError) as exc:
                raise OctopusProtocolError(
                    f"Octopus sent a reply of an unexpected shape ({type(exc).__name__})"
                ) from exc

    def _read_plan(self) -> OctopusPlan:
        problems: list[str] = []
        rate_limited = False
        try:
            listed = self._list_devices()
        except OctopusAuthError:
            raise
        except OctopusError as exc:
            # Without a token the plans would only ask for one again.
            if not self.credentials.device_ids or self._token is None:
                raise
            devices = self.credentials.device_ids
            problems.append(f"the device list could not be read: {exc}")
            rate_limited = isinstance(exc, OctopusRateLimitError)
        else:
            devices = self._update_devices(listed)
        read: dict[str, list[ChargeWindow]] = {}
        failure: OctopusError | None = None
        for device in devices:
            try:
                read[device] = self._planned_dispatches(device)
            except OctopusAuthError:
                raise
            except (OctopusQueryError, OctopusProtocolError) as exc:
                failure = failure or exc
            except OctopusError as exc:
                # Rate-limited or unreachable: asking for the rest would only
                # add load, or wait out another timeout.
                failure = exc
                rate_limited = rate_limited or isinstance(exc, OctopusRateLimitError)
                break
        if failure is not None:
            if not read:
                raise failure
            problems.append(
                f"{len(devices) - len(read)} of {len(devices)} devices gave no plan: {failure}"
            )
        self._device_windows = {
            device: read[device] if device in read else self._device_windows.get(device, [])
            for device in devices
        }
        return OctopusPlan(
            tuple(window for windows in self._device_windows.values() for window in windows),
            error="; ".join(problems) or None,
            rate_limited=rate_limited,
        )

    def _planned_dispatches(self, device: str) -> list[ChargeWindow]:
        data = self._query(
            f"query {{ flexPlannedDispatches(deviceId: {json.dumps(device)}) "
            "{ start end type } }"
        )
        dispatches = data.get("flexPlannedDispatches")
        if dispatches is None:
            return []
        if not isinstance(dispatches, list):
            raise OctopusProtocolError("flexPlannedDispatches is not a list")
        windows = []
        for item in dispatches:
            if not isinstance(item, dict):
                raise OctopusProtocolError("a planned dispatch is not an object")
            start, end = _parse_time(item.get("start")), _parse_time(item.get("end"))
            if end <= start:
                raise OctopusProtocolError("a planned dispatch ends before it starts")
            windows.append(ChargeWindow(start, end, str(item.get("type") or "SMART")))
        return windows


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# How long a plan the hub wrote stays current. The hub reads Octopus every
# three minutes and retries a failure after one, so a quarter of an hour
# without a fresh read means the hub's own read is failing.
HUB_PLAN_MAX_AGE_S = 15 * 60.0
# Reading a local file is cheap: follow the hub's plan within seconds.
HUB_PLAN_INTERVAL_S = 15.0


class HubPlanFile:
    """Octopus's charge plan as the Wattlark hub read it, from the file the
    hub writes, in place of an OctopusClient.

    Under a hub, the hub is the one thing that talks to Octopus. With the hub,
    this poller and an app each reading the same account, Octopus began
    refusing requests as "Too many requests". The monitor treats a missing,
    unreadable or stale file exactly as it treats Octopus failing: the last
    plan is kept and the error reported.

    The file: ``{"fetched_at": ISO time of the hub's last good read,
    "planned": [{"start", "end", "kind"}], "error": str | null}``.
    """

    timeout = 1.0

    def __init__(
        self,
        path: Path,
        max_age_s: float = HUB_PLAN_MAX_AGE_S,
        clock: Callable[[], datetime] = _utc_now,
    ):
        self.path = path
        self.max_age_s = max_age_s
        self.clock = clock

    def planned_dispatches(self) -> list[ChargeWindow]:
        return list(self.read_plan().windows)

    def read_plan(self) -> OctopusPlan:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise OctopusError("the hub has not written Octopus's charge plan yet") from None
        except (OSError, ValueError) as exc:
            raise OctopusError(f"cannot read the hub's Octopus charge plan: {exc}") from None
        if not isinstance(data, dict):
            raise OctopusProtocolError("the hub's Octopus charge plan is not an object")
        error = data.get("error") if isinstance(data.get("error"), str) else None
        if data.get("fetched_at") is None:
            raise OctopusError(error or "the hub has not read Octopus's charge plan yet")
        fetched = _parse_time(data.get("fetched_at"))
        age_s = (self.clock() - fetched).total_seconds()
        if age_s > self.max_age_s:
            reason = f": {error}" if error else ""
            raise OctopusError(
                f"the hub's last good read of Octopus is {age_s / 60:.0f} minutes old{reason}"
            )
        planned = data.get("planned")
        if not isinstance(planned, list):
            raise OctopusProtocolError("the hub's Octopus charge plan has no planned list")
        windows = []
        for item in planned:
            if not isinstance(item, dict):
                raise OctopusProtocolError("a planned dispatch is not an object")
            start, end = _parse_time(item.get("start")), _parse_time(item.get("end"))
            if end <= start:
                raise OctopusProtocolError("a planned dispatch ends before it starts")
            kind = item.get("kind")
            windows.append(ChargeWindow(start, end, kind if isinstance(kind, str) else "SMART"))
        return OctopusPlan(tuple(windows), fetched, error)


@dataclass
class OctopusScheduleMonitor:
    """Refresh the plan on a background thread and publish immutable snapshots.

    Two rules decide what a failed or surprising refresh does, and both only
    ever keep the band tight for longer, never relax it early:

    - a failed refresh keeps the last good windows. They are absolute times,
      so they stay true until Octopus replans, and a cloud outage must not
      quietly drop the protection for a charge that is already scheduled;
    - a window that has started is kept until its planned end even if the
      next refresh no longer lists it, because Octopus can drop or shorten a
      dispatch once it is running while the car is still charging.
    """

    client: OctopusClient | HubPlanFile
    interval_s: float = 180.0
    lead_time_s: float = 300.0
    clock: Callable[[], datetime] = _utc_now
    # Replaced whole, never mutated: one attribute store is atomic, so the
    # control loop reads it with no lock to contend for on every sample.
    _schedule: OctopusSchedule = field(default_factory=OctopusSchedule)
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None
    consecutive_failures: int = 0
    # Refreshes in a row that Octopus rate-limited, wholly or in part.
    rate_limits: int = 0

    def snapshot(self) -> OctopusSchedule:
        return self._schedule

    def refresh(self) -> OctopusSchedule:
        """Fetch once, synchronously. Raises only OctopusAuthError, which is a
        configuration mistake rather than a transient failure."""
        now = self.clock()
        previous = self.snapshot()
        try:
            plan = self.client.read_plan()
        except OctopusAuthError:
            raise
        except OctopusError as exc:
            self.consecutive_failures += 1
            self.rate_limits = self.rate_limits + 1 if isinstance(exc, OctopusRateLimitError) else 0
            schedule = OctopusSchedule(
                previous.windows, previous.fetched_at, str(exc), previous.dispatches
            )
        else:
            self.consecutive_failures = 0
            self.rate_limits = self.rate_limits + 1 if plan.rate_limited else 0
            fetched = list(plan.windows)
            # As Octopus sent them, before a started window is kept below.
            dispatches = tuple(sorted((w for w in fetched if w.end > now), key=lambda w: w.start))
            # Lead time 0: a window still in its lead-in has not started, so
            # a cancellation Octopus sends before then is honoured.
            started = previous.active_window(now, 0.0)
            if started is not None:
                fetched.append(started)
            schedule = OctopusSchedule(
                tuple(window for window in merge_windows(fetched) if window.end > now),
                plan.fetched_at or now,
                plan.error,
                dispatches,
            )
        return self._publish(schedule)

    def _publish(self, schedule: OctopusSchedule) -> OctopusSchedule:
        # A new object is what tells the stream to send the plan again, and the
        # hub's file is read every 15 s but changes every few minutes.
        if schedule != self._schedule:
            self._schedule = schedule
        return self._schedule

    def _delay_s(self) -> float:
        if self.rate_limits:
            longest = max(self.interval_s, RATE_LIMIT_MAX_DELAY_S)
            return min(longest, self.interval_s * 2.0 ** min(self.rate_limits - 1, 10))
        if self.consecutive_failures:
            # Retry sooner after a failure, but never faster than once a
            # minute: Octopus rate-limits token requests per account.
            return min(self.interval_s, 60.0 * self.consecutive_failures)
        # main() fetches once before starting the thread; do not repeat it.
        return self.interval_s if self.snapshot().fetched_at else 0.0

    def publish_error(self, message: str) -> None:
        previous = self.snapshot()
        self._publish(
            OctopusSchedule(previous.windows, previous.fetched_at, message, previous.dispatches)
        )
        self.consecutive_failures += 1
        self.rate_limits = 0

    def _run(self) -> None:
        while not self._stop.wait(self._delay_s()):
            try:
                self.refresh()
            except OctopusAuthError as exc:
                self.publish_error(str(exc))
            except Exception as exc:  # the thread must outlive a surprise
                self.publish_error(f"unexpected Octopus error: {exc}")

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="octopus-schedule", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            # Bounded by the HTTP timeout; the thread is a daemon, so a
            # request stuck past it cannot hold the process open.
            self._thread.join(self.client.timeout + 1)
            self._thread = None
