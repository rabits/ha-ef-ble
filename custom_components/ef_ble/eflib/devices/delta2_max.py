from ..entity import controls
from ..entity.base import dynamic
from ..model import Mr350MpptHeart, Mr350PdHeartbeatDelta2Max
from ..packet import Packet
from ..props import computed_field, dataclass_attr_mapper, raw_field
from ._delta2_base import Delta2Base, pb_bms, pb_inv

pb_pd = dataclass_attr_mapper(Mr350PdHeartbeatDelta2Max)
pb_mppt = dataclass_attr_mapper(Mr350MpptHeart)


class Device(Delta2Base):
    """Delta 2 Max"""

    SN_PREFIX = (b"R351", b"R354")
    NAME_PREFIX = "EF-R35"

    ac_input_power = raw_field(pb_inv.input_watts)
    ac_charging_speed = raw_field(pb_inv.cfg_slow_chg_watts)
    ac_charging = raw_field(pb_inv.cfg_pause_flag, lambda x: x == 0)
    ac_chg_rated_power = raw_field(pb_inv.ac_chg_rated_power)
    dc_output_power = raw_field(pb_pd.car_watts)
    energy_backup = raw_field(pb_pd.watthisconfig, lambda x: x == 1)
    energy_backup_battery_level = raw_field(pb_pd.bp_power_soc)

    xt60_1_input_power = raw_field(pb_pd.pv1_charge_watts)
    xt60_2_input_power = raw_field(pb_pd.pv2_charge_watts)

    battery_temperature = raw_field(pb_bms.temp)
    inverter_temperature = raw_field(pb_inv.out_temp)
    inverter_dc_temperature = raw_field(pb_inv.dc_in_temp)
    mppt_temperature = raw_field(pb_mppt.mppt_temp)
    mppt_2_temperature = raw_field(pb_mppt.pv2_mppt_temp)
    min_cell_temperature = raw_field(pb_bms.min_cell_temp)
    bms_mos_max_temperature = raw_field(pb_bms.max_mos_temp)
    bms_mos_min_temperature = raw_field(pb_bms.min_mos_temp)
    usbc_temperature = raw_field(pb_pd.typec1_temp)
    usbc2_temperature = raw_field(pb_pd.typec2_temp)
    dc12v_output_temperature = raw_field(pb_mppt.car_temp)
    fan_running = raw_field(pb_inv.fan_state, lambda x: x != 0)

    @computed_field
    def ac_charging_power_max(self) -> int:
        return self.ac_chg_rated_power or 1800

    @property
    def pd_heart_type(self):
        return Mr350PdHeartbeatDelta2Max

    @property
    def mppt_heart_type(self):
        return Mr350MpptHeart

    @property
    def ac_commands_dst(self):
        return 0x04

    @controls.switch(energy_backup)
    async def enable_energy_backup(self, enabled: bool):
        backup_level = self.energy_backup_battery_level or 50
        await self._send_backup_packet(backup_level, enabled=enabled)

    @controls.battery(
        energy_backup_battery_level,
        min=dynamic(Delta2Base.battery_charge_limit_min),
        max=dynamic(Delta2Base.battery_charge_limit_max),
        availability=energy_backup,
    )
    async def set_energy_backup_battery_level(self, value: float):
        await self._send_backup_packet(int(value), enabled=True)
        return True

    async def _send_backup_packet(self, value: int, enabled: bool):
        if (
            self.battery_charge_limit_min is None
            or self.battery_charge_limit_max is None
        ):
            return
        value = max(
            self.battery_charge_limit_min,
            min(value, self.battery_charge_limit_max),
        )
        payload = bytes([0x01 if enabled else 0, value, 0x00, 0x00])
        await self.send_packet(
            Packet(0x21, 0x02, 0x20, 0x5E, payload, version=0x02),
            raise_on_failure=True,
        )

    @controls.power(
        ac_charging_speed,
        min=dynamic(Delta2Base.ac_charging_speed_min),
        max=dynamic(ac_charging_power_max),
    )
    async def set_ac_charging_speed(self, value: float):
        payload = bytes([0xFF, 0xFF]) + int(value).to_bytes(2, "little") + bytes([0xFF])
        await self.send_packet(
            Packet(0x20, 0x04, 0x20, 0x45, payload, version=0x02),
            raise_on_failure=True,
        )
        return True

    @controls.switch(ac_charging)
    async def enable_ac_charging(self, enabled: bool):
        payload = bytes([0xFF, 0xFF, 0xFF, 0xFF, 0 if enabled else 1])
        await self.send_packet(
            Packet(0x20, 0x04, 0x20, 0x45, payload, version=0x02),
            raise_on_failure=True,
        )
