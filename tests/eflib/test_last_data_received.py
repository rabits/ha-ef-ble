from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from pytest_mock import MockerFixture

from custom_components.ef_ble.eflib import connection as connection_module
from custom_components.ef_ble.eflib.devices.river3 import Device

type Notify = Callable[[Any, bytearray], Awaitable[None]]


@pytest.fixture
def device(mocker: MockerFixture) -> Device:
    ble_dev = mocker.Mock()
    ble_dev.address = "AA:BB:CC:DD:EE:FF"
    adv_data = mocker.MagicMock()
    adv_data.manufacturer_data = {0xB5B5: b"\x00R655XXXXXXXX0000"}
    return Device(ble_dev, adv_data, "R655TEST1234")


@pytest.fixture
async def notify(
    device: Device, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Notify]:
    """Connect the device to a fake BLE client and return its notification callback"""
    client = Mock(is_connected=True)
    client.start_notify = AsyncMock()
    client.write_gatt_char = AsyncMock()

    async def disconnect() -> None:
        client.is_connected = False

    client.disconnect = AsyncMock(side_effect=disconnect)

    monkeypatch.setattr(
        connection_module, "establish_connection", AsyncMock(return_value=client)
    )
    monkeypatch.setattr(
        connection_module, "close_stale_connections_by_address", AsyncMock()
    )

    await device.connect(user_id="TEST_USER")
    yield client.start_notify.call_args.args[1]
    await device.disconnect()


async def test_notification_records_receive_time(device: Device, notify: Notify):
    before = datetime.now(UTC)
    await notify(Mock(), bytearray(b"\xaa"))

    assert device.last_data_received is not None
    assert before <= device.last_data_received <= datetime.now(UTC)


async def test_receive_time_survives_disconnect(device: Device, notify: Notify):
    await notify(Mock(), bytearray(b"\xaa"))
    received = device.last_data_received

    await device.disconnect()

    assert received is not None
    assert device.last_data_received == received
