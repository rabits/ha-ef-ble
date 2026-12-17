"""
River 2 Pro, Adding Unit Timeout (Device Timeout).
  - MUST ALSO UPDATE /translations/en.json (labels for the Unit Timeout options)
  --- Around Line 1150: Add "hour_4": "4 h", and "hour_24": "24 h" 
"""

from ..entity import controls
from ..model import Mr330MpptHeart
from ..packet import Packet
from ..props.enums import IntFieldValue
from ..props.raw_data_field import raw_field
from . import river2

pb_pd = river2.pb_pd
pb_mppt = river2.pb_mppt

class UnitTimeout(IntFieldValue):
    """Minutes without a load until the unit turns off"""

    UNKNOWN = -1

    NEVER = 0
    MIN_30 = 30
    HOUR_1 = 60
    HOUR_2 = 120
    HOUR_4 = 240
    HOUR_6 = 360
    HOUR_12 = 720
    HOUR_24 = 1440

class Device(river2.Device):
    """River 2 Pro"""

    SN_PREFIX = (b"R621", b"R623")

    unit_timeout = raw_field(pb_mppt.power_standby_mins, UnitTimeout.from_value)

    @controls.select(unit_timeout, options=UnitTimeout)
    async def set_unit_timeout(self, value: UnitTimeout):
        packet = Packet(
            0x21, 0x05, 0x20, 0x21, value.to_bytes(2, "little"), version=2
        )
        await self.send_packet(packet, raise_on_failure=True)
