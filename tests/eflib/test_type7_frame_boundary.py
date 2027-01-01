import pytest
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from custom_components.ef_ble.eflib.encpacket import EncPacket
from custom_components.ef_ble.eflib.encryption import Type7Encryption
from custom_components.ef_ble.eflib.frame_assembler import EncPacketAssembler
from custom_components.ef_ble.eflib.packet import Packet

KEY = bytes(range(16))
IV = bytes(range(16, 32))

# Captured DELTA Pro (V1) frame (V2, 3-byte payload) that arrived followed by 52 bytes
# of non-frame plaintext; the tail here is filler of the same length
CAPTURED_V2_FRAME = bytes.fromhex("aa0203008a2c0100000000003202320400010066c7")
V3_FRAME = Packet(0x02, 0x21, 0x20, 0x02, b"\x01\x02\x03", version=0x03).to_bytes()


def _type7_wire(plaintext: bytes) -> bytes:
    ciphertext = AES.new(KEY, AES.MODE_CBC, IV).encrypt(pad(plaintext, AES.block_size))
    return EncPacket(
        EncPacket.FRAME_TYPE_PROTOCOL, EncPacket.PAYLOAD_TYPE_VX_PROTOCOL, ciphertext
    ).to_bytes()


@pytest.mark.parametrize("frame", [CAPTURED_V2_FRAME, V3_FRAME], ids=["v2", "v3"])
async def test_frame_followed_by_extra_plaintext_still_parses(frame: bytes):
    assembler = EncPacketAssembler(Type7Encryption(KEY, IV))

    [payload] = await assembler.reassemble(_type7_wire(frame + bytes(range(52))))
    packet = Packet.from_bytes(payload)

    assert not Packet.is_invalid(packet)
    assert packet == Packet.from_bytes(frame)
