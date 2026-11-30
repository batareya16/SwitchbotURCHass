"""Number (TRV) tiles: the remote's number screen, its key and its value in Home Assistant.

Firmware: the DSP router opens the number screen only for device type 0xF4 (view type 3), and
the value is sent only to an address the remote holds a communication key for (ARM 0x2798).
Hardware (2026-11-30): with a key, + and - reached the bridge as encrypted `0F 78 0E <value>`.
"""
from conftest import INTEGRATION, load

c = load(INTEGRATION / "commands.py")

ADDRESS = "DA:71:16:E0:1F:93"
REMOTE_ID = "35544954"
KEY = (1, bytes(range(16)))


def _records(page: bytes) -> dict[int, tuple[int, bytes]]:
    """keyIndex -> (keyFun, 32-byte field) of one 0F6206 page with a one-byte type."""
    body = page[7:]
    count = body[1 + 1 + 3 + 11 + 64 + 2]
    records = body[1 + 1 + 3 + 11 + 64 + 3:]
    assert len(records) == 36 * count
    result = {}
    for offset in range(0, len(records), 36):
        record = records[offset:offset + 36]
        result[record[0]] = (int.from_bytes(record[1:3], "big"), record[4:36])
    return result


def _field_command(field: bytes) -> bytes:
    return field[:field[20]]


def test_trv_is_the_one_byte_type_0xf4_the_app_writes():
    assert c.NATIVE_DEVTYPE["TRV"] == 0xF4
    assert c.native_device_type_supported("TRV")
    assert "TRV" in [item["value"] for item in c.native_type_picker_options()]


def test_value_keys_carry_the_number_metadata_with_the_tile_named():
    stages = c.build_native_bind_sequence(
        device_type_name="TRV", remote_index=8, name="Heating", device_id=ADDRESS,
        event_remote_id=REMOTE_ID, comm_key=KEY)
    page = dict(stages)["bind_main"]
    body = page[7:]
    assert body[0] == 8 and body[1] == 0xF4 and body[3] == 6        # slot, type, mode 6
    records = _records(page)
    for position in ("ON", "UP", "DOWN", "VOLADD", "VOLDEL", "CHUP", "CHDOWN"):
        function, field = records[c.TAG[position]]
        command = _field_command(field)
        assert command == c.number_key_command(bytes.fromhex(REMOTE_ID), 8), position
    command = c.number_key_command(bytes.fromhex(REMOTE_ID), 8)
    # FF, value length 2 at offset 8, 35.0, 5.0, step 1.0, then 57 F0 04 <id> <slot> 00 00
    assert command.hex() == "ff0208015e00320a0a57f004" + REMOTE_ID + "080000"
    assert len(command) <= 20
    # OFF is an ordinary bridge event
    function, field = records[c.TAG["OFF"]]
    assert function == 6 and _field_command(field)[:3] == c.BRIDGE_EVENT_MAGIC_V3


def test_the_key_follows_the_pages_and_names_the_address_reversed():
    stages = c.build_native_bind_sequence(
        device_type_name="TRV", remote_index=8, name="Heating", device_id=ADDRESS,
        event_remote_id=REMOTE_ID, comm_key=KEY)
    names = [name for name, _ in stages]
    assert names[-2:] == ["number_key", "number_key_address"]
    assert dict(stages)["number_key"] == bytes.fromhex("0f200901") + KEY[1]
    assert dict(stages)["number_key_address"] == bytes.fromhex("0f200801931fe01671da")


def test_no_key_stages_without_a_key_or_on_other_tiles():
    trv = c.build_native_bind_sequence(
        device_type_name="TRV", remote_index=8, name="Heating", device_id=ADDRESS,
        event_remote_id=REMOTE_ID)
    assert all(name.startswith("bind_") for name, _ in trv)
    strip = c.build_native_bind_sequence(
        device_type_name="STRIP", remote_index=8, name="Light", device_id=ADDRESS,
        event_remote_id=REMOTE_ID, comm_key=KEY)
    assert all(name.startswith("bind_") for name, _ in strip)


def test_an_edited_trv_layout_keeps_its_number_keys_and_key():
    layout = c.editable_layout_from_native_profile("TRV")
    stages = c.build_custom_native_bind_sequence(
        remote_index=8, name="Heating", device_id=ADDRESS, icon_name="device",
        event_remote_id=REMOTE_ID, main_buttons=layout["main_buttons"], page_buttons={},
        template="TRV", device_type_name="TRV", comm_key=KEY)
    assert [name for name, _ in stages][-2:] == ["number_key", "number_key_address"]
    records = _records(stages[0][1])
    up_function, up_field = records[c.TAG["UP"]]
    assert up_function == 60 and _field_command(up_field)[0] == 0xFF


def test_each_tile_gets_its_own_key_id_and_never_a_plain_command_byte():
    nk = load(INTEGRATION / "number_keys.py")
    remotes = []
    ids = []
    for _ in range(20):
        key = nk.new_key(remotes)
        remotes.append({"device_type": "TRV", **nk.key_fields(key)})
        ids.append(key[0])
        assert len(key[1]) == 16
    assert len(set(ids)) == 20
    assert not {0x00, 0x0F, 0xF0, 0xFF} & set(ids)
    assert nk.key_of(remotes[3]) == (ids[3], bytes.fromhex(remotes[3]["number_key"]))
    # ordinary tiles have no key and cost nothing extra
    assert nk.key_of({"device_type": "STRIP"}) is None


def test_ordinary_tiles_are_written_exactly_as_before():
    # The number keys only change a Thermostat; every other type's pages ignore the new arguments.
    for name in ("STRIP", "FAN", "CURTAIN", "SWITCH", "BOT"):
        plain = c.build_native_bind_sequence(
            device_type_name=name, remote_index=3, name="X", device_id=ADDRESS,
            event_remote_id=REMOTE_ID)
        with_key = c.build_native_bind_sequence(
            device_type_name=name, remote_index=3, name="X", device_id=ADDRESS,
            event_remote_id=REMOTE_ID, comm_key=KEY)
        assert plain == with_key, name
        for _stage, page in plain:
            for _function, field in _records(page).values():
                assert not field.startswith(b"\xff"), name       # no number metadata


def test_only_the_thermostat_card_is_marked_as_a_number_screen():
    marked = {item["value"] for item in c.native_type_picker_options() if item.get("number")}
    assert marked == {"TRV"}
    assert c.native_profile_metadata("TRV")["number"] is True
    assert c.native_profile_metadata("STRIP")["number"] is False


def test_new_key_ids_start_above_the_old_bridge_key_id():
    nk = load(INTEGRATION / "number_keys.py")
    assert nk.new_key([])[0] == 0x80
    assert nk.new_key([{"number_key_id": 0x80, "number_key": "00" * 16}])[0] == 0x81


def _table(*rows):
    body = bytes([len(rows)]) + b"".join(
        bytes([slot, kind, control]) + c.id_to_bytes(address) for slot, kind, control, address in rows)
    return b"\x01\x00\x00\x00" + len(body).to_bytes(2, "big") + b"\x00\x00" + body


def test_types_follow_the_app_and_old_vacuum_bytes_are_gone():
    # getDeviceTypeCmd in the app bundle; 0x08 / 0x13 / 0x0E open IR windows on V48.
    for name in ("LOCK_2", "LOCK_ULTRA_2", "LOCK_PRO_WIFI", "VISION_DEADBOLT", "VISION_DEADBOLT_PRO"):
        assert c.NATIVE_DEVTYPE[name] == 0x24, name
    for name in ("FAN_3", "FAN_PRO"):
        assert c.NATIVE_DEVTYPE[name] == 0x7E, name
    for name in ("STRIP_3", "NEON_LIGHT", "RGBICWW_LIGHT_BARS", "RGBICWW_STRIP_LIGHT",
                 "RGBICWW_FLOOR_LAMP", "RGBIC_NEON_WIRE_ROPE_LIGHT", "RGBIC_NEON_ROPE_LIGHT",
                 "RGBIC_PERMANENT_OUTDOOR_LIGHT"):
        assert c.NATIVE_DEVTYPE[name] == 0x72, name
    assert c.NATIVE_DEVTYPE["CANDLE"] == 0x75 and c.NATIVE_DEVTYPE["CEILING_LIGHT_2"] == 0x6E
    assert c.NATIVE_DEVTYPE["VACUUM_K20"] == c.NATIVE_DEVTYPE["VACUUM_K20_PRO"] == 0x7A
    assert c.NATIVE_DEVTYPE["VACUUM_S1_MINI_PRO"] == 0x7D
    assert c.NATIVE_DEVTYPE["GARAGE_DOOR"] == 0x3E       # the firmware's garage picture
    picker = {item["value"] for item in c.native_type_picker_options()}
    assert not {"VACUUM_K20", "VACUUM_K20_PRO", "VACUUM_S1_MINI_PRO"} & picker   # one vacuum card


def test_a_vacuum_written_with_its_old_byte_is_not_written_again_after_an_ir_sync():
    import asyncio
    from test_studio_actions import _stub_homeassistant
    _stub_homeassistant()                                 # install.py reaches bleak and HA
    install = load(INTEGRATION / "install.py")
    sent = []

    class Client:
        async def query(self, _subcommand):
            return _table((0, 0x13, 0, ADDRESS))          # K20 tile from before, type 0x13

        async def send_command_sequence(self, commands, **_kwargs):
            sent.append(commands)
            return [b"\x01"] * len(commands)

    remotes = [{"device_type": "VACUUM_K20", "device_id": ADDRESS.replace(":", ""),
                "remote_id": REMOTE_ID, "index": 0}]
    asyncio.run(install.restore_managed_after_sync(Client(), remotes=remotes, targets=[]))
    assert sent == []


def test_the_range_is_checked_against_what_the_metadata_holds():
    assert c.number_range(None) == (5.0, 35.0, 1.0)
    assert c.number_range({"min": 16, "max": 28, "step": 0.5}) == (16.0, 28.0, 0.5)
    import pytest
    for bad in ({"min": 30, "max": 20, "step": 1}, {"min": -1, "max": 20, "step": 1},
                {"min": 0, "max": 20, "step": 0}, {"min": 0, "max": 20, "step": 30},
                {"min": 0, "max": 7000, "step": 1}, {"min": 0.25, "max": 20, "step": 1}, {"min": 0}):
        with pytest.raises(ValueError):
            c.number_range(bad)


def test_a_chosen_range_reaches_the_keys_on_the_remote():
    from test_studio_actions import _stub_homeassistant
    _stub_homeassistant()
    physical = load(INTEGRATION / "physical_layout.py")
    remote = {"device_type": "TRV", "remote_id": REMOTE_ID, "device_id": ADDRESS.replace(":", "")}
    draft = physical.draft_for(remote)
    assert draft["number_range"] == {"min": 5.0, "max": 35.0, "step": 1.0}
    draft["number_range"] = {"min": 16, "max": 28, "step": 0.5}
    layout = physical.native_layout(physical.validate(remote, draft))
    assert layout["number_range"] == {"min": 16.0, "max": 28.0, "step": 0.5}
    stages = c.build_custom_native_bind_sequence(
        remote_index=8, name="Heating", device_id=ADDRESS, icon_name="device",
        event_remote_id=REMOTE_ID, main_buttons=layout["main_buttons"], page_buttons={},
        template=layout["template"], device_type_name="TRV", number_range=layout["number_range"])
    up = _records(stages[0][1])[c.TAG["UP"]][1]
    # FF, value length 2 at offset 8, max 28.0 (0x0118), min 16.0 (0x00A0), step 0.5 (5)
    assert _field_command(up)[:8] == bytes([0xFF, 0x02, 0x08, 0x01, 0x18, 0x00, 0xA0, 0x05])
    # a saved range comes back with the remote
    assert physical.draft_for({**remote, "custom_layout": layout})["number_range"] == layout["number_range"]


def test_only_a_thermostat_takes_a_range():
    from test_studio_actions import _stub_homeassistant
    _stub_homeassistant()
    physical = load(INTEGRATION / "physical_layout.py")
    remote = {"device_type": "STRIP", "remote_id": REMOTE_ID, "device_id": ADDRESS.replace(":", "")}
    draft = physical.draft_for(remote)
    assert "number_range" not in draft
    draft["number_range"] = {"min": 1, "max": 2, "step": 1}
    assert "number_range" not in physical.validate(remote, draft)


def test_position_keys_round_trip_as_the_app_writes_them():
    # CurtainKeyHandler / RollerShadeKeyHandler: 1300 + position
    assert c.position_function("CURTAIN", 45) == 1345
    assert c.position_function("ROLLER_SHADE", 0) == 1300
    assert [c.position_value(f) for f in (1310, 1330, 1350, 1370)] == [10, 30, 50, 70]
    # BlindTiltKeyHandler: 1500 = 50, above it 1600 + 2*(100-u), below it 1700 + 2*u
    assert c.position_function("BLIND_TILT", 50) == 1500
    assert c.position_function("BLIND_TILT", 100) == 1600
    assert c.position_function("BLIND_TILT", 75) == 1650
    assert c.position_function("BLIND_TILT", 0) == 1700
    assert c.position_function("BLIND_TILT", 20) == 1740
    for profile in ("CURTAIN", "BLIND_TILT"):
        for position in range(101):
            assert c.position_value(c.position_function(profile, position)) == position
    # Studio's stock tilt keys
    assert [c.position_value(f) for f in (1610, 1630, 1650, 1670)] == [95, 85, 75, 65]
    assert c.position_value(5) is None and c.position_value(60) is None and c.position_value(None) is None


def test_candle_and_plain_bot_are_not_offered_but_installed_tiles_keep_their_type():
    picker = {item["value"] for item in c.native_type_picker_options()}
    assert "CANDLE" not in picker and "BOT" not in picker
    assert {"BULB", "BOT_PRESS", "BOT_SWITCH", "SWITCH"} <= picker
    from test_studio_actions import _stub_homeassistant
    _stub_homeassistant()
    physical = load(INTEGRATION / "physical_layout.py")
    for name in ("CANDLE", "BOT"):
        remote = {"device_type": name, "native_type": name, "remote_id": REMOTE_ID,
                  "device_id": ADDRESS.replace(":", "")}
        assert physical.native_appearance(remote)["native_type"] == name
        draft = physical.draft_for(remote)
        assert physical.validate(remote, draft)["native_type"] == name


def test_media_box_is_the_firmware_only_type_with_its_own_picture():
    # V48: router 0x2002535c sends 0xFD to the generic native screen; DEVICE_ARTWORK 0xFD -> 0x1C,
    # used by no other type and by no icon.
    assert c.NATIVE_DEVTYPE["MEDIA_BOX"] == 0xFD
    item = next(i for i in c.native_type_picker_options() if i["value"] == "MEDIA_BOX")
    assert item["artwork_id"] == 0x1C and item["title"] == "Media box"
    assert [t for t, art in c.DEVICE_ARTWORK.items() if art == 0x1C] == [0xFD]
    assert 0x1C not in c.NATIVE_ICON_ARTWORK.values()
    page, = c.build_native_pages(device_type_name="MEDIA_BOX", remote_index=3, name="Box",
                                 device_id=ADDRESS, event_remote_id=REMOTE_ID)
    assert page[8] == 0xFD


def test_curtain_family_cards_say_they_take_positions():
    marked = {item["value"] for item in c.native_type_picker_options() if item.get("positions")}
    assert marked == {"CURTAIN", "ROLLER_SHADE", "BLIND_TILT",
                      "CURTAIN_GROUP", "CURTAIN_LEFT", "CURTAIN_RIGHT"}
