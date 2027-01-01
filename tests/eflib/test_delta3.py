import pytest
from pytest_mock import MockerFixture

from custom_components.ef_ble.eflib.devices.delta3 import Device
from custom_components.ef_ble.eflib.packet import Packet
from custom_components.ef_ble.eflib.pb import pd335_sys_pb2


@pytest.fixture
def device(mocker: MockerFixture):
    ble_dev = mocker.Mock()
    ble_dev.address = "AA:BB:CC:DD:EE:FF"
    device = Device(ble_dev, mocker.MagicMock(), "P231TEST0001")
    device._conn = mocker.AsyncMock()
    return device


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"flow_info_ac_in": 15}, True),
        ({"flow_info_ac_in": 12}, False),
        ({"plug_in_info_ac_charger_flag": True, "flow_info_ac_in": 12}, True),
        ({"plug_in_info_ac_in_flag": 0, "plug_in_info_ac_charger_flag": True}, False),
    ],
    ids=["flow_on", "flow_off", "charger_flag_over_flow", "ac_in_flag_over_charger"],
)
async def test_plugged_in_ac_uses_first_reported_source(device, fields, expected):
    payload = pd335_sys_pb2.DisplayPropertyUpload(**fields).SerializeToString()
    frame = Packet(0x02, 0x21, 0xFE, 0x15, payload).to_bytes()

    assert await device.data_parse(await device.packet_parse(frame)) is True
    assert device.plugged_in_ac is expected
