"""A number page (+/- on a 0xF4 tile) reaches the bridge only through a communication key.

With a key for the bridge address, the remote asks that address for a session IV
(`57 00 00 00 0F 21 03 <keyId>`, seen on hardware) and then writes AES-128-CTR frames
(`57 <keyId> <iv0> <iv1> <ciphertext>`), as the app does with an encrypted device.
"""
import os
import sys
import types

import pytest

from conftest import ADDON, load

pytestmark = pytest.mark.skipif(
    not (ADDON / "bridge.py").is_file(),
    reason="the bridge add-on is published as its own repository and is not checked out here",
)

ADDRESS = "DA:71:16:E0:1F:93"
KEY = bytes(range(16))


@pytest.fixture(scope="module")
def bridge():
    sys.modules.setdefault("paho", types.ModuleType("paho"))
    sys.path.insert(0, str(ADDON))
    os.environ.setdefault("ADAPTER", "hci0")
    try:
        return load(ADDON / "bridge.py", "urc_bridge_number_module")
    except Exception as err:  # noqa: BLE001
        pytest.skip(f"bridge.py needs more than is available here: {err}")


def device_with_key(bridge, tmp_path, address=ADDRESS):
    keys = bridge.CommKeys(tmp_path / "keys.json")
    keys.set(address, 1, KEY.hex())
    sent, numbers, buttons = [], [], []
    device = bridge.SwitchBotDevice(
        sent.append, lambda *args: buttons.append(args), address_of=lambda: ADDRESS,
        keys=keys, on_number=lambda addr, plaintext: numbers.append((addr, plaintext)))
    return device, sent, numbers, buttons


def test_the_iv_request_is_answered_with_a_session_iv(bridge, tmp_path):
    device, sent, _, _ = device_with_key(bridge, tmp_path)
    device.on_write(bytes.fromhex("570000000f210301"))
    assert len(sent) == 1 and sent[0][:4] == b"\x01\x00\x00\x00" and len(sent[0]) == 20


def test_an_encrypted_value_is_decrypted_acknowledged_and_reported(bridge, tmp_path):
    device, sent, numbers, buttons = device_with_key(bridge, tmp_path)
    device.on_write(bytes.fromhex("570000000f210301"))
    iv = sent[0][4:20]
    frame = bytes([0x57, 0x01]) + iv[:2] + bridge.aes_ctr(KEY, iv, bytes.fromhex("0f780e00fa"))
    device.on_write(frame)
    assert sent[1] == bytes([0x01, 0x01]) + iv[:2]
    assert numbers == [(ADDRESS, bytes.fromhex("0f780e00fa"))]
    assert bridge.decode_number(numbers[0][1]) == 25.0
    assert buttons == []
    # the firmware's immediate retry is acknowledged again but reported once
    device.on_write(frame)
    assert len(sent) == 3 and len(numbers) == 1


def test_without_a_key_the_iv_request_stays_unanswered(bridge, tmp_path):
    keys = bridge.CommKeys(tmp_path / "keys.json")
    sent = []
    device = bridge.SwitchBotDevice(sent.append, lambda *_: None, address_of=lambda: ADDRESS,
                                    keys=keys)
    device.on_write(bytes.fromhex("570000000f210301"))
    assert sent == []


def test_an_iv_request_for_another_key_id_is_not_answered(bridge, tmp_path):
    device, sent, _, _ = device_with_key(bridge, tmp_path)
    device.on_write(bytes.fromhex("570000000f210302"))
    assert sent == []


def test_plain_bridge_events_still_work_on_an_address_with_a_key(bridge, tmp_path):
    device, sent, numbers, buttons = device_with_key(bridge, tmp_path)
    device.on_write(bytes.fromhex("57f003fe355449540400000141"))
    assert sent == [b"\x01"] and len(buttons) == 1 and numbers == []


def test_an_encrypted_ordinary_key_is_reported_as_its_press(bridge, tmp_path):
    # With a key, the remote also encrypts the tile's other keys (OFF asked for an IV on hardware).
    device, sent, numbers, buttons = device_with_key(bridge, tmp_path)
    device.on_write(bytes.fromhex("570000000f210301"))
    iv = sent[0][4:20]
    event = bytes.fromhex("57f003fe355449540400000006")       # OFF of a v3-tagged key
    device.on_write(bytes([0x57, 0x01]) + iv[:2] + bridge.aes_ctr(KEY, iv, event[1:]))
    assert sent[1:] == [bytes([0x01, 0x01]) + iv[:2]]          # one ack, the encrypted one
    assert numbers == []
    assert len(buttons) == 1 and buttons[0][0] == "OFF" and buttons[0][1] == event.hex()


def test_studio_s_number_command_names_its_tile(bridge, tmp_path):
    device, sent, numbers, buttons = device_with_key(bridge, tmp_path)
    device.on_write(bytes.fromhex("570000000f210301"))
    iv = sent[0][4:20]
    command = bytes.fromhex("57f004355449540800d2")       # remote 35544954, slot 8, 21.0
    device.on_write(bytes([0x57, 0x01]) + iv[:2] + bridge.aes_ctr(KEY, iv, command[1:]))
    assert numbers == []
    assert buttons == [("NUMBER", command.hex(), "35544954", 8)]
    metadata = bridge.decode_event_metadata(command)
    assert metadata["button_id"] == "number" and metadata["value"] == 21.0
    assert "address" not in metadata                     # the integration reads it as the WoRWS


def test_the_raw_metadata_sent_at_the_upper_bound_is_not_reported(bridge, tmp_path):
    device, sent, numbers, buttons = device_with_key(bridge, tmp_path)
    device.on_write(bytes.fromhex("570000000f210301"))
    iv = sent[0][4:20]
    field = bytes.fromhex("ff0208015e00320a0a57f004355449540800")
    device.on_write(bytes([0x57, 0x01]) + iv[:2] + bridge.aes_ctr(KEY, iv, field[1:]))
    assert len(sent) == 2 and numbers == [] and buttons == []


def test_keys_survive_a_restart_and_can_be_removed(bridge, tmp_path):
    path = tmp_path / "keys.json"
    bridge.CommKeys(path).set("da7116e01f93", 1, KEY.hex())
    assert bridge.CommKeys(path).get(ADDRESS) == (1, KEY)
    bridge.CommKeys(path).set(ADDRESS, None, None)
    assert bridge.CommKeys(path).get(ADDRESS) is None


def test_a_bad_key_is_refused(bridge, tmp_path):
    keys = bridge.CommKeys(tmp_path / "keys.json")
    with pytest.raises(ValueError):
        keys.set(ADDRESS, 1, "00ff")
    with pytest.raises(ValueError):
        keys.set("not an address", 1, KEY.hex())


def test_number_is_offered_as_an_event_type(bridge):
    assert "NUMBER" in bridge.ALL_BUTTON_TYPES
    assert bridge.decode_number(bytes.fromhex("0f780e")) is None


def test_a_misidentified_address_still_finds_the_key_by_its_id(bridge, tmp_path):
    # Hardware: a Thermostat press was logged on another advertising set's address.
    keys = bridge.CommKeys(tmp_path / "keys.json")
    keys.set(ADDRESS, 7, KEY.hex())
    sent, buttons = [], []
    device = bridge.SwitchBotDevice(sent.append, lambda *a: buttons.append(a),
                                    address_of=lambda: "DA:71:16:E0:1F:92", keys=keys)
    device.on_write(bytes.fromhex("570000000f210307"))
    iv = sent[0][4:20]
    command = bytes.fromhex("57f004355449540800d2")
    device.on_write(bytes([0x57, 0x07]) + iv[:2] + bridge.aes_ctr(KEY, iv, command[1:]))
    assert buttons == [("NUMBER", command.hex(), "35544954", 8)]


def test_a_frame_with_the_iv_of_an_earlier_connection_is_read(bridge, tmp_path):
    # Hardware: the remote sent an encrypted press on a new connection without asking for an IV.
    keys = bridge.CommKeys(tmp_path / "keys.json")
    keys.set(ADDRESS, 1, KEY.hex())
    first_sent = []
    first = bridge.SwitchBotDevice(first_sent.append, lambda *a: None,
                                   address_of=lambda: ADDRESS, keys=keys)
    first.on_write(bytes.fromhex("570000000f210301"))
    iv = first_sent[0][4:20]
    sent, buttons = [], []
    second = bridge.SwitchBotDevice(sent.append, lambda *a: buttons.append(a),
                                    address_of=lambda: ADDRESS, keys=keys)
    off = bytes.fromhex("57f003103554495408000500" + "06")
    second.on_write(bytes([0x57, 0x01]) + iv[:2] + bridge.aes_ctr(KEY, iv, off[1:]))
    assert sent == [bytes([0x01, 0x01]) + iv[:2]]
    assert len(buttons) == 1 and buttons[0][0] == "OFF"


def test_plain_presses_on_other_addresses_are_untouched_by_the_keys(bridge, tmp_path):
    keys = bridge.CommKeys(tmp_path / "keys.json")
    keys.set(ADDRESS, 1, KEY.hex())
    sent, buttons = [], []
    device = bridge.SwitchBotDevice(sent.append, lambda *a: buttons.append(a),
                                    address_of=lambda: "8A:88:1B:E0:1F:91", keys=keys)
    device.on_write(bytes.fromhex("57f003fe355449540400000141"))
    assert sent == [b"\x01"] and len(buttons) == 1 and buttons[0][0] == "WHITE"
