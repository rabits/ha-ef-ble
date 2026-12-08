import pytest
from pytest_mock import MockerFixture

from custom_components.ef_ble.eflib.devices import (
    delta3,
    delta3_max_plus,
    delta3_plus,
    delta3_ultra,
)
from custom_components.ef_ble.eflib.packet import Packet
from custom_components.ef_ble.eflib.pb import pd335_sys_pb2

DEVICES = [
    (delta3.Device, "P231TEST0001"),
    (delta3_plus.Device, "P351TEST0001"),
    (delta3_max_plus.Device, "D3M1TEST0001"),
    (delta3_ultra.Device, "D751TEST0001"),
]


def _display_frame(**fields) -> bytes:
    payload = pd335_sys_pb2.DisplayPropertyUpload(**fields).SerializeToString()
    return Packet(0x02, 0x21, 0xFE, 0x15, payload).to_bytes()


@pytest.fixture(params=DEVICES, ids=[sn[:4] for _, sn in DEVICES])
def device(request, mocker: MockerFixture):
    device_cls, sn = request.param
    ble_dev = mocker.Mock()
    ble_dev.address = "AA:BB:CC:DD:EE:FF"
    device = device_cls(ble_dev, mocker.MagicMock(), sn)
    device._conn = mocker.AsyncMock()
    return device


async def _feed(device, **fields):
    packet = await device.packet_parse(_display_frame(**fields))
    assert await device.data_parse(packet) is True


async def test_ac_in_flag_alone_drives_plugged_in(device):
    """Firmware that sends only plug_in_info_ac_in_flag (issue #517, #575)"""
    assert device.plugged_in_ac is None

    await _feed(device, plug_in_info_ac_in_flag=1, pow_get_ac_in=133.0)
    assert device.plugged_in_ac is True
    assert type(device).plugged_in_ac.public_name in device.updated_fields

    await _feed(device, plug_in_info_ac_in_flag=0)
    assert device.plugged_in_ac is False

    await _feed(device, plug_in_info_ac_in_flag=1)
    assert device.plugged_in_ac is True


async def test_charger_flag_still_used_when_ac_in_flag_missing(device):
    await _feed(device, plug_in_info_ac_charger_flag=True)
    assert device.plugged_in_ac is True

    await _feed(device, plug_in_info_ac_charger_flag=False)
    assert device.plugged_in_ac is False


async def test_ac_in_flag_wins_over_charger_flag(device):
    await _feed(device, plug_in_info_ac_in_flag=1, plug_in_info_ac_charger_flag=False)
    assert device.plugged_in_ac is True


async def test_ac_in_flow_used_when_no_flags(device):
    """DELTA 3 (P231) firmware sends neither flag, only flow_info_ac_in"""
    await _feed(device, flow_info_ac_in=15, pow_get_ac_in=201.0)
    assert device.plugged_in_ac is True

    await _feed(device, flow_info_ac_in=12)
    assert device.plugged_in_ac is False

    await _feed(device, flow_info_ac_in=15)
    assert device.plugged_in_ac is True
