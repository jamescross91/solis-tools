"""Cloud control surface for a Hypervolt EV charger.

Unlike the Solis inverter, a Hypervolt charger has no local protocol at all —
no Modbus, no OCPP, nothing on the LAN to connect to. Telemetry and control
both go through Hypervolt's own cloud API: a Keycloak-issued OAuth token for
auth, and a JSON-RPC-shaped WebSocket for everything else. This module is a
from-scratch reimplementation of that wire protocol, reverse-engineered from
the openly published Home Assistant integration
(https://github.com/gndean/home-assistant-hypervolt-charger), which Hypervolt
is aware of and has not objected to. Hypervolt does not document or support
this interface, so a failure here should be read as "the vendor changed
something", not "the network blipped" — see docs/hypervolt-integration.md.

The standard library has no WebSocket client, so `HypervoltWebSocket` hand-rolls the
RFC 6455 handshake and frame format rather than adding a dependency for it,
in the same spirit as this project's hand-rolled Modbus framing elsewhere. It
supports exactly what this client needs and nothing else: masked
client-to-server text frames, single-frame server-to-client text frames,
ping/pong keep-alive, and a clean close.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import os
import secrets
import socket
import ssl
import struct
import time
import urllib.parse
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Hardware limits Hypervolt itself enforces (its own protection kicks in
# outside this range regardless of what we ask for). A configured bound
# outside this range is a site-policy mistake, not a physical possibility.
HYPERVOLT_MIN_CURRENT_A = 6.0
HYPERVOLT_MAX_CURRENT_A = 32.0
_MIN_CURRENT_MA = round(HYPERVOLT_MIN_CURRENT_A * 1000)
_MAX_CURRENT_MA = round(HYPERVOLT_MAX_CURRENT_A * 1000)

_TOKEN_HOST = "kc.prod.hypervolt.co.uk"
_TOKEN_PATH = "/realms/retail-customers/protocol/openid-connect/token"
_API_HOST = "api.hypervolt.co.uk"
_USER_AGENT = "solis-tools-hypervolt-client/1"
_WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# A sync socket that has sent nothing for this long is treated as lost and
# reconnected. A connection broken by a network blip can stay "established"
# here for days with nothing arriving, and the charger looked stuck: no
# readings, and commands sent into the void. KEEPALIVE_PING_S makes sure
# Hypervolt always has something to answer, even with the car unplugged.
KEEPALIVE_PING_S = 30.0
SILENT_LIMIT_S = 90.0


class HypervoltError(ConnectionError):
    """Base class for anything that stops this client talking to Hypervolt."""


class HypervoltAuthError(HypervoltError):
    """Login, token refresh or charger discovery failed."""


class HypervoltProtocolError(HypervoltError):
    """The websocket connection was refused, closed, or sent something this
    client cannot parse. Reconnecting is the only recovery; a corrupted frame
    stream cannot be resumed mid-message."""


@dataclass
class HypervoltCredentials:
    """What is persisted between runs: a refresh token only, never a password.

    A Hypervolt account password is exchanged for a refresh token exactly
    once, interactively, by hypervolt_login.py (installed as hypervolt-login). Everything after that
    — including this client's own token refreshes — rotates the refresh token
    without ever touching the password again, so a leaked credentials file
    exposes charger control, not the account's email/password.
    """

    refresh_token: str
    charger_id: str | None = None

    @classmethod
    def load(cls, path: Path) -> HypervoltCredentials:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise HypervoltAuthError(
                f"no Hypervolt credentials at {path}; run hypervolt-login first"
            ) from None
        except (OSError, UnicodeDecodeError) as exc:
            raise HypervoltAuthError(f"Hypervolt credentials file is unreadable: {exc}") from exc
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise HypervoltAuthError(
                f"Hypervolt credentials file at {path} is corrupt: {exc}"
            ) from exc
        if not isinstance(value, dict) or not value.get("refresh_token"):
            raise HypervoltAuthError(f"Hypervolt credentials file at {path} has no refresh_token")
        charger_id = value.get("charger_id")
        return cls(
            refresh_token=str(value["refresh_token"]),
            charger_id=str(charger_id) if charger_id else None,
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = json.dumps(
            {"refresh_token": self.refresh_token, "charger_id": self.charger_id}, indent=2
        )
        temporary = path.with_suffix(path.suffix + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as destination:
                destination.write(payload)
                destination.flush()
                # The token this replaces may already have been spent.
                os.fsync(destination.fileno())
            os.replace(temporary, path)
        except OSError:
            # A copy of the token under a name nobody will look for.
            with suppress(OSError):
                temporary.unlink()
            raise


@dataclass
class HypervoltState:
    """The subset of Hypervolt's state this project acts on.

    `max_current_ma` and `charging` are the last CONFIRMED values from a state
    push, never an optimistically-assumed value from a command we just sent —
    a command over this websocket is fire-and-forget, and confirmation (if it
    comes at all) arrives later as an ordinary push. Reasoning from confirmed
    state only means a dropped confirmation shows up as "nothing changed"
    rather than as a false success feeding into voltage-safety decisions.
    """

    connected: bool = False
    charger_id: str | None = None
    max_current_ma: int | None = None
    charging: bool | None = None
    true_milli_amps: int | None = None
    watt_hours: int | None = None
    updated_monotonic: float | None = None
    # When the link last delivered any frame, a pong included. An idle car can
    # leave `updated_monotonic` standing still for hours, so only this tells a
    # quiet charger from a dead link. Kept across a reconnect, because opening
    # a socket proves nothing about the charger's side answering.
    last_frame_monotonic: float | None = None
    # Always None. It said why Hypervolt refused the separate session
    # socket, which it has since retired; kept so the stream field stays.
    session_error: str | None = None

    def is_charging(self, now: float, stale_age_s: float) -> bool:
        """Fail closed: stale or absent telemetry reads as "not charging", so
        a degraded Hypervolt connection falls back to today's pre-Hypervolt
        behaviour instead of guessing."""
        if not self.connected or self.charging is not True or self.updated_monotonic is None:
            return False
        return now - self.updated_monotonic <= stale_age_s


class HypervoltWebSocket:
    """A minimal RFC 6455 client: masked text frames out, text frames in.

    Fragmented (multi-frame) messages are not supported. Hypervolt's JSON
    messages are small, and a real fragmentation would need this to raise
    rather than silently misdecode a partial message — which is exactly what
    happens, via HypervoltProtocolError.
    """

    # The control loop waits for a send, which only ever blocks when the peer has
    # stopped reading for long enough to fill the socket's buffer.
    send_timeout_s = 1.0
    # Far above any message Hypervolt sends. A length read from a corrupt stream
    # would otherwise be collected for as long as anything kept arriving.
    max_frame_bytes = 1 << 20

    def __init__(self, host: str, port: int, connect_timeout_s: float, *, use_tls: bool = True):
        raw = socket.create_connection((host, port), timeout=connect_timeout_s)
        self.sock: socket.socket
        if use_tls:
            context = ssl.create_default_context()
            # create_default_context() already excludes SSLv2/SSLv3, but does
            # not raise its own minimum on older Python; TLS 1.0/1.1 are
            # broken protocols and the flow carries a Hypervolt account's
            # bearer token, so require 1.2+ explicitly rather than relying on
            # the interpreter's default.
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            self.sock = context.wrap_socket(raw, server_hostname=host)
        else:
            # Only ever False in tests, against a local fake server: production
            # always uses TLS to Hypervolt's real API.
            self.sock = raw
        self.sock.settimeout(connect_timeout_s)
        self.host = host
        self._buffer = b""
        # When any frame (a pong included) last arrived, for the keepalive.
        # Starts at the open so a socket that never sends anything is caught too.
        self.last_frame_monotonic = time.monotonic()
        self.frames_received = 0
        # The message that signed in, to recognise the answer to it.
        self.login_id: str | None = None

    def handshake(self, path: str, headers: dict[str, str]) -> None:
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        request_headers = {
            "Host": self.host,
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": key,
            "Sec-WebSocket-Version": "13",
            **headers,
        }
        request = "GET {} HTTP/1.1\r\n{}\r\n\r\n".format(
            path, "\r\n".join(f"{name}: {value}" for name, value in request_headers.items())
        )
        self.sock.sendall(request.encode("ascii"))
        response = self._read_until(b"\r\n\r\n")
        status_line = response.split(b"\r\n", 1)[0]
        if b" 101 " not in status_line:
            raise HypervoltProtocolError(f"Hypervolt websocket handshake refused: {status_line!r}")
        expected = base64.b64encode(hashlib.sha1((key + _WEBSOCKET_GUID).encode("ascii")).digest())
        if expected not in response:
            raise HypervoltProtocolError("Hypervolt websocket handshake accept key did not match")

    def _recv(self) -> bytes:
        # A peer that closes with unread data queued sends a TCP reset
        # instead of a clean FIN, which surfaces here as ConnectionResetError
        # rather than an empty read; either way the socket is gone, so both
        # collapse to the same typed error the rest of this client expects.
        try:
            return self.sock.recv(4096)
        except OSError as exc:
            raise HypervoltProtocolError(f"Hypervolt websocket connection lost: {exc}") from exc

    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self._buffer:
            chunk = self._recv()
            if not chunk:
                raise HypervoltProtocolError("Hypervolt websocket closed during handshake")
            self._buffer += chunk
        index = self._buffer.index(marker) + len(marker)
        result, self._buffer = self._buffer[:index], self._buffer[index:]
        return result

    @staticmethod
    def _masked(payload: bytes) -> bytes:
        mask = secrets.token_bytes(4)
        return mask + bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def ping(self) -> None:
        self._send_frame(0x9, b"")

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 1 << 16:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        self.sock.sendall(bytes(header) + self._masked(payload))

    def poll_recv(self, last_frame: int | None = None) -> str | None:
        """Return the next whole text message, or None if there is not one yet
        or `frames_received` has reached `last_frame`.

        Never waits. A frame that has only partly arrived stays in the buffer
        until the rest does; if it never does, no frame completes and the
        client's silence limit ends the connection.
        """
        while last_frame is None or self.frames_received < last_frame:
            frame = self._take_frame()
            if frame is None:
                if not self._receive_waiting():
                    return None
                continue
            fin, opcode, payload = frame
            self.last_frame_monotonic = time.monotonic()
            self.frames_received += 1
            if not fin:
                raise HypervoltProtocolError("a fragmented Hypervolt websocket message arrived")
            if opcode == 0x8:
                raise HypervoltProtocolError("Hypervolt websocket was closed by the server")
            if opcode == 0x9:  # ping
                try:
                    self._send_frame(0xA, payload)
                except OSError as exc:
                    raise HypervoltProtocolError(
                        f"Hypervolt websocket connection lost: {exc}"
                    ) from exc
            elif opcode == 0x1:
                return payload.decode("utf-8", "replace")
            # Anything else, a pong included, only proves the peer is there.
        return None

    def _receive_waiting(self) -> bool:
        """Buffer what has already arrived; False when that is nothing."""
        self.sock.settimeout(0)
        try:
            chunk = self.sock.recv(65536)
        except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return False
        except OSError as exc:
            raise HypervoltProtocolError(f"Hypervolt websocket connection lost: {exc}") from exc
        finally:
            self.sock.settimeout(self.send_timeout_s)
        if not chunk:
            raise HypervoltProtocolError("Hypervolt websocket closed unexpectedly")
        self._buffer += chunk
        return True

    def _take_frame(self) -> tuple[bool, int, bytes] | None:
        """Remove one whole frame from the buffer: (last fragment, opcode, payload)."""
        buffer = self._buffer
        if len(buffer) < 2:
            return None
        # Per RFC 6455 the server must not mask its frames; a compliant
        # Hypervolt server never sets this bit, so it is not checked here.
        length, start = buffer[1] & 0x7F, 2
        if length >= 126:
            start = 4 if length == 126 else 10
            if len(buffer) < start:
                return None
            length = int.from_bytes(buffer[2:start], "big")
        if length > self.max_frame_bytes:
            raise HypervoltProtocolError(f"a {length} byte Hypervolt websocket frame was announced")
        if len(buffer) < start + length:
            return None
        self._buffer = buffer[start + length :]
        return bool(buffer[0] & 0x80), buffer[0] & 0x0F, buffer[start : start + length]

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        self.sock.close()


class HypervoltClient:
    """Authenticated, reconnectable control of one Hypervolt charger.

    `connect()` performs the (blocking) login and websocket handshakes; call
    it once at startup and again after any error from `poll()` or a command
    method. A caller that cannot wait runs its first half, `open_connection()`,
    on another thread and passes the result to `use_connection()` on its own:
    the first touches only the credentials and access token, everything else
    here only the connection in use and `state`. `poll()` is non-blocking and
    safe to call every cycle: it drains whatever has arrived and returns
    immediately, never waiting for new data.

    `on_credentials_changed` is called as soon as the refresh token rotates or
    the charger is found, on the thread that is connecting. The login service
    may not accept the old token again, so waiting for the rest of the connection
    to succeed first could lose the account. If it raises OSError the client
    carries on with the credentials it holds and calls again at the next attempt.
    """

    max_frames_per_poll = 200

    def __init__(
        self,
        credentials: HypervoltCredentials,
        *,
        timeout: float = 10.0,
        token_host: str = _TOKEN_HOST,
        token_port: int = 443,
        api_host: str = _API_HOST,
        api_port: int = 443,
        use_tls: bool = True,
        on_credentials_changed: Callable[[HypervoltCredentials], None] | None = None,
    ):
        self.credentials = credentials
        self.on_credentials_changed = on_credentials_changed
        self._saved = (credentials.refresh_token, credentials.charger_id)
        self.timeout = timeout
        self.token_host = token_host
        self.token_port = token_port
        self.api_host = api_host
        self.api_port = api_port
        self.use_tls = use_tls
        self.charger_id = credentials.charger_id
        self.state = HypervoltState()
        self._access_token: str | None = None
        self._access_token_expires_at = 0.0
        self._sync_ws: HypervoltWebSocket | None = None
        self._last_ping_at = 0.0
        # Whether the connection in use has delivered a reading yet. A reply to
        # the login does not count: the cloud may close straight after it.
        self.heard = False
        self.keepalive_ping_s = KEEPALIVE_PING_S
        self.silent_limit_s = SILENT_LIMIT_S

    def _http_connection(self, host: str, port: int) -> http.client.HTTPConnection:
        if self.use_tls:
            return http.client.HTTPSConnection(host, port, timeout=self.timeout)
        return http.client.HTTPConnection(host, port, timeout=self.timeout)

    # --- authentication -------------------------------------------------

    def _ensure_access_token(self) -> None:
        if self._access_token and time.monotonic() < self._access_token_expires_at - 30:
            return
        body = urllib.parse.urlencode(
            {
                "client_id": "home-assistant",
                "grant_type": "refresh_token",
                "refresh_token": self.credentials.refresh_token,
            }
        ).encode("ascii")
        response = self.token_request(body)
        # First, whatever is wrong with the rest: the old token may be spent.
        # OAuth lets a server leave this out, meaning the old one still stands.
        refresh_token = response.get("refresh_token")
        if isinstance(refresh_token, str) and refresh_token:
            self.credentials.refresh_token = refresh_token
            self._save_credentials()
        access_token = response.get("access_token")
        try:
            lifetime_s = float(response["expires_in"])
        except (KeyError, TypeError, ValueError):
            lifetime_s = None
        if not isinstance(access_token, str) or not access_token or lifetime_s is None:
            # The reply is not quoted: it holds the tokens.
            raise HypervoltAuthError(
                "Hypervolt's login service sent a reply without a usable token"
            )
        self._access_token = access_token
        self._access_token_expires_at = time.monotonic() + lifetime_s

    def _save_credentials(self) -> None:
        current = (self.credentials.refresh_token, self.credentials.charger_id)
        if self.on_credentials_changed is None or current == self._saved:
            return
        try:
            self.on_credentials_changed(self.credentials)
        except OSError:
            return
        self._saved = current

    def token_request(self, body: bytes) -> dict[str, Any]:
        """Ask the login service for tokens. Its replies are never quoted: the
        reason ends up in the stream and in the sign-in forms."""
        connection = self._http_connection(self.token_host, self.token_port)
        try:
            connection.request(
                "POST",
                _TOKEN_PATH,
                body=body,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": _USER_AGENT,
                },
            )
            response = connection.getresponse()
            payload = response.read()
            if response.status in (400, 401, 403):
                raise HypervoltAuthError(f"Hypervolt login was refused (HTTP {response.status})")
            if response.status != 200:
                raise HypervoltAuthError(
                    f"Hypervolt's login service answered HTTP {response.status}"
                )
            reply = json.loads(payload)
            if not isinstance(reply, dict):
                raise HypervoltAuthError("Hypervolt's login service sent an unexpected reply")
            return reply
        except HypervoltError:
            raise  # An OSError too, but it already says what went wrong.
        except (OSError, http.client.HTTPException) as exc:
            # HTTPException is a reply cut short or that is not HTTP at all.
            raise HypervoltAuthError(f"could not reach Hypervolt's login service: {exc}") from exc
        except ValueError as exc:
            raise HypervoltAuthError("Hypervolt's login service sent an unreadable reply") from exc
        finally:
            connection.close()

    def _discover_charger_id(self) -> str:
        connection = self._http_connection(self.api_host, self.api_port)
        try:
            connection.request(
                "GET",
                "/users/me?includes=chargers",
                headers={
                    "Authorization": f"Bearer {self._access_token}",
                    "User-Agent": _USER_AGENT,
                },
            )
            response = connection.getresponse()
            payload = response.read()
            if response.status != 200:
                raise HypervoltAuthError(
                    f"could not list Hypervolt chargers (HTTP {response.status})"
                )
            chargers = json.loads(payload).get("chargers", [])
            if not chargers:
                raise HypervoltAuthError("this Hypervolt account has no chargers")
            return str(chargers[0]["id"])
        except HypervoltError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise HypervoltAuthError(f"could not reach Hypervolt's API: {exc}") from exc
        except (ValueError, LookupError, TypeError, AttributeError) as exc:
            raise HypervoltAuthError(f"could not read the Hypervolt charger list: {exc}") from exc
        finally:
            connection.close()

    # --- connection lifecycle --------------------------------------------

    def discover_charger_id(self) -> str:
        """Look up the account's charger id, without opening a websocket.

        Used both by `connect()` (when no charger id is already known) and by
        hypervolt_login.py, which needs one to write into a fresh
        credentials file but has no reason to open a live connection yet.
        """
        self._ensure_access_token()
        charger_id = self._discover_charger_id()
        self.charger_id = charger_id
        self.credentials.charger_id = charger_id
        self._save_credentials()
        return charger_id

    def connect(self) -> None:
        self.use_connection(self.open_connection())

    def open_connection(self) -> HypervoltWebSocket:
        """Sign in and open the websocket, however long that takes."""
        self._save_credentials()  # Again, if the last attempt could not.
        self._ensure_access_token()
        if self.charger_id is None:
            self.discover_charger_id()
        self.credentials.charger_id = self.charger_id
        ws = self._open(f"/ws/charger/{self.charger_id}/sync")
        try:
            ws.login_id = self._send(
                ws, {"method": "login", "params": {"token": self._access_token, "version": 3}}
            )
            self._send(ws, {"method": "sync.snapshot"})
        except OSError as exc:
            ws.close()
            raise HypervoltProtocolError(f"Hypervolt websocket connection lost: {exc}") from exc
        return ws

    def use_connection(self, ws: HypervoltWebSocket) -> None:
        """Take over a connection from `open_connection()`, which never waits."""
        ws.sock.settimeout(ws.send_timeout_s)
        self._sync_ws = ws
        self.heard = False
        # The silence limit counts from here: the reply may have been waiting
        # for a caller that was busy.
        self._last_ping_at = ws.last_frame_monotonic = time.monotonic()
        self.state.connected = True
        self.state.charger_id = self.charger_id

    def _open(self, path: str) -> HypervoltWebSocket:
        # A socket error is the charger's cloud being unreachable, and must
        # say so: left bare, it read as the inverter being unreachable to the
        # poller, which reports every OSError as a Modbus connection failure.
        try:
            ws = HypervoltWebSocket(
                self.api_host, self.api_port, self.timeout, use_tls=self.use_tls
            )
        except OSError as exc:
            raise HypervoltProtocolError(f"could not reach Hypervolt's API: {exc}") from exc
        try:
            ws.handshake(path, {"Origin": "https://hypervolt.co.uk", "User-Agent": _USER_AGENT})
        except HypervoltError:
            # Already says what went wrong (a refused handshake, say); it is
            # an OSError too, so it must not be relabelled as unreachable.
            ws.close()
            raise
        except OSError as exc:
            ws.close()
            raise HypervoltProtocolError(f"could not reach Hypervolt's API: {exc}") from exc
        except Exception:
            ws.close()
            raise
        return ws

    def close(self) -> None:
        if self._sync_ws is not None:
            self._sync_ws.close()
        self._sync_ws = None
        self.state.connected = False

    def _lost(self) -> None:
        """Close a connection that failed on its own."""
        if not self.heard:
            # Closed without a reading after the login: perhaps it was the token.
            self._access_token = None
        self.close()

    # --- wire helpers -----------------------------------------------------

    @staticmethod
    def _send(ws: HypervoltWebSocket, message: dict[str, Any]) -> str:
        message_id = str(int(time.time() * 1_000_000))
        ws.send_text(json.dumps({"id": message_id, **message}))
        return message_id

    @staticmethod
    def _updates(message: Any) -> list[dict[str, Any]]:
        """Every field group a message carries, whichever envelope it uses.

        The same fields arrive in three shapes: a `result` list answering
        sync.snapshot, a server-initiated `params` push (a dict or a list of
        dicts) when the charger changes, and the session socket's flat objects
        with the fields at the top level. Reading only the first shape left a
        real charger's live current and charging flag at None, so the dashboard
        showed no charging rate and the controller saw a car that never
        charged.
        """
        if not isinstance(message, dict):
            return []
        groups: list[dict[str, Any]] = [message]
        for key in ("result", "params"):
            value = message.get(key)
            if isinstance(value, dict):
                groups.append(value)
            elif isinstance(value, list):
                groups.extend(item for item in value if isinstance(item, dict))
        return groups

    @staticmethod
    def _is_number(value: Any) -> bool:
        # Python's JSON reader accepts NaN and Infinity, which cannot be rounded.
        return isinstance(value, (int, float)) and math.isfinite(value)

    @staticmethod
    def _refuses_login(message: Any, login_id: str | None) -> bool:
        """The documented refusal, or an error in answer to the login itself. Any
        other error may concern something this client does not use."""
        if not isinstance(message, dict):
            return False
        result = message.get("result")
        if isinstance(result, dict) and result.get("authenticated") is False:
            return True
        return bool(message.get("error")) and login_id is not None and message.get("id") == login_id

    def _apply_message(self, text: str, login_id: str | None = None) -> None:
        try:
            message = json.loads(text)
        except (ValueError, RecursionError):
            return
        if self._refuses_login(message, login_id):
            raise HypervoltAuthError("Hypervolt refused the login")
        applied = False
        for update in self._updates(message):
            # A malformed value is ignored rather than stored, so a vendor
            # change cannot put a string where the controller does arithmetic.
            if self._is_number(update.get("max_current")):
                self.state.max_current_ma = round(update["max_current"])
                applied = True
            if isinstance(update.get("charging"), bool):
                self.state.charging = update["charging"]
                applied = True
            if self._is_number(update.get("true_milli_amps")):
                self.state.true_milli_amps = max(0, round(update["true_milli_amps"]))
                applied = True
            if self._is_number(update.get("watt_hours")):
                self.state.watt_hours = max(0, round(update["watt_hours"]))
                applied = True
        if applied:
            self.heard = True
            self.state.updated_monotonic = time.monotonic()

    def poll(self) -> HypervoltState:
        """Drain whatever has arrived and return the state.

        Never blocks: it reads only frames that are already pending. Live
        charging state and current draw arrive here too, as `get.session`
        pushes; Hypervolt retired the separate session socket that used to
        carry them. Raises HypervoltProtocolError once the socket has gone
        quiet for `silent_limit_s`, and HypervoltAuthError when the login was
        refused, so the caller reconnects.
        """
        ws = self._sync_ws
        if ws is None:
            raise HypervoltError("poll() called before connect()")
        try:
            # A bound, so that a flood cannot hold the caller. It counts frames,
            # not messages: pings and pongs are read past inside poll_recv().
            last_frame = ws.frames_received + self.max_frames_per_poll
            while ws.frames_received < last_frame:
                text = ws.poll_recv(last_frame)
                if ws.frames_received:
                    self.state.last_frame_monotonic = ws.last_frame_monotonic
                if text is None:
                    break
                self._apply_message(text, ws.login_id)
        except HypervoltAuthError:
            # As when it closes instead: a fresh token, after a wait.
            self.heard = False
            self._lost()
            raise
        except HypervoltProtocolError:
            self._lost()
            raise
        now = time.monotonic()
        silent_s = now - ws.last_frame_monotonic
        if silent_s > self.silent_limit_s:
            self._lost()
            raise HypervoltProtocolError(
                f"Hypervolt sent nothing for {silent_s:.0f} s; reconnecting"
            )
        if now - self._last_ping_at >= self.keepalive_ping_s:
            self._last_ping_at = now
            try:
                ws.ping()
            except OSError as exc:
                self._lost()
                raise HypervoltProtocolError(f"Hypervolt websocket connection lost: {exc}") from exc
        return self.state

    # --- control ------------------------------------------------------------

    def set_max_current_ma(self, milliamps: int) -> None:
        """Request a new maximum charging current. Fire-and-forget: the
        confirmed value only appears in `state.max_current_ma` once the
        server pushes it back, which `poll()` picks up."""
        if self._sync_ws is None:
            raise HypervoltError("set_max_current_ma() called before connect()")
        clamped = min(_MAX_CURRENT_MA, max(_MIN_CURRENT_MA, round(milliamps)))
        try:
            self._send(self._sync_ws, {"method": "sync.apply", "params": {"max_current": clamped}})
        except OSError as exc:
            self.close()
            raise HypervoltError(f"could not send the Hypervolt current command: {exc}") from exc

    def set_charging_enabled(self, enabled: bool) -> None:
        """Pause (`enabled=False`) or resume a charging session.

        Not used by the automatic voltage-priority controller, which trims
        current down to its configured floor instead of stopping a session —
        see docs/hypervolt-integration.md for why. Exposed for manual/CLI use.
        """
        if self._sync_ws is None:
            raise HypervoltError("set_charging_enabled() called before connect()")
        try:
            self._send(self._sync_ws, {"method": "sync.apply", "params": {"release": not enabled}})
        except OSError as exc:
            self.close()
            raise HypervoltError(f"could not send the Hypervolt charging command: {exc}") from exc
