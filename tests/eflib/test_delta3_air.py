import pytest
from pytest_mock import MockerFixture

from custom_components.ef_ble.eflib.devices._delta3_base import DCPortState
from custom_components.ef_ble.eflib.devices.delta3_air import Device
from custom_components.ef_ble.eflib.packet import Packet
from custom_components.ef_ble.eflib.pb import pd335_sys_pb2


@pytest.fixture
def device(mocker: MockerFixture):
    ble_dev = mocker.Mock()
    ble_dev.address = "AA:BB:CC:DD:EE:FF"
    device = Device(ble_dev, mocker.MagicMock(), "PR21TEST0001")
    device._conn = mocker.AsyncMock()
    return device


def _display_property_packet(**fields) -> Packet:
    payload = pd335_sys_pb2.DisplayPropertyUpload(**fields).SerializeToString()
    return Packet(0x02, 0x21, 0xFE, 0x15, payload, 0x01, 0x01, 0x03)


@pytest.mark.parametrize(
    ("port_state", "expected_solar_power"),
    [
        (DCPortState.SOLAR, 427.0),
        (DCPortState.OFF, 0),
        (DCPortState.CAR, 0),
    ],
    ids=["solar", "off", "car"],
)
async def test_delta3_air_reports_second_pv_port(
    device, port_state, expected_solar_power
):
    wire_packet = _display_property_packet(
        pow_get_pv2=427.0,
        plug_in_info_pv2_type=port_state.value,
    ).to_bytes()
    packet = await device.packet_parse(wire_packet)

    assert await device.data_parse(packet)
    assert device.dc_port_2_input_power == 427.0
    assert device.dc_port_2_state == port_state
    assert device.solar_input_power_2 == expected_solar_power
