from ..props import computed_field, pb_field_group
from ..props.transforms import pround
from ._delta3_base import DCPortState, Delta3Base, pb


class Device(Delta3Base):
    """Delta 3 Air"""

    SN_PREFIX = (b"PR11", b"PR12", b"PR21")
    NAME_PREFIX = "EF-PR"

    dc_port_power_fields = pb_field_group(
        pb.pow_get_pv2,
        match="pow_get_pv{n}",
        count=1,
        start=2,
        transform=pround(2),
        name_template="dc_port_{n}_input_power",
    )
    dc_port_state_fields = pb_field_group(
        pb.plug_in_info_pv2_type,
        match="plug_in_info_pv{n}_type",
        count=1,
        start=2,
        transform=DCPortState.from_value,
        name_template="dc_port_{n}_state",
    )

    @computed_field
    def solar_input_power_2(self) -> float:
        if (
            self.dc_port_2_state is DCPortState.SOLAR
            and self.dc_port_2_input_power is not None
        ):
            return round(self.dc_port_2_input_power, 2)
        return 0

    @computed_field
    def ac_charging_power_max(self) -> int:
        return 1000 if self._sn[:4] == "PR21" else 500

    @property
    def device(self):
        model = "Air"
        match self._sn[:4]:
            case "PR11":
                model = "1000 Air"
            case "PR12":
                model = "1000 Air (10ms UPS)"
            case "PR21":
                model = "2000 Air"
        return f"Delta 3 {model}"
