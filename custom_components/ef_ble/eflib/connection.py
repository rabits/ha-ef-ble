import asyncio
import contextlib
import functools
import hashlib
import logging
import struct
import sys
import time
import traceback
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Coroutine, MutableSequence
from dataclasses import dataclass
from enum import StrEnum, auto
from functools import cached_property
from typing import Any, Concatenate, Literal, Self

import ecdsa
from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    MAX_CONNECT_ATTEMPTS,
    BleakNotFoundError,
    close_stale_connections_by_address,
    establish_connection,
)

from . import keydata
from .early_att import answer_early_mtu_request
from .encryption import EncryptionStrategy, Type1Encryption, Type7Encryption
from .exceptions import (
    AuthErrors,
    ConnectionTimeout,
    FailedToAuthenticate,
    MaxConnectionAttemptsReached,
    MaxReconnectAttemptsReached,
    NotConnectedError,
    PacketParseError,
    UnsupportedBluetoothProtocol,
)
from .frame_assembler import (
    EncPacketAssembler,
    FrameAssembler,
    PassthroughAssembler,
    RawHeaderAssembler,
    SimplePacketAssembler,
)
from .listeners import ListenerGroup, ListenerRegistry
from .logging_util import ConnectionLogger, LogOptions, caller_chain
from .packet import InvalidPacket, Packet
from .props.utils import classproperty

MAX_RECONNECT_ATTEMPTS = 2
MAX_CONNECTION_ATTEMPTS = 10

# `BleakClient.disconnect()` can block until the connect timeout (default 20s) when a
# write-with-response is still pending on the transport after a mid-auth BLE drop
# (notably through an ESPHome proxy). Left unbounded it stalls `async_unload_entry`
# long enough for HA to mark the entry `FAILED_UNLOAD`, so cap every disconnect.
DISCONNECT_TIMEOUT = 5.0
# Waited before DISCONNECT_TIMEOUT rather than inside it, so a teardown costs the sum
PUMP_STOP_TIMEOUT = 1.0


_BT_PROTOCOL_UUIDS = {
    "rfcomm": {
        "notify": "00000003-0000-1000-8000-00805f9b34fb",
        "write": "00000002-0000-1000-8000-00805f9b34fb",
    },
    "nordic_uart": {
        "notify": "6e400003-b5a3-f393-e0a9-e50e24dcca9e",
        "write": "6e400002-b5a3-f393-e0a9-e50e24dcca9e",
    },
}


def _state_in(states: "Collection[ConnectionState | str]"):
    return cached_property(lambda self: self in states)


def _combine_state(
    prop: cached_property[bool], states: "Collection[ConnectionState | str]"
):
    return cached_property(lambda self: prop.__get__(self) or self in states)


class ConnectionState(StrEnum):
    NOT_CONNECTED = auto()

    CREATED = auto()
    ESTABLISHING_CONNECTION = auto()
    CONNECTED = auto()
    PUBLIC_KEY_EXCHANGE = auto()
    PUBLIC_KEY_RECEIVED = auto()
    REQUESTING_SESSION_KEY = auto()
    SESSION_KEY_RECEIVED = auto()
    REQUESTING_AUTH_STATUS = auto()
    AUTH_STATUS_RECEIVED = auto()
    AUTHENTICATING = auto()
    AUTHENTICATED = auto()

    ERROR_TIMEOUT = auto()
    ERROR_NOT_FOUND = auto()
    ERROR_BLEAK = auto()
    ERROR_PACKET_PARSE = auto()
    ERROR_SEND_REQUEST = auto()
    ERROR_UNKNOWN = auto()
    ERROR_AUTH_FAILED = auto()
    ERROR_TOO_MANY_ERRORS = auto()

    RECONNECTING = auto()
    ERROR_MAX_RECONNECT_ATTEMPTS_REACHED = auto()

    DISCONNECTING = auto()
    DISCONNECTED = auto()

    # helper state descriptor flags
    connection_error = _state_in(
        [
            ERROR_TIMEOUT,
            ERROR_NOT_FOUND,
            ERROR_BLEAK,
        ]
    )

    is_error = _combine_state(
        connection_error,
        [
            ERROR_MAX_RECONNECT_ATTEMPTS_REACHED,
            ERROR_AUTH_FAILED,
            ERROR_TOO_MANY_ERRORS,
            ERROR_UNKNOWN,
        ],
    )
    received_session_key = _state_in(
        [
            SESSION_KEY_RECEIVED,
            REQUESTING_AUTH_STATUS,
            AUTH_STATUS_RECEIVED,
            AUTHENTICATING,
            AUTHENTICATED,
        ]
    )

    is_connected = _state_in(
        [
            CONNECTED,
            PUBLIC_KEY_EXCHANGE,
            PUBLIC_KEY_RECEIVED,
            REQUESTING_SESSION_KEY,
            SESSION_KEY_RECEIVED,
            REQUESTING_AUTH_STATUS,
            AUTH_STATUS_RECEIVED,
            AUTHENTICATING,
        ]
    )

    is_connecting = _combine_state(
        is_connected,
        [ESTABLISHING_CONNECTION, RECONNECTING],
    )
    authenticated = _state_in([AUTHENTICATED])
    is_terminal = _combine_state(
        is_error,
        [
            AUTHENTICATED,
            DISCONNECTED,
            NOT_CONNECTED,
        ],
    )

    @classproperty
    @functools.cache
    def step_order(self):
        return [
            ConnectionState.CONNECTED,
            ConnectionState.PUBLIC_KEY_EXCHANGE,
            ConnectionState.PUBLIC_KEY_RECEIVED,
            ConnectionState.REQUESTING_SESSION_KEY,
            ConnectionState.SESSION_KEY_RECEIVED,
            ConnectionState.REQUESTING_AUTH_STATUS,
            ConnectionState.AUTH_STATUS_RECEIVED,
            ConnectionState.AUTHENTICATING,
            ConnectionState.AUTHENTICATED,
        ]

    @cached_property
    def step_index(self):
        if self in self.step_order:
            return self.step_order.index(self)
        return None


type DisconnectListener = Callable[[Exception | type[Exception] | None], None]
type ConnectionStateListener = Callable[[ConnectionState], None]
type PacketReceivedListener = Callable[[bytes], None]
type PacketParsedListener = Callable[[Packet], None]
type DataReceivedListener = Callable[[bytes, ConnectionState], None]
type DataSendListener = Callable[[bytes], None]
type SessionKeyDerivedListener = Callable[[bytes, bytes], None]


class _ConnectionListeners(ListenerRegistry):
    on_packet_received: ListenerGroup[PacketReceivedListener]
    on_disconnect: ListenerGroup[DisconnectListener]
    on_connection_state_change: ListenerGroup[ConnectionStateListener]
    on_packet_parsed: ListenerGroup[PacketParsedListener]
    on_data_received: ListenerGroup[DataReceivedListener]
    on_data_send: ListenerGroup[DataSendListener]
    on_session_key_derived: ListenerGroup[SessionKeyDerivedListener]


class Connection:
    """Manages client creation, authentication and sends the packets to parse back"""

    @dataclass
    class Options:
        """Connection options configurable from HA."""

        timeout: int = 20
        bluez_start_notify: bool = False

    _listeners = _ConnectionListeners.create()

    # Consecutive undecodable frames tolerated before the session is treated as lost.
    # A handful can follow a reconnect while stale notifications drain; a stream of them
    # means the key no longer matches.
    _UNDECRYPTABLE_FRAME_LIMIT = 10

    def __init__(
        self,
        ble_dev: BLEDevice,
        dev_sn: str,
        user_id: str,
        data_parse: Callable[[Packet], Awaitable[bool]],
        packet_parse: Callable[[bytes], Awaitable[Packet]],
        packet_version: int = 0x03,
        encrypt_type: int = 7,
        auth_header_dst: int = 0x35,
        auth_token_lowercase: bool = False,
    ) -> None:
        self._ble_dev = ble_dev
        self._address = ble_dev.address
        self._dev_sn = dev_sn
        self._user_id = user_id

        self._data_parse = data_parse
        self._packet_parse = packet_parse
        self._packet_version = packet_version
        self._encrypt_type = encrypt_type
        self._encryption: EncryptionStrategy | None = None
        self._initial_session_key: bytes = b""
        self._frame_assembler: FrameAssembler | None = None
        self._options = Connection.Options()

        self._errors = 0
        self._undecryptable_frames = 0
        self._last_errors = deque(maxlen=10)
        self._disconnect_log: deque[dict[str, Any]] = deque(maxlen=10)
        self._client: BleakClient | None = None
        self._disconnect_task: asyncio.Task[None] | None = None
        self._connected = asyncio.Event()
        self._disconnected = asyncio.Event()
        self._retry_on_disconnect = False
        self._retry_on_disconnect_delay = 10
        self._auth_header_dst = auth_header_dst
        self._auth_token_lowercase = auth_token_lowercase

        self._tasks: set[asyncio.Task] = set()
        self._call_later_handles: dict[str, asyncio.TimerHandle] = {}
        self._auth_task: asyncio.Task | None = None
        self._inbox: asyncio.Queue[bytes | None] | None = None
        self._data_pump: asyncio.Task | None = None
        self._stage_reading = False

        self._logger = ConnectionLogger(self)
        self._state_changed = asyncio.Event()

        self._state_exception: Exception | type[Exception] | None = None
        self._last_exception: Exception | type[Exception] | None = None
        self._reconnect_task: asyncio.Task | None = None
        self._connection_attempt: int = 0
        self._reconnect_attempt: int = 0
        self._reconnect = True

        self._connection_state: ConnectionState = None  # pyright: ignore[reportAttributeAccessIssue]
        self._state_reason: str | None = None
        self._set_state(ConnectionState.CREATED)

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    def ble_dev(self) -> BLEDevice:
        return self._ble_dev

    def update_ble_device(self, ble_dev: BLEDevice):
        self._ble_dev = ble_dev

    def with_logging_options(self, options: LogOptions) -> Self:
        self._logger.set_options(options)
        return self

    def with_disabled_reconnect(self, is_disabled: bool = True) -> Self:
        self._reconnect = not is_disabled
        return self

    def with_options(self, options: "Connection.Options") -> Self:
        """Set connection options."""
        self._options = options
        return self

    @staticmethod
    def _auth_stage[**P, R](state: ConnectionState):
        """Enter `state` before running the decorated auth stage method"""

        def decorator(
            fn: "Callable[Concatenate[Self, P], Awaitable[R]]",
        ) -> "Callable[Concatenate[Self, P], Awaitable[R]]":
            @functools.wraps(fn)
            async def wrapper(self: "Self", *args: P.args, **kwargs: P.kwargs) -> R:
                self._set_state(state)
                return await fn(self, *args, **kwargs)

            return wrapper

        return decorator

    @property
    def disconnect_log(self) -> list[dict[str, Any]]:
        """Recent BLE client disconnect outcomes, for diagnostics"""
        return list(self._disconnect_log)

    def _add_listener(self, collection: MutableSequence[Callable], listener: Callable):
        collection.append(listener)

        def _unlisten():
            collection.remove(value=listener)

        return _unlisten

    def on_disconnect(self, listener: DisconnectListener):
        """
        Add disconnect listener

        Parameters
        ----------
        listener
            Listener that will be called on disconnect that receives exception as a
            param if one occured before device disconnected

        Return
        -------
        Function to remove this listener
        """
        return self._listeners.on_disconnect.add(listener)

    def on_state_change(self, listener: ConnectionStateListener):
        return self._listeners.on_connection_state_change.add(listener)

    def on_packet_data_received(self, listener: PacketReceivedListener):
        return self._listeners.on_packet_received.add(listener)

    def on_packet_parsed(self, listener: PacketParsedListener):
        return self._listeners.on_packet_parsed.add(listener)

    def on_data_received(self, listener: DataReceivedListener):
        return self._listeners.on_data_received.add(listener)

    def on_data_send(self, listener: DataSendListener):
        return self._listeners.on_data_send.add(listener)

    def on_session_key_derived(self, listener: SessionKeyDerivedListener):
        return self._listeners.on_session_key_derived.add(listener)

    def _notify_disconnect(self, exception: Exception | type[Exception] | None = None):
        if exception is None:
            exception = self._last_exception

        self._listeners.on_disconnect(exception)

    async def connect(
        self,
        max_attempts: int | None = None,
    ):
        # `_reconnect` sets RECONNECTING before calling in, and that counts as
        # connecting, so it has to be let through.
        if self._state.is_connecting and self._state != ConnectionState.RECONNECTING:
            return

        max_attempts = (
            max_attempts if max_attempts is not None else MAX_CONNECT_ATTEMPTS
        )

        self._connection_attempt += 1
        if max_attempts != 0 and self._connection_attempt > max_attempts:
            self._connection_attempt = 0
            err = MaxConnectionAttemptsReached(
                last_error=self._last_exception,
                attempts=MAX_CONNECTION_ATTEMPTS,
            )
            self._set_state(ConnectionState.ERROR_MAX_RECONNECT_ATTEMPTS_REACHED, err)
            self._notify_disconnect(self._last_exception)
            raise err

        self._connected.clear()
        self._disconnected.clear()

        error = None
        try:
            if self.is_connected:
                self._logger.warning("Device is already connected")
                return

            self._set_state(ConnectionState.ESTABLISHING_CONNECTION)
            await self._disconnect_client()
            self._logger.info("Connecting to device")
            # Clear any ghost connection BlueZ is still holding for this device (e.g.
            # left over from a bad disconnect); otherwise new connection attempts can be
            # refused until the adapter is reset.
            await close_stale_connections_by_address(self.ble_dev().address)
            # max_attempts=0 means unlimited at Connection level, but
            # establish_connection needs a real retry count for BLE-level attempts (e.g.
            # when adapter slots are contested).
            ble_attempts = max_attempts if max_attempts != 0 else MAX_CONNECT_ATTEMPTS
            # The kernel can drop the MTU request a device sends as the link comes up,
            # and a device left without an answer may never send a notification
            async with answer_early_mtu_request(self._address, self._logger):
                self._client = await establish_connection(
                    BleakClient,
                    self.ble_dev(),
                    self._ble_dev.name or self._address,
                    disconnected_callback=self.disconnected,
                    ble_device_callback=self.ble_dev,
                    max_attempts=ble_attempts,
                    timeout=self._options.timeout,
                )
            self._validate_characteristics()
        except UnsupportedBluetoothProtocol as e:
            error = e
            if not e.available_characteristics:
                # An empty service table is a host-side GATT cache glitch, not the
                # device genuinely lacking the protocol - wipe the cache so the
                # reconnect re-discovers services instead of failing the same way.
                await self._clear_gatt_cache()
            self._set_state(ConnectionState.ERROR_BLEAK, e)
        except TimeoutError as e:
            error = e
            self._set_state(
                ConnectionState.ERROR_TIMEOUT,
                ConnectionTimeout().with_traceback(e.__traceback__),
            )
        except BleakNotFoundError as e:
            error = e
            self._set_state(ConnectionState.ERROR_NOT_FOUND, e)
        except BleakError as e:
            error = e
            self._set_state(ConnectionState.ERROR_BLEAK, e)

        if error is not None:
            await self._disconnect_client()

            self._logger.error("Failed to connect to the device: %s", error)
            self._last_errors.append(f"Failed to connect to the device: {error}")
            self.disconnected()
            return

        self._set_state(ConnectionState.CONNECTED)
        self._logger.info("Connected")
        self._errors = 0
        self._retry_on_disconnect = self._reconnect

        self._logger.info("Init completed, starting auth routine...")

        # Not inside the auth task: a device can answer while that task is still queued.
        self._reset_assemblers()

        await self._stop_data_pump()
        self._inbox = asyncio.Queue()

        try:
            await self._start_notify(self._on_notification)
        except Exception as e:  # noqa: BLE001 - any subscribe failure is fatal here
            # BlueZ can raise synchronously from start_notify (e.g. "Remote peer
            # disconnected") without bleak firing its disconnected callback, so drive
            # the reconnect ourselves.
            self._logger.warning(
                "Failed to subscribe to notifications (%s); reconnecting", e
            )
            await self._disconnect_client()
            self.disconnected()
            return

        if self._auth_task is not None and not self._auth_task.done():
            self._auth_task.cancel()
        self._auth_task = self._add_task(self._run_auth())

    def disconnected(self, client: BleakClient | None = None) -> None:
        # Ignore callbacks from old clients or retries still owned by the connector.
        if client is not None and client is not self._client:
            return

        # Traces the trigger: an unsolicited bleak drop shows bleak/asyncio frames here,
        # whereas a drop we requested shows our own `disconnect` chain.
        trigger = caller_chain()
        self._logger.warning("Disconnected from device (%s)", trigger)

        # NOTE(gnox): don't trigger disconnect/reconnect logic while
        # establish_connection is still retrying internally (bleak_retry_connector
        # manages its own retries and will raise on final failure)
        if self._state is ConnectionState.ESTABLISHING_CONNECTION:
            return

        # A dropped BLE link can still own an open D-Bus socket.
        self._start_client_disconnect()
        self._client = None

        if (inbox := self._inbox) is not None:
            # Woken rather than cancelled, see `_stop_data_pump`
            self._inbox = None
            inbox.put_nowait(None)

        # Auth can't proceed without the link; any new attempt starts its own run
        if self._auth_task is not None and not self._auth_task.done():
            self._auth_task.cancel()

        if not self._retry_on_disconnect:
            if self._reconnect_task:
                self._reconnect_task.cancel()

            self._connected.set()
            self._disconnected.set()
            if self._state is not ConnectionState.DISCONNECTING:
                self._notify_disconnect()
            self._set_state(ConnectionState.DISCONNECTED, reason=trigger)
            return

        if self._reconnect_task is not None:
            return

        loop = asyncio.get_running_loop()
        self._reconnect_task = self._add_task(self.reconnect(), loop)

        def _reconnect_done(task: asyncio.Task[None]):
            self._reconnect_task = None
            with contextlib.suppress(asyncio.CancelledError):
                if exc := task.exception():
                    raise exc

        self._reconnect_task.add_done_callback(_reconnect_done)

    async def reconnect(self) -> None:
        # Wait before reconnect
        if self._reconnect_attempt == 0:
            self._retry_on_disconnect_delay = 10

        self._reconnect_attempt += 1
        if self._reconnect_attempt > MAX_RECONNECT_ATTEMPTS:
            self._logger.error(
                "Could not reconnect after %d attempts", MAX_RECONNECT_ATTEMPTS
            )
            self._set_state(
                ConnectionState.ERROR_MAX_RECONNECT_ATTEMPTS_REACHED,
                MaxReconnectAttemptsReached(
                    attempts=MAX_RECONNECT_ATTEMPTS,
                    last_error=self._last_exception,
                ),
            )
            self._notify_disconnect(self._last_exception)

            self._reconnect_attempt = 0
            return

        self._logger.warning(
            "Reconnecting to the device in %d seconds, attempt: %d/%d...",
            self._retry_on_disconnect_delay,
            self._reconnect_attempt,
            MAX_RECONNECT_ATTEMPTS,
        )
        await asyncio.sleep(self._retry_on_disconnect_delay)
        if not self._retry_on_disconnect:
            self._logger.warning("Reconnect is aborted")
            return

        self._retry_on_disconnect_delay += 10
        self._set_state(ConnectionState.RECONNECTING)
        await self.connect()

    async def disconnect(self, reason: str | None = None) -> None:
        self._logger.info("Disconnecting from device (%s)", reason or "no reason given")
        self._retry_on_disconnect = False

        self._reconnect_attempt = 0
        await self._stop_data_pump()
        self._cancel_tasks()

        if self._client is not None:
            self._set_state(ConnectionState.DISCONNECTING, reason=reason)
        await self._disconnect_client()

        if self._state == ConnectionState.DISCONNECTING:
            self._set_state(ConnectionState.DISCONNECTED, reason=reason)

    def _start_client_disconnect(self) -> asyncio.Task[None] | None:
        if self._client is not None and (
            self._disconnect_task is None or self._disconnect_task.done()
        ):
            # Keep cleanup outside `_tasks`: unload cancels that set before waiting.
            self._disconnect_task = asyncio.create_task(
                self._close_client(self._client, caller_chain())
            )
        return self._disconnect_task

    async def _disconnect_client(self) -> None:
        if (task := self._start_client_disconnect()) is not None:
            # The BLE callback can cancel the auth task awaiting this cleanup.
            await asyncio.shield(task)

    async def _close_client(self, client: BleakClient, trigger: str) -> None:
        self._logger.debug("Disconnecting BLE client (%s)", trigger)
        outcome = "ok"
        try:
            async with asyncio.timeout(DISCONNECT_TIMEOUT):
                await client.disconnect()
        except (EOFError, BleakError) as e:
            outcome = f"already_down: {e}"
            self._logger.warning("Disconnect failed (already down): %s", e)
        except TimeoutError:
            outcome = "timeout"
            self._logger.warning(
                "BleakClient.disconnect() did not return within %ss (%s); continuing "
                "with local cleanup (write-with-response likely still pending after a "
                "mid-auth BLE drop)",
                DISCONNECT_TIMEOUT,
                trigger,
            )
        except (OSError, RuntimeError) as e:
            outcome = f"transport_broken: {e}"
            self._logger.warning(
                "BleakClient.disconnect() raised %s (%s); the BLE transport is broken, "
                "continuing with local cleanup",
                type(e).__name__,
                trigger,
            )
        finally:
            self._close_bluez_transport(client)
            if self._client is client:
                self._client = None
        self._disconnect_log.append(
            {"time": time.time(), "trigger": trigger, "outcome": outcome}
        )

    @staticmethod
    def _close_bluez_transport(client: BleakClient) -> None:
        if sys.platform != "linux":
            return

        from bleak.backends.bluezdbus.client import (  # noqa: PLC0415 - Linux only
            BleakClientBlueZDBus,
        )

        backend = client._backend
        if not isinstance(backend, BleakClientBlueZDBus) or backend._bus is None:
            return

        # Bleak 3.0.2 skips bus cleanup when disconnect raises or is cancelled.
        # No public force-close API exists; retire only this client's BlueZ resources.
        backend._is_connected = False
        if backend._disconnect_monitor_event is not None:
            backend._disconnect_monitor_event.set()
            backend._disconnect_monitor_event = None
        backend._cleanup_all()
        backend._bus.disconnect()
        backend._bus = None
        if backend._disconnected_callback is not None:
            backend._disconnected_callback()

    async def wait_connected(self, timeout: int = 20):
        """Will release when connection is happened and authenticated"""
        last_state = self._state
        if self.is_connected:
            return

        try:
            await asyncio.wait_for(self._connected.wait(), timeout=timeout)
        except TimeoutError as e:
            last_state = self._state
            self._set_state(ConnectionState.ERROR_TIMEOUT, e)

        if self._state is not ConnectionState.AUTHENTICATED:
            self._set_state(
                self._state,
                FailedToAuthenticate(
                    f"Could not connect to device, state: {last_state}"
                ),
            )

    async def wait_until_authenticated_or_error(
        self, raise_on_error: bool = False, return_exc: bool = False
    ):
        while not self._state.is_terminal:
            await self._state_changed.wait()

            if (
                self._state is ConnectionState.ERROR_MAX_RECONNECT_ATTEMPTS_REACHED
                and raise_on_error
            ):
                assert isinstance(self._state_exception, MaxReconnectAttemptsReached)
                raise (
                    self._state_exception.last_error
                    if self._state_exception.last_error is not None
                    else self._state_exception
                )

        if self._state_exception is not None and raise_on_error:
            raise self._state_exception

        if self._state is ConnectionState.DISCONNECTED:
            if return_exc:
                return self._last_state, self._state_exception
            return self._last_state

        if return_exc:
            return self._state, self._state_exception
        return self._state

    async def observe_connection(self):
        while True:
            yield self._state
            await self._state_changed.wait()

    async def wait_disconnected(self):
        """Will release when client got disconnected from the device"""
        if not self.is_connected:
            return

        await self._disconnected.wait()

    async def _run_auth(self) -> None:
        """Drive the whole authentication procedure for this connection"""
        client = self._client
        try:
            match self._encrypt_type:
                case 0:
                    await self._type_0_session()
                case 1:
                    await self._type_1_session()
                case _:
                    await self._init_ble_session_key()

            # What confirms the link is the auth reply, or the first data packet
            self._start_data_pump()

            await self._auto_authentication()
            await self._wait_authenticated()
        except TimeoutError as e:
            await self._auth_failed(ConnectionState.ERROR_TIMEOUT, e, client)
        except Exception as e:  # noqa: BLE001 - any auth stage failure ends the session
            await self._auth_failed(ConnectionState.ERROR_AUTH_FAILED, e, client)

    async def _wait_authenticated(self) -> None:
        # The reply is confirmed by the data handler, so nothing else bounds this stage.
        async with asyncio.timeout(self._options.timeout):
            while not self._state.authenticated:
                if self._state.is_error:
                    return
                await self._state_changed.wait()

    async def _auth_failed(
        self, state: ConnectionState, exc: Exception, client: BleakClient | None
    ) -> None:
        if self._client is not client or not self.is_connected:
            self._logger.warning(
                "Auth stage failed after its link was gone (%r); "
                "leaving the current connection alone",
                exc,
            )
            await self.add_error(exc)
            return

        self._set_state(state, exc)
        await self._disconnect_client()

    async def _type_0_session(self):
        self._use_encryption(None)

        await self.send_auth_status_packet()

    async def _type_1_session(self):
        session_key = hashlib.md5(self._dev_sn.encode()).digest()
        iv = hashlib.md5(self._dev_sn[::-1].encode()).digest()
        self._use_encryption(Type1Encryption(session_key, iv))

        await self.send_auth_status_packet()

    async def _init_ble_session_key(self):
        """Establish the encrypted session"""
        await self._ecdh_key_exchange()
        await self._get_key_info_req()
        await self._get_auth_status()

    @_auth_stage(ConnectionState.PUBLIC_KEY_EXCHANGE)
    async def _ecdh_key_exchange(self):
        self._logger.log_filtered(
            LogOptions.CONNECTION_DEBUG, "initBleSessionKey: Pub key exchange"
        )
        self._private_key = ecdsa.SigningKey.generate(curve=ecdsa.SECP160r1)
        self._public_key: ecdsa.VerifyingKey = self._private_key.get_verifying_key()  # pyright: ignore[reportAttributeAccessIssue]

        async with self._expecting_response():
            # Payload contains some weird prefix and generated public key
            await self.send_request(
                SimplePacketAssembler.encode(b"\x01\x00" + self._public_key.to_string())
            )
            data = await self._read_simple_reply(0x01, min_length=43)
        self._set_state(ConnectionState.PUBLIC_KEY_RECEIVED)

        # status = data[1]
        ecdh_type_size = _get_ecdh_type_size(data[2])
        if len(data) < ecdh_type_size + 3:
            raise PacketParseError(
                f"Pub key data is {len(data)} bytes, need {ecdh_type_size + 3}: "
                + data.hex()
            )
        self._dev_pub_key = ecdsa.VerifyingKey.from_string(
            data[3 : ecdh_type_size + 3], curve=ecdsa.SECP160r1
        )

        # Generating shared key from our private key and received device public key
        # NOTE: The device will do the same with it's private key and our public key to
        # generate the # same shared key value and use it to encrypt/decrypt using
        # symmetric encryption algorithm
        shared_key = ecdsa.ECDH(
            ecdsa.SECP160r1, self._private_key, self._dev_pub_key
        ).generate_sharedsecret_bytes()
        # Set Initialization Vector from digest of the original shared key
        iv = hashlib.md5(shared_key).digest()

        self._use_encryption(Type7Encryption(shared_key[:16], iv))

    @_auth_stage(ConnectionState.REQUESTING_SESSION_KEY)
    async def _get_key_info_req(self):
        self._logger.log_filtered(
            LogOptions.CONNECTION_DEBUG, "getKeyInfoReq: Receiving session key"
        )
        async with self._expecting_response():
            # Command to get key info to make the shared key
            await self.send_request(SimplePacketAssembler.encode(b"\x02"))
            encrypted_data = await self._read_simple_reply(0x02, min_length=33)

        assert self._encryption is not None

        # Skipping the first byte - type of the payload (0x02)
        data = await self._encryption.decrypt(encrypted_data[1:])

        # Parse the data that contains sRand (first 16 bytes) & seed (last 2 bytes)
        session_key = await self._gen_session_key(data[16:18], data[:16])
        self._initial_session_key = self._encryption.session_key
        self._use_encryption(Type7Encryption(session_key, self._encryption.iv))
        # The state is what opens the decode gate, so flipping it before the key exists
        # feeds bytes queued in between to the assembler as the head of its stream
        self._set_state(ConnectionState.SESSION_KEY_RECEIVED)

    @_auth_stage(ConnectionState.REQUESTING_AUTH_STATUS)
    async def _get_auth_status(self):
        self._logger.log_filtered(
            LogOptions.CONNECTION_DEBUG, "getAuthStatus: Receiving auth status"
        )
        async with self._expecting_response():
            await self.send_auth_status_packet()
            packets = await self._read_auth_status_reply()
        self._set_state(ConnectionState.AUTH_STATUS_RECEIVED)

        self._logger.log_filtered(
            LogOptions.CONNECTION_DEBUG,
            "getAuthStatus: data: %r",
            packets[0].payload,
        )

    def _build_auth_payload(self, lowercase: bool) -> bytes:
        # Building payload for auth
        md5_data = hashlib.md5((self._user_id + self._dev_sn).encode("ASCII")).digest()
        # Most devices require uppercase hexadecimal; some firmware wants lowercase.
        hex_format = "02x" if lowercase else "02X"
        return ("".join(format(c, hex_format) for c in md5_data)).encode("ASCII")

    async def _send_auth_token(self, lowercase: bool) -> None:
        # Forming packet - use detected protocol version (V2 or V3)
        packet = Packet(
            0x21,
            self._auth_header_dst,
            0x35,
            0x86,
            self._build_auth_payload(lowercase),
            0x01,
            0x01,
            self._packet_version,
        )

        # The auth reply (and everything after) arrives through `_on_notification`
        await self.send_packet(packet)

    @_auth_stage(ConnectionState.AUTHENTICATING)
    async def _auto_authentication(self):
        self._logger.info(
            "autoAuthentication: Sending secretKey consists of user id and device "
            "serial number",
        )
        # Some firmware (RAPID Pro one-machine-one-secret) expects the opposite hex
        # case of the MD5 token; `_check_auth` retries once on WrongKey.
        self._auth_case_retried = False
        await self._send_auth_token(self._auth_token_lowercase)

    async def _check_auth(self, packet: Packet):
        exc = AuthErrors.from_payload(packet.payload)
        if not exc:
            return
        # WrongKey (0x06) can mean the firmware wants the opposite hex case of the
        # MD5 token (seen on RAPID Pro one-machine-one-secret firmware). Retry once
        # with the other case before giving up.
        if packet.payload[:1] == b"\x06" and not getattr(
            self, "_auth_case_retried", True
        ):
            self._auth_case_retried = True
            self._logger.info(
                "Auth rejected with WrongKey; retrying with opposite token hex case"
            )
            await self._send_auth_token(not self._auth_token_lowercase)
            return
        exc = exc(f"Authentication failed with response: {packet.payload.hex()}")

        self._logger.error("Authentication failed, packet: %s", packet, exc_info=exc)
        self._set_state(ConnectionState.ERROR_AUTH_FAILED, exc)

        await self._disconnect_client()
        raise exc

    async def send_auth_status_packet(self):
        """Send the auth status packet used for initial auth wake-up."""
        pkt = Packet(
            0x21,
            self._auth_header_dst,
            0x35,
            0x89,
            b"",
            0x01,
            0x01,
            self._packet_version,
        )
        await self.send_packet(pkt)

    def _validate_characteristics(self) -> None:
        """Resolve both GATT characteristics against the freshly connected client"""
        self._get_characteristics("notify")
        self._get_characteristics("write")

    async def _clear_gatt_cache(self) -> None:
        # BlueZ can report `ServicesResolved` against an empty or stale cache (typically
        # right after a bluetoothd restart or host update); without wiping it every
        # reconnect keeps resolving the same broken service table. `clear_cache` is the
        # `bleak_retry_connector.BleakClientWithServiceCache` interface, duck-typed via
        # `getattr` because not every client implements it (plain `BleakClient` doesn't)
        clear_cache = getattr(self._client, "clear_cache", None)
        if clear_cache is None:
            return
        self._logger.warning("Clearing GATT cache to force service re-discovery")
        try:
            await clear_cache()
        except BleakError as e:
            self._logger.warning("Failed to clear GATT cache: %s", e)

    async def _gen_session_key(self, seed: bytes, srand: bytes):
        """Implements the necessary part of the logic, rest is skipped"""
        data_num = [0, 0, 0, 0]

        # Using seed and predefined key to get first 2 numbers
        pos = seed[0] * 0x10 + ((seed[1] - 1) & 0xFF) * 0x100
        data_num[0] = struct.unpack("<Q", keydata.get8bytes(pos))[0]
        pos += 8
        data_num[1] = struct.unpack("<Q", keydata.get8bytes(pos))[0]

        # Getting the last 2 numbers from srand
        srand_len = len(srand)
        # lower_srand_len = srand_len & 0xFFFFFFFF
        if srand_len < 0x20:
            srand_len = 0
        else:
            raise NotImplementedError

        # Just putting srand in there byte-by-byte
        data_num[2] = struct.unpack("<Q", srand[0:8])[0]
        data_num[3] = struct.unpack("<Q", srand[8:16])[0]

        # Converting data numbers to 32 bytes
        data = b""
        data += struct.pack("<Q", data_num[0])
        data += struct.pack("<Q", data_num[1])
        data += struct.pack("<Q", data_num[2])
        data += struct.pack("<Q", data_num[3])

        # Hashing data to get the session key
        return hashlib.md5(data).digest()

    async def _start_notify(self, callback: Callable):
        assert self._client is not None

        kwargs = {}
        if self._options.bluez_start_notify:
            kwargs["bluez"] = {"use_start_notify": True}
        await self._client.start_notify(self._notify_characteristic, callback, **kwargs)

    async def _on_notification(
        self, characteristic: BleakGATTCharacteristic, recv_data: bytearray
    ):
        """Queue every BLE notification in arrival order, deciding nothing here"""
        if self._client is None or not self._client.is_connected:
            return

        data = bytes(recv_data)
        self._listeners.on_data_received(data, self._connection_state)
        if (inbox := self._inbox) is None:
            self._logger.log_filtered(
                LogOptions.CONNECTION_DEBUG,
                "Dropping %d bytes that arrived with no inbox",
                len(data),
            )
            return

        inbox.put_nowait(data)

    @contextlib.asynccontextmanager
    async def _expecting_response(self):
        """The stage inside this block owns the inbox"""
        # The pump owns the inbox once the handshake is done, so this is a bug here
        if self._data_pump is not None:
            raise RuntimeError("the data pump already owns the inbox")

        self._stage_reading = True
        try:
            yield
        finally:
            self._stage_reading = False

    async def _hand_to_data_path(self, work: Coroutine) -> None:
        """Run data-path work from an auth stage without exposing it to a cancel"""
        # Bleak cancels this task from its disconnect callback, and a cancel landing
        # inside a device parser half-applies the packet it was holding
        task = self._add_task(work)
        task.add_done_callback(self._stage_spill_finished)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Swallowing the cancel strands the stage past its own deadline, and
            # waiting unbounded for a parser that retries sends makes it a floor
            await asyncio.wait([task], timeout=PUMP_STOP_TIMEOUT)
            task.cancel()
            raise
        except Exception:  # noqa: BLE001 - the callback reports it, and device data
            pass  # arriving mid-handshake cannot be what fails the handshake

    def _stage_spill_finished(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return

        if (error := task.exception()) is not None:
            self._add_task(self._data_path_failed(error))

    async def _next_notification(self) -> bytes:
        if not self._stage_reading:
            raise RuntimeError("auth stages must read inside `_expecting_response()`")

        inbox = self._inbox
        if inbox is None:
            raise NotConnectedError("No inbox: the link is not up")

        data = await inbox.get()
        if data is None:
            raise NotConnectedError("The link was torn down mid-handshake")
        return data

    async def _read_simple_reply(self, expected_type: int, min_length: int) -> bytes:
        """Read notifications until this stage's own reply arrives"""
        # Its own assembler: a foreign fragment left in a shared one would be spliced
        # onto whatever the next stage reads
        assembler = SimplePacketAssembler()
        async with asyncio.timeout(self._options.timeout):
            while True:
                data = await self._next_notification()
                payload = await self._parse_simple(data, assembler)
                # Device data shares this framing, and a device may repeat the previous
                # step, so taking the next frame on faith reads one as key material
                if (
                    payload is not None
                    and payload[:1] == bytes([expected_type])
                    and len(payload) >= min_length
                ):
                    return payload

                if payload is not None and payload[:1] == bytes([expected_type]):
                    self._logger.warning(
                        "Ignoring a %d byte type %#04x reply, need %d bytes: %s",
                        len(payload),
                        expected_type,
                        min_length,
                        payload.hex(),
                    )

                await self._hand_to_data_path(self._listen_for_data_handler(data))

    async def _read_auth_status_reply(self) -> list[Packet]:
        """Read notifications until the auth status reply arrives, passing on the rest"""
        async with asyncio.timeout(self._options.timeout):
            while True:
                data = await self._next_notification()
                try:
                    packets = await self._parse_enc_packets(data)
                except Exception as e:  # noqa: BLE001 - one frame does not fail auth
                    await self.add_error(e)
                    continue

                replies = [p for p in packets if self._is_auth_reply(p)]
                if others := [p for p in packets if not self._is_auth_reply(p)]:
                    await self._hand_to_data_path(self._process_packets(others))
                if replies:
                    return replies

    def _is_auth_reply(self, packet: Packet) -> bool:
        return packet.src == self._auth_header_dst and packet.cmd_set == 0x35

    def _start_data_pump(self) -> None:
        """Hand the inbox to the data path, which owns it for the rest of the link"""
        inbox = self._inbox
        if inbox is None or self._data_pump is not None or self._stage_reading:
            return

        async def pump() -> None:
            while (data := await inbox.get()) is not None:
                if self._inbox is not inbox:
                    # A dead link's backlog latches errors over the real reason
                    return

                await self._listen_for_data_handler(data)

        self._data_pump = self._add_task(pump())
        self._data_pump.add_done_callback(self._data_pump_finished)

    def _data_pump_finished(self, task: asyncio.Task) -> None:
        if task is not self._data_pump:
            return

        self._data_pump = None
        if task.cancelled() or (error := task.exception()) is None:
            return

        self._logger.error("Data path stopped: %r", error)
        self._inbox = None
        self._set_state(ConnectionState.ERROR_UNKNOWN, error)
        # Nothing reads the inbox now; a missing link still needs disconnect handling.
        if self.is_connected:
            self._add_task(self._disconnect_client())
        else:
            self.disconnected()

    async def _stop_data_pump(self) -> None:
        """Retire the pump, waiting briefly for it to finish the packet it is on"""
        pump = self._data_pump
        inbox, self._inbox = self._inbox, None
        if inbox is not None:
            inbox.put_nowait(None)
        if pump is None or pump is asyncio.current_task():
            return

        self._data_pump = None

        # A device parser can hold a packet for as long as a retrying send takes, and
        # an entry stuck unloading costs more than a half-applied packet on a dead link
        try:
            await asyncio.wait_for(asyncio.shield(pump), PUMP_STOP_TIMEOUT)
        except asyncio.CancelledError:
            pump.cancel()
            raise
        except TimeoutError:
            pump.cancel()
        except Exception as e:  # noqa: BLE001 - the done callback no longer owns this
            self._logger.error("Data path stopped while retiring it: %r", e)
            pump.cancel()

    async def _listen_for_data_handler(self, data: bytes):
        try:
            await self._process_packets(await self._parse_enc_packets(data))
        except Exception as e:  # noqa: BLE001 - one frame does not end the data path
            await self._data_path_failed(e)

    async def _data_path_failed(self, e: Exception) -> None:
        if self._state is ConnectionState.ERROR_AUTH_FAILED or (
            self._state.is_error and not self.is_connected
        ):
            # `_check_auth` raises deliberately once it has set the reason, and a link
            # that is gone already said why: counting either would replace it
            self._logger.log_filtered(
                LogOptions.CONNECTION_DEBUG, "Data path stopping: %r", e
            )
            return

        await self.add_error(e)

    async def _process_packets(self, packets: list[Packet]) -> None:
        """Hand decoded packets to the device, whoever parsed them"""
        if not packets:
            return

        self._reset_error_counter()

        for packet in packets:
            if self._client is None:
                self._logger.log_filtered(
                    LogOptions.CONNECTION_DEBUG,
                    "Dropping buffered packet after disconnect: %r",
                    packet,
                )
                return

            processed = False

            is_auth_reply = (
                packet.src == self._auth_header_dst
                and packet.cmd_set == 0x35
                and packet.cmd_id == 0x86
            )
            authenticating = self._state == ConnectionState.AUTHENTICATING
            # Other 0x35 packets (e.g. the 0x89 status) may arrive ahead of the 0x86
            # reply and must not confirm auth, or a rejected/lost reply goes unnoticed
            is_auth_exchange = self._is_auth_reply(packet)

            if is_auth_reply and authenticating:
                await self._check_auth(packet)
                self._connection_attempt = 0
                self._reconnect_attempt = 0
                processed = True
                self._logger.info("Auth completed, everything is fine")
                self._set_state(ConnectionState.AUTHENTICATED)
                self._connected.set()
            else:
                if authenticating and not is_auth_exchange:
                    self._connection_attempt = 0
                    self._reconnect_attempt = 0
                    self._logger.info("Auth completed - first data packet received")
                    self._set_state(ConnectionState.AUTHENTICATED)
                    self._connected.set()

                try:
                    # Processing the packet with specific device
                    processed = await self._data_parse(packet)
                except Exception as e:  # noqa: BLE001
                    await self.add_error(e)
                    continue

            if not processed:
                self._logger.log_filtered(
                    LogOptions.CONNECTION_DEBUG, "listenForDataHandler: %r", packet
                )

    async def reply_packet(self, packet: Packet):
        """Copy and change the packet to be reply packet and sends it back to device"""
        # Found it's necesary to send back the packets, otherwise device will not send
        # moar info then strict minimum - which just about power params, but not configs
        # & advanced params
        reply_packet = Packet(
            packet.dst,  # Switching src to dst
            packet.src,  # Switching dst to src
            packet.cmd_set,
            packet.cmd_id,
            packet.payload,
            0x01,
            0x01,  # Replacing 0 with 1
            packet.version,
            packet.seq,
            packet.product_id,
        )
        # Running reply asynchroneously
        self._add_task(self.send_packet(reply_packet))

    async def _parse_simple(
        self, data: bytes, assembler: SimplePacketAssembler
    ) -> bytes | None:
        """Deserializes bytes stream into the simple bytes"""

        self._logger.log_filtered(
            LogOptions.ENCRYPTED_PAYLOADS,
            "_parse_simple: Data: %r",
            data,
        )

        try:
            return assembler.parse(data)
        except PacketParseError as e:
            error_msg = "_parse_simple: Unable to parse simple packet: %r"
            self._logger.error(error_msg, str(e))
            self._last_errors.append(error_msg % str(e))
            raise

    async def _parse_enc_packets(self, data: bytes) -> list[Packet]:
        """Deserializes bytes stream into a list of Packets"""
        self._logger.log_filtered(
            LogOptions.ENCRYPTED_PAYLOADS,
            "_parse_enc_packets: Data: %r",
            data,
        )

        awaiting_session_key = (
            self._encrypt_type == 7 and not self._connection_state.received_session_key
        )
        if self._encrypt_type != 0 and (
            self._encryption is None or awaiting_session_key
        ):
            # Type 7 cannot decode before the session key, and the state resets with
            # the link; type 1 derives its key from the serial and is usable at once
            self._logger.log_filtered(
                LogOptions.CONNECTION_DEBUG,
                "Dropping %d bytes that this link cannot decode yet",
                len(data),
            )
            return []

        frame_assembler = (
            self._get_frame_assembler()
            if self._connection_state.received_session_key
            else self._create_frame_assembler()
        )

        decoded_payloads = await frame_assembler.reassemble(data)

        packets = []
        for payload in decoded_payloads:
            try:
                self._listeners.on_packet_received(payload)
                packet = await self._packet_parse(payload)
                self._listeners.on_packet_parsed(packet)

                self._logger.log_filtered(
                    LogOptions.DECRYPTED_PAYLOADS,
                    "decrypted payload: '%s'",
                    payload,
                )

                self._logger.log_filtered(
                    LogOptions.PACKETS,
                    "Parsed packet: %s",
                    packet,
                )
                if Packet.is_invalid(packet):
                    await self._handle_undecryptable_frame(packet)
                else:
                    self._undecryptable_frames = 0
                    packets.append(packet)
            except Exception as e:  # noqa: BLE001
                await self.add_error(e)

        return packets

    def _use_encryption(self, encryption: EncryptionStrategy | None) -> None:
        self._encryption = encryption
        if encryption is not None:
            self._listeners.on_session_key_derived(
                encryption.session_key, encryption.iv
            )

    def _create_frame_assembler(self):
        match self._encrypt_type:
            case 0:
                return PassthroughAssembler()
            case 1:
                assert self._encryption is not None
                return RawHeaderAssembler(self._encryption)
            case 7:
                assert self._encryption is not None
                return EncPacketAssembler(self._encryption)
            case _:
                raise ValueError(f"Unsupported encryption type: {self._encrypt_type}")

    def _get_frame_assembler(self) -> FrameAssembler:
        if self._frame_assembler is None:
            self._frame_assembler = self._create_frame_assembler()
        return self._frame_assembler

    def _reset_assemblers(self) -> None:
        """Drop buffered frame data and rebuild assemblers for a fresh auth routine"""
        # Clear it so the next use rebuilds it against this attempt's encryption rather
        # than reusing a previous attempt's session key.
        self._frame_assembler = None
        self._undecryptable_frames = 0

    async def _handle_undecryptable_frame(self, packet: InvalidPacket):
        # A frame that passes the outer CRC but not the parser decrypted to noise, so
        # our key no longer matches the device's. Nothing re-derives it mid-session,
        # which is why the link has to be dropped for the handshake to run again.
        self._undecryptable_frames += 1
        if self._undecryptable_frames < self._UNDECRYPTABLE_FRAME_LIMIT:
            return

        self._undecryptable_frames = 0
        self._logger.warning(
            "Session lost - %d consecutive frames could not be decoded (%s), "
            "reconnecting to renegotiate the session key",
            self._UNDECRYPTABLE_FRAME_LIMIT,
            packet.error_message,
        )
        self._set_state(ConnectionState.ERROR_TOO_MANY_ERRORS)
        if self._client is not None and self._client.is_connected:
            await self._disconnect_client()

    async def send_packet(
        self,
        packet: Packet,
        *,
        wait_for_response: bool = True,
        raise_on_failure: bool = False,
    ):
        self._logger.log_filtered(
            LogOptions.CONNECTION_DEBUG, "Sending packet: %r", packet
        )

        frame_assembler = (
            self._get_frame_assembler()
            if self._connection_state.received_session_key
            else self._create_frame_assembler()
        )

        to_send = await frame_assembler.encode(packet)

        if frame_assembler.write_with_response and wait_for_response:
            await self.send_request(to_send, raise_on_failure=raise_on_failure)
        elif self._client is not None and self._client.is_connected:
            await self._client.write_gatt_char(
                self._write_characteristic, bytearray(to_send), response=False
            )
        elif raise_on_failure:
            raise NotConnectedError("Cannot send command: device is not connected")

    async def send_request(self, send_data: bytes, *, raise_on_failure: bool = False):
        self._logger.log_filtered(LogOptions.CONNECTION_DEBUG, "Sending: %r", send_data)
        self._listeners.on_data_send(send_data)

        # In case exception happens we need to try again
        err = None
        for retry in range(4):
            try:
                await self._send_request(send_data, raise_on_failure=raise_on_failure)
            except Exception as e:
                if self._client is None or not self._client.is_connected:
                    # The BLE link dropped mid-request - e.g. BlueZ raising "Remote peer
                    # disconnected" synchronously from the GATT write. bleak does not
                    # always fire its disconnected callback for a synchronous GATT
                    # failure, so nothing else would drive a reconnect and
                    # `wait_until_authenticated_or_error` hangs forever.
                    self._logger.warning(
                        "BLE link lost while sending request (%s); reconnecting", e
                    )
                    self.disconnected()
                    if raise_on_failure:
                        raise NotConnectedError(
                            "BLE link lost while sending command"
                        ) from e
                    return
                self._logger.log_filtered(
                    LogOptions.CONNECTION_DEBUG,
                    (
                        "Exception occured when sending request on try %d: %s, "
                        "retrying in %d seconds"
                    ),
                    retry,
                    str(e),
                    retry + 1,
                    level=logging.WARNING,
                )
                if err is None:
                    err = e
                await asyncio.sleep(retry + 1)
                continue
            else:
                return

        if err is not None:
            await self.add_error(err)
            if raise_on_failure:
                # Retries exhausted while still nominally connected - the command never
                # reached the device, so surface it instead of reporting success
                raise err

    async def _send_request(self, send_data: bytes, *, raise_on_failure: bool = False):
        # Make sure the connection is here, otherwise just skipping
        if self._client is None or not self._client.is_connected:
            if raise_on_failure:
                raise NotConnectedError("Cannot send command: device is not connected")
            self._logger.log_filtered(
                LogOptions.CONNECTION_DEBUG,
                "Skip sending: disconnected: %r",
                send_data,
            )
            return

        await self._client.write_gatt_char(
            self._write_characteristic, bytearray(send_data)
        )

    def _get_characteristics(self, char_type: Literal["write", "notify"]):
        assert self._client is not None

        for uuids in _BT_PROTOCOL_UUIDS.values():
            if (
                uuid := self._client.services.get_characteristic(uuids[char_type])
            ) is not None:
                return uuid
        characteristic_list = [
            f"{c.uuid} {c.description} {c.properties}"
            for c in self._client.services.characteristics.values()
        ]
        raise UnsupportedBluetoothProtocol(char_type, characteristic_list)

    @property
    def _notify_characteristic(self):
        return self._get_characteristics("notify")

    @property
    def _write_characteristic(self):
        return self._get_characteristics("write")

    async def add_error(self, exception: Exception):
        tb = traceback.format_tb(exception.__traceback__)
        self._logger.error("Captured exception: %s:\n%s", exception, "".join(tb))
        self._errors += 1
        self._last_exception = exception
        if self._errors > 5:
            # Too much errors happened - let's reconnect
            self._errors = 0
            self._set_state(ConnectionState.ERROR_TOO_MANY_ERRORS, exception)
            if self._client is not None and self._client.is_connected:
                self._logger.warning("Client disconnected after encountering 5 errors")
                await self._disconnect_client()

    def _reset_error_counter(self):
        self._errors = 0

    @property
    def _state(self) -> ConnectionState:
        return self._connection_state

    @_state.setter
    def _state(self, value: ConnectionState):
        self._last_state = self._connection_state
        self._connection_state = value
        self._state_changed.set()
        self._state_changed.clear()
        self._listeners.on_connection_state_change(value)

    @property
    def state_reason(self) -> str | None:
        return self._state_reason

    def _set_state(
        self,
        state: ConnectionState,
        exc: Exception | type[Exception] | None = None,
        reason: str | None = None,
    ):
        self._state_exception = exc
        if exc is not None:
            self._last_exception = exc

        self._state_reason = reason
        self._state = state

        if state.is_error:
            self._notify_disconnect(exc)

    def set_state(
        self, state: ConnectionState, exc: Exception | type[Exception] | None = None
    ) -> None:
        self._set_state(state, exc)

    def _cancel_tasks(self):
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()

        for handle in self._call_later_handles.values():
            handle.cancel()
        self._call_later_handles.clear()

    def _add_task(
        self,
        coro: Coroutine,
        event_loop: asyncio.AbstractEventLoop | None = None,
    ):
        task = event_loop.create_task(coro) if event_loop else asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def add_timer_task(
        self,
        coro: Callable[[], Coroutine],
        interval: float = 30,
        event_loop: asyncio.AbstractEventLoop | None = None,
    ):
        async def _timer_task():
            while True:
                start_time = time.monotonic()
                if self._connection_state != ConnectionState.AUTHENTICATED:
                    await self._state_changed.wait()
                    continue
                await coro()

                elapsed = time.monotonic() - start_time
                sleep_time = max(0, interval - (elapsed % interval))
                await asyncio.sleep(sleep_time)

        return self._add_task(_timer_task(), event_loop)

    def call_later(
        self,
        delay: float,
        callback: Callable[[], None],
        key: str | None = None,
    ) -> None:
        def _call_if_connected():
            if key is not None:
                self._call_later_handles.pop(key, None)
            if not self.is_connected:
                return
            callback()

        if key is None:
            asyncio.get_running_loop().call_later(delay, _call_if_connected)
            return

        if (h := self._call_later_handles.get(key)) is not None:
            h.cancel()
        self._call_later_handles[key] = asyncio.get_running_loop().call_later(
            delay, _call_if_connected
        )


def _get_ecdh_type_size(curve_num: int):
    """Return size of ecdh based on type"""
    match curve_num:
        case 1:
            return 52
        case 2:
            return 56
        case 3, 4:
            return 64
        case _:
            return 40
