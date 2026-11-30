"""Plaintext command builders for the SwitchBot Universal Remote (WoRWS).

All builders return the AES-CTR *plaintext* (the leading 0x57 transport magic is added later by
`UrcCrypto.frame_command`). Every layout here is reverse-engineered from the readable URC RN
bundle (`urc-bundle.js`) and verified 1:1 against live captures — see ../CRYPTO-FINDINGS.md.

Opcodes (plaintext, 0x0F = 15, 0x62 = 98):
  0F 21 03 <keyId>            get-random handshake (unencrypted, built in crypto.py)
  0F 62 06 <len><crc><body>   create / bind remote  (getBindCmd / assembleKeysByPage)
  0F 62 01 <id>...            initialise an IR-code-bank transfer
  0F 62 02 <part><crc><data>  upload one IR-code-bank part
  0F 62 03 <count><len><crc>  finish an IR-code-bank transfer
  0F 62 0C <count><phase>     begin/end IR remote synchronisation
  0F 62 04 02 <idx>...        delete remote         (deleteDeviceByIdBin)
  0F 62 0E 01 <id11>          enter pairing mode for an installed HID profile
  0F 63 0E <id11>             read HID pairing status
  0F 41 02 <ac-state>         AC set-state (draw on screen)
  02                          status poll
"""
from __future__ import annotations

from collections import Counter

# ---- primitives ----------------------------------------------------------------------------


def crc16_modbus(data: bytes) -> int:
    """CRC-16/MODBUS (init 0xFFFF, poly 0xA001). Verified: crc('123456789') == 0x4B37."""
    n = 0xFFFF
    for b in data:
        n ^= b
        for _ in range(8):
            n = (n >> 1) ^ 0xA001 if (n & 1) else (n >> 1)
    return n & 0xFFFF


def s16(n: int, big_endian: bool = True) -> bytes:
    hi, lo = (n >> 8) & 0xFF, n & 0xFF
    return bytes([hi, lo]) if big_endian else bytes([lo, hi])


def pad(data: bytes, size: int) -> bytes:
    """Right-pad with zeros (or truncate) to exactly `size` bytes."""
    return (bytes(data) + bytes(size))[:size]


def id_from_bytes(raw: bytes) -> str:
    """The 12-hex-digit address of an 11-byte id field: its first six bytes reversed (id_to_bytes undone)."""
    return bytes(raw[:6])[::-1].hex()


def id_to_bytes(device_id: str, reverse: bool = True) -> bytes:
    """11-byte id field. App uses macToBytes(id, true) = 6 hex bytes REVERSED, padded to 11.

    `device_id` is 12 hex chars (a MAC without separators, or a 12-digit HID deviceID as hex).
    Verified: id "021791812216" -> bytes 16 22 81 91 17 02 (reversed) + 5 pad.
    """
    compact = device_id.replace(":", "").replace("-", "")
    if len(compact) == 22:
        return bytes.fromhex(compact)
    if len(compact) != 12:
        raise ValueError("device id must contain exactly 12 or 22 hexadecimal characters")
    raw = bytes.fromhex(compact)
    if reverse:
        raw = raw[::-1]
    return pad(raw, 11)


BRIDGE_TAG_MAGIC = bytes.fromhex("f09d")
BRIDGE_TAG_MAGIC_V2 = bytes.fromhex("f09e")
BRIDGE_EVENT_MAGIC_V3 = bytes.fromhex("57f003")

# ---- number screen (TRV, device type 0xF4) --------------------------------------------------
# The first Main key whose command starts with FF holds the number page's metadata (ARM 0x8008):
# FF <value length> <value offset> <upper x10> <lower x10> <step x10> <length> <command>.
# + (60), - (61) and ON (5) send <command> with the value patched in, encrypted, and only to an
# address the remote holds a communication key for (ARM 0x2798). Studio's command names the tile,
# so the bridge reports the value of the right remote: 57 F0 04 <remote id> <slot> <value x10>.
NUMBER_EVENT_MAGIC = bytes.fromhex("57f004")
NUMBER_FUNCTIONS = frozenset({5, 60, 61})
# The app's TRVKeyHandler: 5.0-35.0 in steps of 1.0.
NUMBER_LOWER, NUMBER_UPPER, NUMBER_STEP = 5.0, 35.0, 1.0


def number_range(value: dict | None) -> tuple[float, float, float]:
    """A number screen's (min, max, step), checked against what its metadata can hold.

    The firmware keeps them in tenths: the bounds as 16-bit values (0.0-6553.5) and the step as
    one byte (0.1-25.5). `value` is a layout's `number_range`; without one, the app's TRV range.
    """
    if not value:
        return NUMBER_LOWER, NUMBER_UPPER, NUMBER_STEP
    try:
        lower, upper, step = (float(value[name]) for name in ("min", "max", "step"))
    except (KeyError, TypeError, ValueError):
        raise ValueError("Enter a minimum, a maximum and a step") from None
    tenths = [round(number * 10) for number in (lower, upper, step)]
    if any(abs(number * 10 - tenth) > 1e-6 for number, tenth in zip((lower, upper, step), tenths)):
        raise ValueError("Use at most one decimal place")
    if not 0 <= tenths[0] < tenths[1] <= 0xFFFF:
        raise ValueError("The maximum must be above the minimum, both from 0 to 6553.5")
    if not 1 <= tenths[2] <= 0xFF:
        raise ValueError("The step must be from 0.1 to 25.5")
    return tenths[0] / 10, tenths[1] / 10, tenths[2] / 10


def number_key_command(
    token: bytes, slot: int, *, lower: float = NUMBER_LOWER, upper: float = NUMBER_UPPER,
    step: float = NUMBER_STEP,
) -> bytes:
    """The 19-byte key field of a number key: metadata and Studio's tagged value command."""
    if len(token) != 4 or not 0 <= slot <= 0xFF:
        raise ValueError("a number key needs a four-byte remote id and a one-byte slot")
    upper_raw, lower_raw, step_raw = round(upper * 10), round(lower * 10), round(step * 10)
    if not 0 <= lower_raw < upper_raw <= 0xFFFF or not 0 < step_raw <= 0xFF:
        raise ValueError("the number range must be increasing and the step positive")
    command = NUMBER_EVENT_MAGIC + token + bytes([slot, 0, 0])
    return (bytes([0xFF, 2, len(command) - 2]) + s16(upper_raw) + s16(lower_raw)
            + bytes([step_raw, len(command)]) + command)


def build_comm_key(key_id: int, key: bytes) -> bytes:
    """Give the remote a communication key (the app's sendCtrKeysToURC, first command)."""
    if len(key) != 16 or not 0 <= key_id <= 0xFF:
        raise ValueError("a communication key is 16 bytes with a one-byte id")
    return bytes([0x0F, 0x20, 0x09, key_id]) + key


def build_comm_key_address(key_id: int, device_id: str) -> bytes:
    """Tie that key to the target address, bytes reversed like the app's macToBytes(mac, true)."""
    return bytes([0x0F, 0x20, 0x08, key_id]) + id_to_bytes(device_id)[:6]


def native_logical_device_id(physical_device_id: str, remote_id: str) -> str:
    """Build the firmware-compatible 11-byte native target table ID.

    Hardware testing disproved the assumption that the trailing five bytes can distinguish
    logical targets: WoRWS connects to the six-byte MAC but aborts after service discovery when
    that tail is non-zero. Keep the stable logical ID solely in button-command metadata.
    """
    compact_id = remote_id.replace("-", "").lower()
    if len(compact_id) != 8:
        raise ValueError("bridge remote id must contain exactly eight hexadecimal characters")
    bytes.fromhex(compact_id)
    return id_to_bytes(physical_device_id).hex()


def _tag_bridge_keys(
    keys: list[dict], *, remote_id: str | None, remote_slot: int | None,
    page_index: int, profile_id: int = 0, number: bool = False,
    number_range_value: dict | None = None,
) -> list[dict]:
    """Replace target commands with a compact, profile-independent bridge event.

    Native commands are limited to twenty bytes.  Appending metadata worked for short
    WoStrip commands but cannot represent longer profiles such as TRV.  The fake hub does
    not execute the original target command, so v3 stores a dedicated 13-byte event packet:
    ``57 F0 03 profile remote-id slot page index keyFun``.

    On a number screen (`number`), the Main keys that send the value carry the number metadata
    and Studio's tagged value command instead (see number_key_command).
    """
    if remote_id is None:
        return [dict(item) for item in keys]
    compact_id = remote_id.replace("-", "").lower()
    if len(compact_id) != 8:
        raise ValueError("bridge remote id must contain exactly eight hexadecimal characters")
    token = bytes.fromhex(compact_id)
    if remote_slot is None or not 0 <= remote_slot <= 0xFF:
        raise ValueError("bridge remote slot must fit in one byte")
    tagged: list[dict] = []
    for item in keys:
        copy = dict(item)
        if copy.get("cmd"):
            key_index = int(copy["keyIndex"])
            key_fun = int(copy.get("keyFun", 0))
            if not 0 <= key_index <= 0xFF:
                raise ValueError("bridge key index must fit in one byte")
            if not 0 <= key_fun <= 0xFFFF:
                raise ValueError("bridge key function must fit in two bytes")
            if number and page_index == 0 and key_fun in NUMBER_FUNCTIONS:
                lower, upper, step = number_range(number_range_value)
                copy["cmd"] = list(number_key_command(
                    token, remote_slot, lower=lower, upper=upper, step=step))
                tagged.append(copy)
                continue
            copy["cmd"] = list(
                BRIDGE_EVENT_MAGIC_V3
                + bytes([profile_id & 0xFF])
                + token
                + bytes([remote_slot, page_index & 0xFF, key_index])
                + key_fun.to_bytes(2, "big")
            )
        tagged.append(copy)
    return tagged


def cloud_remote_id_to_bytes(remote_id: str) -> bytes:
    """Convert the cloud's decimal-pair IR id to the 11-byte on-device id.

    Example: ``01-202610142303-11317791`` becomes
    ``01 14 1a 0a 0e 17 03 0b 1f 4d 5b``.  A plain 22-character hexadecimal
    id is accepted too, which makes the helper useful for persisted records.
    """
    compact = remote_id.replace("-", "").replace(":", "")
    if len(compact) == 22 and all(char in "0123456789abcdefABCDEF" for char in compact):
        # A hyphenated cloud id is decimal even though it only contains digits.
        if "-" not in remote_id:
            return bytes.fromhex(compact)
    digits = remote_id.replace("-", "")
    if len(digits) != 22 or not digits.isdigit():
        raise ValueError("cloud IR remote id must contain eleven decimal pairs")
    values = [int(digits[offset:offset + 2]) for offset in range(0, 22, 2)]
    if any(value > 0xFF for value in values):
        raise ValueError("cloud IR remote id contains a byte above 255")
    return bytes(values)


# ---- enums (from urc-bundle.js) ------------------------------------------------------------

# WORWSTAG key-function / on-screen position ids.
TAG = {
    "A": 0, "B": 1, "C": 2, "D": 3, "ON": 4, "OFF": 5, "LEFT": 6, "RIGHT": 7, "UP": 8,
    "DOWN": 9, "OK": 10, "BACK": 11, "HOME": 12, "KATA": 13, "SOUNDOFF": 14, "VOLADD": 15,
    "VOLDEL": 16, "CHUP": 17, "CHDOWN": 18,
}
KATA_POSITION = TAG["KATA"]
KATA_BUTTON_ID = f"p0_k{KATA_POSITION}"
EDITABLE_MAIN_POSITIONS = tuple(index for index in TAG.values() if index != KATA_POSITION)
NATIVE_MAIN_POSITIONS = set(EDITABLE_MAIN_POSITIONS)

# URC device-type codes (HID remotes; all go direct-BLE, no hub).
DEVTYPE = {"APPLE_TV": 0xF0, "FIRE_TV": 0xF1, "UNIVERSAL_BLE": 0xF2, "GOOGLE_TV": 0xF3}

# controlType: HID=4, Matter=3, IR=1, native SwitchBot device=0.
CTRL_HID = 4
CTRL_NATIVE = 0
# V48 wire icon 0x03 selects Floor lamp after DSP row publication (+1 byte).
NATIVE_FLOOR_LAMP_CONTROL_MODE = 0x00
CTRL_IR = 1

# Native SwitchBot-device remote types (controlType 0, NO HID-pair needed). devType bytes from
# getDeviceTypeCmd in urc-bundle.js. These remotes connect OUT to a target device's MAC on press,
# so the target (our fake-device add-on) receives the button command directly.
NATIVE_DEVTYPE = {
    "PLUG": 0x67, "PLUG_US": 0x67, "PLUG_JP": 0x6A,
    "CURTAIN": 0x63, "CURTAIN_3": 0x7B, "BLIND_TILT": 0x78,
    "CEILING": 0x71, "CEILING_PRO": 0x6E, "BULB": 0x75,
    "LIGHT": 0x72, "STRIP": 0x72,
    # FLOOR_LAMP keeps its four-byte code: Studio writes a floor lamp as STRIP with the floor
    # lamp icon (native_type_metadata), and physical_layout recognises the old code by it.
    "FLOOR_LAMP": 0x0010D0B0,
    # The app's getDeviceTypeCmd writes these newer lights as WoStrip ("r"); their four-byte
    # getBytesWithCode values are refused by the V48 firmware.
    "RGBICWW_LIGHT_BARS": 0x72,
    "STRIP_3": 0x72, "NEON_LIGHT": 0x72,
    "RGBICWW_STRIP_LIGHT": 0x72, "RGBICWW_FLOOR_LAMP": 0x72,
    "RGBIC_NEON_WIRE_ROPE_LIGHT": 0x72,
    "RGBIC_NEON_ROPE_LIGHT": 0x72,
    "RGBIC_PERMANENT_OUTDOOR_LIGHT": 0x72,
    # getDeviceTypeCmd: Ceiling Light 2 as "n", Candle Lamp as "u".
    "CEILING_LIGHT_2": 0x6E, "CANDLE": 0x75, "CANDLE_LAMP": 0x75,
    # getDeviceTypeCmd: S1 Mini / Mini Pro [125], K20 / K20 Pro / K11+ / S20 "z". The bytes used
    # before (0x08, 0x13, 0x0E) are IR types in the V48 router (0x2002535c): their tiles opened
    # an IR window and sent presses as IR.
    "VACUUM_S1_MINI": 0x7D, "VACUUM_S1_MINI_PRO": 0x7D,
    "VACUUM_K20": 0x7A, "VACUUM_K20_PRO": 0x7A,
    "BOT": 0x48, "FAN": 0x7E, "FAN_2": 0x7E,
    "FAN_3": 0x7E, "FAN_PRO": 0x7E,           # getDeviceTypeCmd [126]
    "ROLLER_SHADE": 0x2C,
    "AIR_PURIFIER_US": 0x2A, "AIR_PURIFIER_JP": 0x2B,
    "AIR_PURIFIER_US_PRO": 0x37, "AIR_PURIFIER_JP_PRO": 0x38,
    "HUMIDIFIER": 0x23, "HUMIDIFIER_2": 0x23,
    "LOCK": 0x6F, "LOCK_LITE": 0x2D, "LOCK_PRO": 0x24,
    # getDeviceTypeCmd [36] for Lock 2, Lock Ultra 2, Lock Pro WiFi and the Vision deadbolts.
    "LOCK_PRO_WIFI": 0x24, "LOCK_2": 0x24,
    "LOCK_ULTRA_2": 0x24, "VISION_DEADBOLT": 0x24,
    "VISION_DEADBOLT_PRO": 0x24,
    "SWITCH": 0x3C, "SWITCH_1PM": 0x3C, "SWITCH_1PLUS": 0x3B,
    # TRV: getDeviceTypeCmd writes [244] for the remote (the four-byte 0x00113640 is
    # getBytesWithCode, which the V48 firmware refuses). 0xF4 is the only type the DSP router
    # opens as the number screen (view type 3).
    # GARAGE_DOOR: the app writes [60] (0x3C), whose V48 artwork is the switch; 0x3E opens the
    # same window (dev_BOT) with the firmware's garage picture (DEVICE_ARTWORK 0x2E).
    "PLUG_EU": 0x3F, "GARAGE_DOOR": 0x3E, "TRV": 0xF4,
    # 0xFD: a type only the firmware knows (the app never writes it). The V48 router opens the
    # generic native screen for it and DEVICE_ARTWORK gives it its own picture, 0x1C (two stacked
    # boxes), which no other type or icon shows.
    "MEDIA_BOX": 0xFD,
}


def _button(index: int, function: int, *, actionable: bool = True) -> dict:
    return {"keyIndex": index, "keyFun": function, "cmd": [0x57] if actionable else None}


def _page(*items: tuple[int, int] | tuple[int, int, bool]) -> list[dict]:
    return [_button(*item[:2], actionable=item[2] if len(item) == 3 else True) for item in items]


COLOR_PAGE = _page(*[(index, 331 + index) for index in range(15)])
FAN_MODE_PAGE = _page(*[(index, 120 + index if index < 3 else 141 + index) for index in range(12)])
FAN_VERTICAL_PAGE = _page((0, 136), (1, 137), (2, 138), (3, 139))
FAN_HORIZONTAL_PAGE = _page((0, 140), (1, 141), (2, 142), (3, 143))
FAN_LIGHT_PAGE = _page((0, 133), (1, 134), (2, 135))

# DSP 20041480 recognizes these functions as submenu links. The Main position
# selects the page, and the Native list sender addresses keys as page*20+row.
NATIVE_MENU_FUNCTIONS = {1: 119, 2: 123, 3: 124, 4: 125}
# Stock Native page-link functions confirmed by the V48 DSP classifier at 20041480.
# The shared classifier accepts additional codes outside the stock Native layouts.
NATIVE_MENU_GLYPHS = frozenset({100, 119, 123, 124, 125, 126, 320, 330})


def validate_native_menu_glyph(glyph: int) -> None:
    if type(glyph) is not int or glyph not in NATIVE_MENU_GLYPHS:
        raise ValueError("Choose a Native menu icon or reset to the default menu icon")


def native_menu_function(profile_name: str, page_index: int) -> int:
    """Keep a stock submenu glyph when present, otherwise use a built-in menu link."""
    if page_index not in NATIVE_MENU_FUNCTIONS:
        raise ValueError("Native menu pages must be A, B, C or D")
    main = NATIVE_PROFILE_LAYOUTS[profile_name]["pages"][0]
    main = main() if callable(main) else main
    link = next((key for key in main if key["keyIndex"] == page_index - 1
                 and not key.get("cmd")), None)
    return int(link["keyFun"]) if link else NATIVE_MENU_FUNCTIONS[page_index]

# Native layouts recovered from BleKeyHandlerFactory and its handlers in urc-bundle.js.
# Page numbers match Main/A/B/C/D = 0/1/2/3/4.  A false third tuple item is a submenu link.
NATIVE_PROFILE_LAYOUTS: dict[str, dict] = {
    "PLUG": {"id": 1, "pages": {0: _page((TAG["ON"], 5), (TAG["OFF"], 6))}},
    "CURTAIN": {"id": 2, "pages": {0: _page(
        (TAG["ON"], 5), (TAG["OFF"], 6), (TAG["LEFT"], 5), (TAG["RIGHT"], 6),
        (TAG["OK"], 22), (TAG["A"], 1310), (TAG["B"], 1330),
        (TAG["C"], 1350), (TAG["D"], 1370))}},
    "BLIND_TILT": {"id": 3, "pages": {0: _page(
        (TAG["ON"], 1500), (TAG["OFF"], 1700), (TAG["UP"], 1600),
        (TAG["DOWN"], 1700), (TAG["OK"], 22), (TAG["A"], 1610),
        (TAG["B"], 1630), (TAG["C"], 1650), (TAG["D"], 1670))}},
    "CEILING": {"id": 4, "pages": {
        0: _page((TAG["ON"], 5), (TAG["OFF"], 6), (TAG["UP"], 300),
                 (TAG["DOWN"], 301), (TAG["LEFT"], 303), (TAG["RIGHT"], 302),
                 (TAG["A"], 311), (TAG["B"], 312), (TAG["C"], 320, False),
                 (TAG["D"], 100, False)),
        3: _page((0, 321), (1, 322), (2, 323)),
        4: _page((0, 313), (1, 314), (2, 315), (3, 316), (4, 317)),
    }},
    "BULB": {"id": 5, "pages": {
        0: _page((TAG["ON"], 5), (TAG["OFF"], 6), (TAG["UP"], 300),
                 (TAG["DOWN"], 301), (TAG["LEFT"], 303), (TAG["RIGHT"], 302),
                 (TAG["A"], 321), (TAG["B"], 322), (TAG["C"], 330, False),
                 (TAG["D"], 318)),
        3: COLOR_PAGE,
    }},
    "STRIP": {"id": 6, "pages": {
        0: lambda: strip_light_keys(), 4: lambda: strip_color_keys(),
    }},
    "CANDLE": {"id": 7, "pages": {0: _page(
        (TAG["ON"], 5), (TAG["OFF"], 6), (TAG["UP"], 300), (TAG["DOWN"], 301))}},
    "BOT": {"id": 8, "pages": {0: _page(
        (TAG["ON"], 5), (TAG["OFF"], 6), (TAG["OK"], 11))}},
    "FAN": {"id": 9, "pages": {
        0: _page((TAG["ON"], 5), (TAG["OFF"], 6), (TAG["A"], 119, False),
                 (TAG["B"], 123, False), (TAG["C"], 124, False),
                 (TAG["D"], 125, False)),
        1: FAN_MODE_PAGE, 2: FAN_VERTICAL_PAGE, 3: FAN_HORIZONTAL_PAGE, 4: FAN_LIGHT_PAGE,
    }},
    "ROLLER_SHADE": {"id": 10, "pages": {0: _page(
        (TAG["ON"], 5), (TAG["OFF"], 6), (TAG["UP"], 5), (TAG["DOWN"], 6),
        (TAG["OK"], 22), (TAG["A"], 1310), (TAG["B"], 1330),
        (TAG["C"], 1350), (TAG["D"], 1370))}},
    "AIR_PURIFIER": {"id": 11, "pages": {
        0: _page((TAG["ON"], 5), (TAG["OFF"], 6), (TAG["A"], 126, False),
                 (TAG["B"], 117), (TAG["C"], 127), (TAG["D"], 121)),
        1: _page((0, 131), (1, 130), (2, 129)),
    }},
    "HUMIDIFIER": {"id": 12, "pages": {
        0: _page((TAG["ON"], 5), (TAG["OFF"], 6), (TAG["A"], 126, False),
                 (TAG["B"], 121), (TAG["C"], 128), (TAG["D"], 117)),
        1: _page((0, 132), (1, 131), (2, 130), (3, 129)),
    }},
    "LOCK": {"id": 13, "pages": {0: _page((TAG["ON"], 5), (TAG["OFF"], 6))}},
    "SWITCH": {"id": 14, "pages": {0: _page((TAG["ON"], 5), (TAG["OFF"], 6))}},
    "GARAGE_DOOR": {"id": 15, "pages": {0: _page((TAG["ON"], 5), (TAG["OFF"], 6))}},
    "VACUUM": {"id": 17, "pages": {0: _page((TAG["ON"], 5), (TAG["OFF"], 6))}},
    "TRV": {"id": 16, "control_mode": 6, "number": True, "pages": {0: _page(
        (TAG["ON"], 5), (TAG["OFF"], 6), (TAG["UP"], 60), (TAG["DOWN"], 61),
        (TAG["VOLADD"], 60), (TAG["VOLDEL"], 61),
        (TAG["CHUP"], 60), (TAG["CHDOWN"], 61))}},
}

# V48 DSP icon=0 device-type fallback table at 0x20059aa0. These IDs select
# firmware-resident artwork descriptors, not the app's icon_32pt preview assets.
NATIVE_PROFILE_ARTWORK = {
    "PLUG": 0x0D, "CURTAIN": 0x03, "BLIND_TILT": 0x07,
    "CEILING": 0x14, "BULB": 0x0C, "STRIP": 0x16,
    "BOT": 0x13, "FAN": 0x09, "ROLLER_SHADE": 0x22,
    "AIR_PURIFIER": 0x2F, "HUMIDIFIER": 0x0B,
    "LOCK": 0x21, "SWITCH": 0x13, "GARAGE_DOOR": 0x2E, "VACUUM": 0x10,
    "TRV": 0x30,
}

# V48 artwork table at 0x20047150, indexed by the wire icon byte.
# DSP publishes source rows starting at +1; renderer offsets use that published base.
NATIVE_ICON_ARTWORK = {
    0x01: 0x0C, 0x02: 0x17, 0x03: 0x15, 0x04: 0x14, 0x05: 0x16,
    0x06: 0x13, 0x07: 0x11, 0x08: 0x12, 0x09: 0x23, 0x0A: 0x24,
    0x0B: 0x25, 0x0C: 0x26, 0x0D: 0x27, 0x0E: 0x28, 0x0F: 0x29,
    0x10: 0x2A, 0x11: 0x2B, 0x12: 0x2C, 0x13: 0x2D, 0x14: 0x2E,
}


def native_artwork_id(device_type: int, icon_code: int, control_mode: int = 0) -> int:
    """Resolve V48 artwork from wire fields after the DSP row's one-byte publication shift."""
    if icon_code:
        return NATIVE_ICON_ARTWORK.get(icon_code, 0)
    if device_type in (0x63, 0x7B):
        return {3: 2, 4: 3, 5: 4}.get(control_mode, 3)
    return DEVICE_ARTWORK.get(device_type, 0)


NATIVE_PROFILE_TITLES = {
    "PLUG": "Outlet", "CURTAIN": "Curtains", "BLIND_TILT": "Tilt blinds",
    "CEILING": "Ceiling light", "BULB": "Bulb", "STRIP": "Light strip",
    "CANDLE": "Candle lamp", "BOT": "Button bot", "FAN": "Fan",
    "ROLLER_SHADE": "Roller shade", "AIR_PURIFIER": "Air purifier",
    "HUMIDIFIER": "Humidifier", "LOCK": "Door lock", "SWITCH": "Switch",
    "GARAGE_DOOR": "Garage door", "TRV": "Thermostat", "VACUUM": "Robot vacuum",
}

NATIVE_DEVICE_TITLES = {
    "LIGHT": "Light strip",
    "CEILING_LIGHT_2": "Ceiling Light 2",
    "STRIP_3": "Light Strip 3",
    "RGBICWW_LIGHT_BARS": "RGBICWW Light Bars",
    "NEON_LIGHT": "Neon Light",
    "RGBICWW_STRIP_LIGHT": "RGBICWW Strip Light",
    "RGBICWW_FLOOR_LAMP": "RGBICWW Floor Lamp",
    "RGBIC_NEON_WIRE_ROPE_LIGHT": "RGBIC Neon Wire Rope Light",
    "RGBIC_NEON_ROPE_LIGHT": "RGBIC Neon Rope Light",
    "RGBIC_PERMANENT_OUTDOOR_LIGHT": "RGBIC Permanent Outdoor Light",
    "FAN_3": "Standing Fan",
    "FAN_PRO": "Fan Pro",
    "LOCK_PRO_WIFI": "Lock Pro Wi-Fi",
    "LOCK_2": "Lock 2",
    "LOCK_ULTRA_2": "Lock Ultra 2",
    "VISION_DEADBOLT": "Vision Deadbolt",
    "VISION_DEADBOLT_PRO": "Vision Deadbolt Pro",
    "PLUG_US": "US outlet", "PLUG_JP": "Japan outlet", "CURTAIN_3": "Curtains 3",
    "CEILING_PRO": "Ceiling light Pro", "FAN_2": "Fan 2",
    "AIR_PURIFIER_US": "Air purifier US", "AIR_PURIFIER_JP": "Air purifier Japan",
    "AIR_PURIFIER_US_PRO": "Air purifier US Pro", "AIR_PURIFIER_JP_PRO": "Air purifier Japan Pro",
    "HUMIDIFIER_2": "Humidifier 2", "LOCK_LITE": "Lock Lite", "LOCK_PRO": "Lock Pro",
    "SWITCH_1PM": "Switch 1PM", "SWITCH_1PLUS": "Switch 1 Plus", "PLUG_EU": "Unknown", "MEDIA_BOX": "Media box",  # the app's EU plug code 0x3F: V48 has no picture for it
    "VACUUM_S1_MINI": "Vacuum S1 Mini", "VACUUM_S1_MINI_PRO": "Vacuum S1 Mini Pro",
    "VACUUM_K20": "Vacuum K20", "VACUUM_K20_PRO": "Vacuum K20 Pro",
}

# Full V48 device-type fallback table, shared by Native, HID and IR.
DEVICE_ARTWORK = {
    0x00: 0x00, 0x01: 0x1a, 0x02: 0x18, 0x03: 0x19, 0x04: 0x0f,
    0x05: 0x05, 0x06: 0x09, 0x07: 0x0e, 0x08: 0x08, 0x09: 0x00,
    0x0a: 0x06, 0x2a: 0x2f, 0x2b: 0x2f, 0x37: 0x2f, 0x38: 0x2f,
    0x0b: 0x01, 0x0c: 0x0a, 0x0d: 0x10, 0x0e: 0x0c, 0x0f: 0x1a,
    0x10: 0x18, 0x11: 0x19, 0x12: 0x0f, 0x13: 0x05, 0x14: 0x09,
    0x15: 0x0e, 0x16: 0x08, 0x17: 0x06, 0x18: 0x01, 0x19: 0x0a,
    0x1a: 0x10, 0x1b: 0x0c, 0x27: 0x1b, 0x48: 0x13, 0x3b: 0x13,
    0x3c: 0x13, 0x3d: 0x13, 0x3e: 0x2e, 0x54: 0x00, 0x61: 0x00,
    0x62: 0x00, 0x63: 0x03, 0x7b: 0x03, 0x64: 0x00, 0x23: 0x0b,
    0x65: 0x0b, 0x66: 0x09, 0x67: 0x0d, 0x69: 0x00, 0x6a: 0x0d,
    0x6b: 0x00, 0x6c: 0x00, 0x6d: 0x00, 0x6e: 0x14, 0x6f: 0x21,
    0x24: 0x21, 0x2d: 0x21, 0x70: 0x00, 0x71: 0x14, 0x72: 0x16,
    0x73: 0x00, 0x75: 0x0c, 0x78: 0x07, 0x79: 0x00, 0x7d: 0x10,
    0x28: 0x10, 0x2e: 0x10, 0x33: 0x10, 0x7a: 0x10, 0xfd: 0x1c,
    0x7e: 0x09, 0x2c: 0x22, 0xf0: 0x1d, 0xf1: 0x1e, 0xf2: 0x20,
    0xf3: 0x1f, 0xf4: 0x30,
}

# These names resolve to identical packet fields and layouts.
NATIVE_TYPE_EQUIVALENTS = {
    "LIGHT": "STRIP", "PLUG_US": "PLUG", "FAN_2": "FAN",
    "HUMIDIFIER_2": "HUMIDIFIER", "SWITCH_1PM": "SWITCH", "CANDLE_LAMP": "CANDLE",
}

NATIVE_PROFILE_ALIASES = {
    **{name: "VACUUM" for name in (
        "VACUUM_S1_MINI", "VACUUM_S1_MINI_PRO", "VACUUM_K20", "VACUUM_K20_PRO")},
    **{name: "PLUG" for name in ("PLUG", "PLUG_US", "PLUG_JP")},
    **{name: "CURTAIN" for name in ("CURTAIN", "CURTAIN_3")},
    "BLIND_TILT": "BLIND_TILT",
    **{name: "CEILING" for name in ("CEILING", "CEILING_PRO", "CEILING_LIGHT_2")},
    "BULB": "BULB",
    **{name: "STRIP" for name in ("LIGHT", "STRIP", "FLOOR_LAMP", "RGBICWW_LIGHT_BARS",
        "STRIP_3", "NEON_LIGHT", "RGBICWW_STRIP_LIGHT", "RGBICWW_FLOOR_LAMP",
        "RGBIC_NEON_WIRE_ROPE_LIGHT", "RGBIC_NEON_ROPE_LIGHT",
        "RGBIC_PERMANENT_OUTDOOR_LIGHT")},
    **{name: "CANDLE" for name in ("CANDLE", "CANDLE_LAMP")},
    "BOT": "BOT",
    **{name: "FAN" for name in ("FAN", "FAN_2", "FAN_3", "FAN_PRO")},
    "ROLLER_SHADE": "ROLLER_SHADE",
    **{name: "AIR_PURIFIER" for name in ("AIR_PURIFIER_US", "AIR_PURIFIER_JP",
        "AIR_PURIFIER_US_PRO", "AIR_PURIFIER_JP_PRO")},
    **{name: "HUMIDIFIER" for name in ("HUMIDIFIER", "HUMIDIFIER_2")},
    **{name: "LOCK" for name in ("LOCK", "LOCK_LITE", "LOCK_PRO", "LOCK_PRO_WIFI",
        "LOCK_2", "LOCK_ULTRA_2", "VISION_DEADBOLT", "VISION_DEADBOLT_PRO")},
    **{name: "SWITCH" for name in ("SWITCH", "SWITCH_1PM", "SWITCH_1PLUS", "PLUG_EU")},
    "GARAGE_DOOR": "GARAGE_DOOR", "TRV": "TRV",
    # Starts with ON/OFF like a switch; its layout is edited like any other.
    "MEDIA_BOX": "SWITCH",
}

NATIVE_DEVICE_TYPES = tuple(NATIVE_PROFILE_ALIASES)

# WoRWS firmware accepts only single-byte native device types over the local 0F6206 bind. The
# newer multi-byte RGBICWW / lock / fan types (e.g. FLOOR_LAMP 0x10D0B0, STRIP_3 0x10D0B1) are
# rejected with a 0x02 value error — hardware-confirmed — so the UI only offers the supported set.
SUPPORTED_NATIVE_DEVICE_TYPES = tuple(
    name for name in NATIVE_DEVICE_TYPES if NATIVE_DEVTYPE[name] <= 0xFF
)


def native_device_type_supported(device_type_name: str) -> bool:
    """True when this remote firmware accepts the native type over a local bind (single-byte)."""
    return NATIVE_DEVTYPE.get(device_type_name.upper(), 0x10000) <= 0xFF


def native_profile_device_type(profile_name: str) -> str | None:
    """Pick a supported device type that uses the requested native screen profile."""
    profile_name = NATIVE_PROFILE_ALIASES.get(profile_name.upper(), profile_name.upper())
    if profile_name not in NATIVE_PROFILE_LAYOUTS:
        return None
    if native_device_type_supported(profile_name):
        return profile_name
    return next((name for name, template in NATIVE_PROFILE_ALIASES.items()
                 if template == profile_name and native_device_type_supported(name)), None)


def native_type_metadata(type_name: str) -> dict:
    """Resolve a user-facing type to its device code, layout and screen mode."""
    name = type_name.upper()
    if name == "FLOOR_LAMP":
        mode = NATIVE_FLOOR_LAMP_CONTROL_MODE
        return {"value": name, "profile": "STRIP", "title": "Floor lamp",
                "device_type": "STRIP", "control_mode": mode, "icon_name": "floorlamp",
                "icon_code": ICON["floorlamp"], "artwork_id": NATIVE_ICON_ARTWORK[ICON["floorlamp"]]}
    variants = {
        "BOT_PRESS": ("BOT", "Button bot · Press", 1),
        "BOT_SWITCH": ("BOT", "Button bot · Switch", 2),
        "CURTAIN_GROUP": ("CURTAIN", "Curtains · Group", 3),
        "CURTAIN_LEFT": ("CURTAIN", "Curtains · Open left", 4),
        "CURTAIN_RIGHT": ("CURTAIN", "Curtains · Open right", 5),
    }
    if name in variants:
        device_name, title, mode = variants[name]
        profile_name = NATIVE_PROFILE_ALIASES[device_name]
        return {"value": name, "profile": profile_name, "title": title,
                "device_type": device_name, "control_mode": mode,
                "icon_name": "device", "icon_code": 0,
                "artwork_id": native_artwork_id(NATIVE_DEVTYPE[device_name], 0, mode),
                "positions": profile_name in POSITION_PROFILES}
    profile_name = NATIVE_PROFILE_ALIASES.get(name)
    if not profile_name:
        raise ValueError(f"Unsupported native remote type: {type_name}")
    control_mode = int(NATIVE_PROFILE_LAYOUTS[profile_name].get("control_mode", 0))
    icon_name = "device"
    icon_code = ICON[icon_name]
    return {"value": name, "profile": profile_name,
            "title": NATIVE_DEVICE_TITLES.get(name, NATIVE_PROFILE_TITLES[profile_name]),
            "device_type": name, "control_mode": control_mode,
            "icon_name": icon_name, "icon_code": icon_code,
            "artwork_id": native_artwork_id(NATIVE_DEVTYPE[name], icon_code, control_mode),
            # Its screen is the number page (Thermostat): ON, + and - send a number to HA.
            "number": bool(NATIVE_PROFILE_LAYOUTS[profile_name].get("number")),
            # Its A–D keys move to a position (curtains, roller shades, tilt blinds).
            "positions": profile_name in POSITION_PROFILES}


def native_type_options() -> list[dict]:
    options = [native_type_metadata(name) for name in NATIVE_PROFILE_ALIASES]
    options.extend(native_type_metadata(name) for name in (
        "BOT_PRESS", "BOT_SWITCH", "CURTAIN_GROUP", "CURTAIN_LEFT", "CURTAIN_RIGHT",
    ))
    return options


def native_type_twins() -> dict[str, str]:
    """Types that differ only in their device-type byte, each mapped to the first of its kind.

    They share the profile (so the layout), the screen mode, the illustration and the icon, and
    the firmware gives their device-type bytes the same default artwork (DEVICE_ARTWORK): in
    Studio they are set up identically, so the type picker shows one card for them. A tile that already carries one of
    them keeps its own device-type byte (see physical_layout.native_appearance).
    """
    first: dict[tuple, str] = {}
    twins: dict[str, str] = {}
    for item in native_type_options():
        name = item["value"]
        if name in NATIVE_TYPE_EQUIVALENTS or not native_device_type_supported(item["device_type"]):
            continue
        key = (item["profile"], item["control_mode"], item["artwork_id"], item["icon_code"],
               DEVICE_ARTWORK.get(NATIVE_DEVTYPE[item["device_type"]]))
        if key in first:
            twins[name] = first[key]
        else:
            first[key] = name
    return twins


# Kept for tiles already on a remote, not offered for new ones: Candle lamp is the Bulb screen
# (same type byte and picture) with fewer keys, and Button bot without a mode is a Studio-only
# variant of the bot, which the app always writes as Press (1) or Switch (2).
NATIVE_TYPES_NOT_OFFERED = frozenset({"CANDLE", "BOT"})


def native_type_picker_options() -> list[dict]:
    """List distinct types that fit the V48 local page write."""
    twins = native_type_twins()
    options = []
    for item in native_type_options():
        name = item["value"]
        if (name in NATIVE_TYPE_EQUIVALENTS or name in twins or name in NATIVE_TYPES_NOT_OFFERED
                or not native_device_type_supported(item["device_type"])):
            continue
        merged = [alias for alias, canonical in twins.items() if canonical == name]
        options.append(item | {
            # One card for several devices: named after what they have in common.
            "title": NATIVE_PROFILE_TITLES.get(item["profile"], item["title"]) if merged else item["title"],
            "equivalent_types": [alias for alias, canonical in NATIVE_TYPE_EQUIVALENTS.items()
                                 if canonical == name] + merged,
            "twin_types": merged,
        })
    return options


def native_profile_metadata(profile_name: str) -> dict:
    """Describe the visible Main/A-D positions for Remote Studio's layout preview."""
    profile_name = NATIVE_PROFILE_ALIASES.get(profile_name.upper(), profile_name.upper())
    profile = NATIVE_PROFILE_LAYOUTS[profile_name]
    positions = {index: name for name, index in TAG.items()}

    def describe(keys):
        keys = keys() if callable(keys) else keys
        return [{
            "index": int(item["keyIndex"]),
            "position": positions.get(int(item["keyIndex"]), ""),
            "function": int(item.get("keyFun", 0)),
            "label": (positions.get(int(item["keyIndex"]), f"Position {item['keyIndex']}")
                      if not item.get("cmd") else
                      custom_action_label(custom_action_name(int(item.get("keyFun", 0))))),
            "actionable": bool(item.get("cmd")),
        } for item in keys]

    main_keys = describe(profile["pages"][0])
    subpages = []
    for page_index in NATIVE_MENU_FUNCTIONS:
        raw_keys = profile["pages"].get(page_index, [])
        link_index = page_index - 1
        subpages.append({
            "index": page_index,
            "link_index": link_index,
            "link_position": positions[link_index],
            "link_function": native_menu_function(profile_name, page_index),
            "keys": describe(raw_keys),
        })
    return {
        "value": profile_name,
        "title": NATIVE_PROFILE_TITLES.get(profile_name, profile_name.replace("_", " ").title()),
        "control_mode": int(profile.get("control_mode", 0)),
        "artwork_id": NATIVE_PROFILE_ARTWORK.get(profile_name, 0),
        "number": bool(profile.get("number")),
        "pages": [0, *(item["index"] for item in subpages)],
        # Native key records use shared physical indexes. The profile provides their defaults.
        "main_positions": sorted(NATIVE_MAIN_POSITIONS),
        "main_keys": main_keys,
        "subpages": subpages,
    }

# User-facing building blocks for custom bridge remotes.  The main page uses the physical
# WoRWS key positions; submenu pages are compact lists whose keyIndex is assigned in display
# order.  Values are the official keyFun numbers, so the screen keeps native SwitchBot icons
# while Home Assistant receives a stable page/index identity.
CUSTOM_MAIN_BUTTONS = {
    "ON": (TAG["ON"], 5), "OFF": (TAG["OFF"], 6),
    "UP": (TAG["UP"], 300), "DOWN": (TAG["DOWN"], 301),
    "LEFT": (TAG["LEFT"], 303), "RIGHT": (TAG["RIGHT"], 302),
    "OK": (TAG["OK"], 11), "BACK": (TAG["BACK"], 11),
    "HOME": (TAG["HOME"], 100), "MUTE": (TAG["SOUNDOFF"], 132),
    "VOLUME_UP": (TAG["VOLADD"], 300), "VOLUME_DOWN": (TAG["VOLDEL"], 301),
    "CHANNEL_UP": (TAG["CHUP"], 60), "CHANNEL_DOWN": (TAG["CHDOWN"], 61),
}

CUSTOM_ACTION_FUNCTIONS = {
    "ON": 5, "OFF": 6, "PRESS": 11, "PAUSE": 22,
    "TEMP_UP": 60, "TEMP_DOWN": 61, "MORE": 100,
    "AUTO": 117, "MODE": 119, "NATURAL": 120, "SLEEP": 121,
    "BABY": 122, "VERTICAL_SWING": 123, "HORIZONTAL_SWING": 124,
    "LIGHT_MODE": 125, "GEAR": 126, "PET": 127, "HUMIDIFY": 128,
    "LEVEL_3": 129, "LEVEL_2": 130, "LEVEL_1": 131, "MUTE": 132,
    "LIGHT_ON": 133, "LIGHT_DIM": 134, "LIGHT_OFF": 135,
    "VERTICAL_30": 136, "VERTICAL_60": 137, "VERTICAL_90": 138,
    "VERTICAL_OFF": 139, "HORIZONTAL_30": 140, "HORIZONTAL_60": 141,
    "HORIZONTAL_90": 142, "HORIZONTAL_OFF": 143,
    **{f"SPEED_{index}": 143 + index for index in range(1, 10)},
    "BRIGHTER": 300, "DARKER": 301, "WARMER": 302, "COOLER": 303,
    "NIGHT": 311, "DAY": 312, "MIDNIGHT": 313, "SLEEP_LIGHT": 314,
    "READ": 315, "RELAX": 316, "EAT": 317, "FLASH": 318,
    "WHITE": 321, "WARM_WHITE": 322, "COLD_WHITE": 323,
    **{f"COLOR_{index}": 330 + index for index in range(1, 16)},
}

# A custom page is linked with the same functions as a stock Native page.
CUSTOM_PAGE_LINK_FUNCTIONS = NATIVE_MENU_FUNCTIONS

CUSTOM_ACTION_CATEGORIES = {
    **{name: "Power" for name in ("ON", "OFF", "PRESS", "PAUSE")},
    **{name: "Climate" for name in (
        "TEMP_UP", "TEMP_DOWN", "AUTO", "MODE", "NATURAL", "SLEEP", "BABY",
        "GEAR", "PET", "HUMIDIFY", "LEVEL_1", "LEVEL_2", "LEVEL_3", "MUTE",
    )},
    **{name: "Fan" for name in (
        "VERTICAL_SWING", "HORIZONTAL_SWING", "VERTICAL_30", "VERTICAL_60",
        "VERTICAL_90", "VERTICAL_OFF", "HORIZONTAL_30", "HORIZONTAL_60",
        "HORIZONTAL_90", "HORIZONTAL_OFF", *[f"SPEED_{index}" for index in range(1, 10)],
    )},
    **{name: "Lighting" for name in (
        "LIGHT_MODE", "LIGHT_ON", "LIGHT_DIM", "LIGHT_OFF", "BRIGHTER", "DARKER",
        "WARMER", "COOLER", "NIGHT", "DAY", "MIDNIGHT", "SLEEP_LIGHT", "READ",
        "RELAX", "EAT", "FLASH", "WHITE", "WARM_WHITE", "COLD_WHITE",
        *[f"COLOR_{index}" for index in range(1, 16)],
    )},
    "MORE": "Navigation",
}

CUSTOM_ACTION_HA_ICONS = {
    "ON": "mdi:power", "OFF": "mdi:power-off", "PRESS": "mdi:gesture-tap-button",
    "PAUSE": "mdi:pause", "TEMP_UP": "mdi:thermometer-plus",
    "TEMP_DOWN": "mdi:thermometer-minus", "AUTO": "mdi:autorenew",
    "MODE": "mdi:tune", "NATURAL": "mdi:weather-windy", "SLEEP": "mdi:sleep",
    "BABY": "mdi:baby-face-outline", "VERTICAL_SWING": "mdi:swap-vertical",
    "HORIZONTAL_SWING": "mdi:swap-horizontal", "LIGHT_MODE": "mdi:lightbulb-auto",
    "GEAR": "mdi:cog", "PET": "mdi:paw", "HUMIDIFY": "mdi:air-humidifier",
    "MUTE": "mdi:volume-mute", "LIGHT_ON": "mdi:lightbulb-on",
    "LIGHT_DIM": "mdi:brightness-6", "LIGHT_OFF": "mdi:lightbulb-off",
    "BRIGHTER": "mdi:brightness-7", "DARKER": "mdi:brightness-5",
    "WARMER": "mdi:weather-sunny", "COOLER": "mdi:snowflake",
    "NIGHT": "mdi:weather-night", "DAY": "mdi:white-balance-sunny",
    "READ": "mdi:book-open-page-variant", "RELAX": "mdi:sofa",
    "EAT": "mdi:silverware-fork-knife", "FLASH": "mdi:flash",
    "WHITE": "mdi:lightbulb", "WARM_WHITE": "mdi:lightbulb-on-50",
    "COLD_WHITE": "mdi:lightbulb-fluorescent-tube-outline", "MORE": "mdi:dots-horizontal",
}

CUSTOM_ACTION_DISPLAY_NAMES = {
    "COLOR_1": "Red", "COLOR_2": "Coral", "COLOR_3": "Orange",
    "COLOR_4": "Amber", "COLOR_5": "Yellow", "COLOR_6": "Lime",
    "COLOR_7": "Mint", "COLOR_8": "Green", "COLOR_9": "Turquoise",
    "COLOR_10": "Sky", "COLOR_11": "Cyan", "COLOR_12": "Azure",
    "COLOR_13": "Blue", "COLOR_14": "Violet", "COLOR_15": "Pink",
}


def custom_action_label(name: str) -> str:
    """Return a friendly categorized label for HA's native multi-select control."""
    if name.startswith("FUNCTION_") and name[9:].isdigit():
        return f"Device-specific · Function {name[9:]}"
    category = CUSTOM_ACTION_CATEGORIES.get(name, "Other")
    display_name = CUSTOM_ACTION_DISPLAY_NAMES.get(
        name, name.replace("_", " ").title()
    )
    return f"{category} · {display_name}"


# Position keys of curtains, roller shades and tilt blinds (the app's CurtainKeyHandler,
# RollerShadeKeyHandler, BlindTiltKeyHandler): the key's function is the position it moves to,
# 0-100 as SwitchBot counts it. Curtains and roller shades: 1300 + position (0 open, 100 closed).
# Tilt blinds: 1500 is 50 (slats open), 1600 + 2 * (100 - position) above it, 1700 + 2 * position
# below it (0 and 100 are closed down and up).
CURTAIN_POSITION_BASE = 1300
POSITION_PROFILES = frozenset({"CURTAIN", "ROLLER_SHADE", "BLIND_TILT"})
TILT_OPEN, TILT_UP_BASE, TILT_DOWN_BASE = 1500, 1600, 1700


def position_value(function: int | None) -> int | None:
    """The position a curtain, roller shade or tilt-blind key moves to, or None for other keys."""
    if type(function) is not int:
        return None
    if CURTAIN_POSITION_BASE <= function <= CURTAIN_POSITION_BASE + 100:
        return function - CURTAIN_POSITION_BASE
    if function == TILT_OPEN:
        return 50
    if TILT_UP_BASE <= function < TILT_DOWN_BASE and (function - TILT_UP_BASE) % 2 == 0:
        return 100 - (function - TILT_UP_BASE) // 2
    if TILT_DOWN_BASE <= function < TILT_DOWN_BASE + 100 and (function - TILT_DOWN_BASE) % 2 == 0:
        return (function - TILT_DOWN_BASE) // 2
    return None


def position_function(profile: str, position: int) -> int:
    """The key function that moves a curtain, roller shade or tilt blind to `position` (0-100)."""
    if type(position) is not int or not 0 <= position <= 100:
        raise ValueError("A position is a whole number from 0 to 100")
    if profile == "BLIND_TILT":
        if position == 50:
            return TILT_OPEN
        return (TILT_UP_BASE + 2 * (100 - position) if position > 50
                else TILT_DOWN_BASE + 2 * position)
    return CURTAIN_POSITION_BASE + position


def custom_action_function(name: str) -> int:
    """Resolve a friendly action name or a preserved device-specific function."""
    if name in CUSTOM_ACTION_FUNCTIONS:
        return CUSTOM_ACTION_FUNCTIONS[name]
    if name.startswith("FUNCTION_") and name[9:].isdigit():
        value = int(name[9:])
        if 0 <= value <= 0xFFFF:
            return value
    raise ValueError(f"unknown editable action {name!r}")


def custom_action_name(function: int) -> str:
    """Return a stable editable name without losing unknown native functions."""
    for name, value in CUSTOM_ACTION_FUNCTIONS.items():
        if value == function:
            return name
    return f"FUNCTION_{function}"


def normalize_main_buttons(value: object) -> dict[str, str]:
    """Normalize legacy main-button lists and the universal position map."""
    if isinstance(value, dict):
        result: dict[str, str] = {}
        for raw_position, raw_action in value.items():
            position = str(raw_position).upper()
            action = str(raw_action)
            if position not in TAG:
                raise ValueError(f"unknown main-page position {position!r}")
            custom_action_function(action)
            result[position] = action
        return result
    if isinstance(value, list):
        result = {}
        for raw_name in value:
            name = str(raw_name)
            if name not in CUSTOM_MAIN_BUTTONS:
                raise ValueError(f"unknown legacy main button {name!r}")
            index, function = CUSTOM_MAIN_BUTTONS[name]
            position = next(tag for tag, tag_index in TAG.items() if tag_index == index)
            result[position] = custom_action_name(function)
        return result
    return {}


def editable_layout_from_native_profile(device_type_name: str) -> dict:
    """Materialize any recovered native profile as an editable Main/A-D layout."""
    key = device_type_name.upper()
    profile_name = NATIVE_PROFILE_ALIASES.get(key)
    if profile_name is None:
        raise ValueError(f"unknown native layout {device_type_name!r}")
    profile = NATIVE_PROFILE_LAYOUTS[profile_name]
    positions = {value: name for name, value in TAG.items()}
    main: dict[str, str] = {}
    pages: dict[str, list[str]] = {}
    page_names: dict[str, str] = {}
    for raw_page, raw_keys in profile["pages"].items():
        page = int(raw_page)
        keys = raw_keys() if callable(raw_keys) else [dict(item) for item in raw_keys]
        if page == 0:
            for item in keys:
                if not item.get("cmd"):
                    continue
                position = positions.get(int(item["keyIndex"]))
                if position is not None:
                    main[position] = custom_action_name(int(item.get("keyFun", 0)))
            continue
        actions = [
            custom_action_name(int(item.get("keyFun", 0)))
            for item in keys
            if item.get("cmd")
        ]
        if actions:
            pages[str(page)] = actions
            page_names[str(page)] = (
                "Colors" if profile_name in {"BULB", "STRIP"} else f"Page {'ABCD'[page - 1]}"
            )
    return {
        "layout_version": 2,
        "main_buttons": main,
        "pages": pages,
        "page_names": page_names,
        "template": profile_name,
    }


def custom_action_ha_icon(name: str) -> str:
    """Return an MDI hint for an enriched Home Assistant event."""
    if name.startswith("COLOR_"):
        return "mdi:palette"
    if name.startswith("SPEED_"):
        return "mdi:fan-speed-3"
    if name.startswith("LEVEL_"):
        return "mdi:signal-cellular-2"
    return CUSTOM_ACTION_HA_ICONS.get(name, "mdi:remote")


def custom_native_layout(
    main_buttons: list[str] | dict[str, str], page_buttons: dict[int, list[str]],
    *, template: str | None = None, icon_only: dict[str, int] | None = None,
) -> dict[int, list[dict]]:
    """Build an editable layout using the selected stock screen profile."""
    template = template or "FAN"
    template = NATIVE_PROFILE_ALIASES.get(template.upper(), template.upper())
    profile = NATIVE_PROFILE_LAYOUTS.get(template)
    if profile is None or native_profile_device_type(template) is None:
        raise ValueError(f"unsupported native screen profile {template!r}")
    normalized_main = normalize_main_buttons(main_buttons)
    if "KATA" in normalized_main:
        raise ValueError("KATA is reserved for the Universal Remote")
    enabled_pages = {int(page) for page, actions in page_buttons.items() if actions}
    page_links = {}
    for page_index in enabled_pages:
        page_links[page_index] = native_menu_function(template, page_index)
    pages: dict[int, list[dict]] = {
        0: [
            _button(TAG[position], custom_action_function(action))
            for position, action in normalized_main.items()
            if not (
                position in "ABCD"
                and (ord(position) - ord("A") + 1) in enabled_pages
            )
        ]
    }
    for page_index in sorted(page_buttons):
        actions = page_buttons[page_index]
        if not actions:
            continue
        if len(actions) > 18:
            raise ValueError("a custom page can contain at most 18 buttons")
        for action in actions:
            custom_action_function(action)
        # Keep the profile's own key function for the on-screen submenu link.
        pages[0].append(_button(page_index - 1, page_links[page_index], actionable=False))
        pages[page_index] = [
            _button(index, custom_action_function(name))
            for index, name in enumerate(actions)
        ]
    # An A-D key that only shows a picture: the record of a page link, without a page behind it.
    for position, glyph in (icon_only or {}).items():
        if position not in ("A", "B", "C", "D"):
            raise ValueError("only an A-D key can show an icon without an action")
        if type(glyph) is not int or not 0 < glyph <= 0xFFFF:
            raise ValueError("choose a nonzero icon")
        if position in normalized_main or (ord(position) - ord("A") + 1) in enabled_pages:
            raise ValueError(f"key {position} already has an action or opens a page")
        pages[0].append(_button(TAG[position], glyph, actionable=False))
    if not pages[0]:
        raise ValueError("the custom main page must contain a button or a page link")
    return pages

# Real WoStrip/WoFloorLamp V2.1 main page, verified against StripKeyHandler.getKeyListMain.
# Commands include their 0x57 device-protocol prefix: these bytes are stored in the remote and
# later written verbatim to the native target when a physical button is pressed.
STRIP_MAIN_KEYS = [
    # (keyIndex, keyFun, cmd)
    (TAG["ON"], 5, [0x57, 0x0F, 0x49, 0x01, 0x01]),
    (TAG["OFF"], 6, [0x57, 0x0F, 0x49, 0x01, 0x02]),
    (TAG["UP"], 300, [0x57, 0x0F, 0x49, 0x01, 0x44, 0x00, 0x0A]),      # brighter
    (TAG["DOWN"], 301, [0x57, 0x0F, 0x49, 0x01, 0x44, 0x01, 0x0A]),     # darker
    (TAG["VOLADD"], 300, [0x57, 0x0F, 0x49, 0x01, 0x44, 0x00, 0x0A]),
    (TAG["VOLDEL"], 301, [0x57, 0x0F, 0x49, 0x01, 0x44, 0x01, 0x0A]),
    (TAG["A"], 321, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0xFF, 0xFF, 0xFF]),
    (TAG["B"], 323, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0xD2, 0xF0, 0xFF]),
    (TAG["C"], 322, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0xFF, 0xF0, 0xD2]),
    (TAG["D"], 330, None),
]
# Empty datasource entries are still serialized as placeholders. KATA is not part of this page.
STRIP_PLACEHOLDER_TAGS = [TAG["LEFT"], TAG["RIGHT"], TAG["OK"], TAG["BACK"], TAG["HOME"],
                          TAG["SOUNDOFF"], TAG["CHUP"], TAG["CHDOWN"]]

# WoStrip V2.1 page D. The app writes this second page after the main page; D on page 0 is a
# submenu link, not a device command. Acknowledging page 0 alone does not prove that the native
# model has been completely installed.
STRIP_COLOR_KEYS = [
    (331, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0xFF, 0x00, 0x00]),
    (332, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0xF4, 0x4A, 0x4A]),
    (333, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0xFF, 0x83, 0x48]),
    (334, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0xFD, 0xA1, 0x04]),
    (335, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0xFF, 0xF3, 0x30]),
    (336, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0x96, 0xED, 0x5D]),
    (337, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0x23, 0xFF, 0x91]),
    (338, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0x00, 0xFF, 0x38]),
    (339, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0x06, 0xFE, 0xDE]),
    (340, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0x37, 0xD9, 0xF4]),
    (341, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0x03, 0xA4, 0xFF]),
    (342, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0x03, 0x6A, 0xFF]),
    (343, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0x00, 0x38, 0xFF]),
    (344, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0x78, 0x4E, 0xF9]),
    (345, [0x57, 0x0F, 0x49, 0x01, 0x12, 0x64, 0xF4, 0x4A, 0xA7]),
]


def strip_light_keys() -> list[dict]:
    """Full page-0 key list for a WoStrip/WoFloorLamp remote (real keys + placeholders)."""
    keys = [{"keyIndex": i, "keyFun": f, "cmd": c} for (i, f, c) in STRIP_MAIN_KEYS]
    keys += [{"keyIndex": t, "keyFun": 0} for t in STRIP_PLACEHOLDER_TAGS]
    return keys


def strip_color_keys() -> list[dict]:
    """The fifteen colour commands on the official WoStrip page-D submenu."""
    return [
        {"keyIndex": index, "keyFun": key_fun, "cmd": cmd}
        for index, (key_fun, cmd) in enumerate(STRIP_COLOR_KEYS)
    ]

# getDeviceIconCode in the bundled SwitchBot app. Zero keeps the device-specific artwork.
# Nonzero wire values index the V48 artwork table after DSP row publication.
ICON = {
    "light": 1, "desklamp": 2, "floorlamp": 3, "ceilinglamp": 4,
    "strip": 5, "switch": 6, "bathtub": 7, "coffeemachine": 8,
    "socket": 9, "tv": 10, "boiler": 11, "heater": 12,
    "cooler": 13, "washer": 14, "fridge": 15, "cookware": 16,
    "pool": 17, "ventilator": 18, "device": 0,
    # Bytes 0x13 and 0x14 have no name in the app, but the V48 icon table draws roller blinds
    # and a garage for them, so Studio names them for what the firmware shows.
    "blinds": 19, "garage": 20,
}

# bleKeyType for UniversalBLE keys.
BLE_KEY_TYPE_UNIVERSAL = 6
IR_TRANSFER_PART_SIZE = 4096


# ---- builders ------------------------------------------------------------------------------


def build_status_poll() -> bytes:
    """Minimal status poll; device replies 4F2D... on notify."""
    return bytes([0x02])


def build_native_bind_sequence(
    *,
    device_type_name: str,
    remote_index: int,
    name: str,
    device_id: str,
    icon_name: str = "strip",
    control_mode: int = 0,
    event_remote_id: str | None = None,
    comm_key: tuple[int, bytes] | None = None,
) -> tuple[tuple[str, bytes], ...]:
    """Return every Native page for a Bridge remote, and a number tile's key."""
    pages = build_native_pages(
        device_type_name=device_type_name,
        remote_index=remote_index,
        name=name,
        device_id=device_id,
        icon_name=icon_name,
        control_mode=control_mode,
        event_remote_id=event_remote_id,
    )
    profile_name = NATIVE_PROFILE_ALIASES[device_type_name.upper()]
    page_indexes = tuple(NATIVE_PROFILE_LAYOUTS[profile_name]["pages"])
    page_stages = []
    for page_index, page in zip(page_indexes, pages, strict=True):
        if page_index == 0:
            stage = "bind_main"
        elif profile_name == "STRIP" and page_index == 4:
            stage = "bind_colors"
        else:
            stage = f"bind_page_{page_index}"
        page_stages.append((stage, page))
    return _with_comm_key(
        tuple(page_stages), number=bool(NATIVE_PROFILE_LAYOUTS[profile_name].get("number")),
        comm_key=comm_key, device_id=device_id,
    )


def device_type_bytes(device_type: int | bytes | bytearray) -> bytes:
    """Encode the one- or four-byte device type used by the official app."""
    if isinstance(device_type, (bytes, bytearray)):
        value = bytes(device_type)
    elif 0 <= device_type <= 0xFF:
        value = bytes([device_type])
    elif 0 <= device_type <= 0xFFFFFFFF:
        value = device_type.to_bytes(4, "big")
    else:
        raise ValueError("device type must fit in one or four bytes")
    if len(value) not in (1, 4):
        raise ValueError("device type must contain one or four bytes")
    return value


HID_PAIR_STATUS_COMMAND = b"\x0f\x63\x0e"


def build_hid_pair(device_id: str) -> bytes:
    """Start pairing for an installed HID profile. The acknowledgement only confirms start."""
    return b"\x0f\x62\x0e\x01" + id_to_bytes(device_id)


def build_hid_pair_status(device_id: str) -> bytes:
    """Read the firmware's current pairing result: idle, waiting, paired or expired."""
    return HID_PAIR_STATUS_COMMAND + id_to_bytes(device_id)


def new_hid_device_id(device_type: str, timestamp: int, taken: set[bytes]) -> str:
    """Generate the app's decimal instance/type/timestamp identifier."""
    type_digit = DEVTYPE[device_type] - DEVTYPE["APPLE_TV"]
    for instance in range(MAX_HID_REMOTES):
        identifier = f"{instance}{type_digit}{timestamp:010d}"
        if id_to_bytes(identifier) not in taken:
            return identifier
    raise ValueError("Could not allocate a HID profile ID. Try adding it again.")


def build_create(
    remote_index: int,
    device_type: int | bytes,
    control_type: int,
    control_mode: int,
    icon: int,
    device_id: str,
    name: str,
    ble_key_type: int,
    keys: list[dict],
    page_index: int = 0,
    big_endian: bool = True,
) -> bytes:
    """Create/bind one page of a remote (0F 62 06; assembleKeysByPage layout).

    keys: list of {keyIndex:int, keyFun:int, cmd:bytes|None}. When `cmd` is given it is an IR/raw
    code field (20 bytes + len, padded to 32); otherwise the 32-byte field holds keyFun.
    """
    name_bytes = bytearray(pad(name.encode("utf-8"), 64))
    name_bytes[63] = 0
    v = bytearray()
    v.append(remote_index & 0xFF)
    v += device_type_bytes(device_type)
    v += bytes([control_type & 0xFF, control_mode & 0xFF, icon & 0xFF])
    v += id_to_bytes(device_id)
    v += bytes(name_bytes)
    v += bytes([0x00, page_index & 0xFF, len(keys) & 0xFF])
    for k in keys:
        key_index = k["keyIndex"] & 0xFF
        if page_index == 0 and key_index == KATA_POSITION:
            raise ValueError("KATA is reserved for the Universal Remote")
        key_fun = k.get("keyFun", 0)
        cmd = k.get("cmd")
        if "field32" in k:
            field = bytes(k["field32"])
            if len(field) != 32:
                raise ValueError("key field must be exactly 32 bytes")
        elif cmd:
            field = pad(pad(bytes(cmd), 20) + bytes([len(cmd)]), 32)
        else:
            field = pad(s16(key_fun, big_endian), 32)
        v += bytes([key_index]) + s16(key_fun, big_endian) + bytes([k.get("key_type", ble_key_type) & 0xFF]) + field
    length = s16(len(v), big_endian)
    crc = s16(crc16_modbus(bytes(v)), big_endian)
    return bytes([0x0F, 0x62, 0x06]) + length + crc + bytes(v)


_PAGE_RECORD_SIZE = 36  # position, function (2), kind, 32-byte field


def page_record_count(plaintext: bytes) -> int | None:
    """The number of key records in a `0F 62 06` page write, or None for any other command.

    The header before the records holds a one- or four-byte device type, so the count byte is
    found where the rest of the body is exactly that many 36-byte records.
    """
    if bytes(plaintext[:3]) != b"\x0f\x62\x06" or len(plaintext) < 7:
        return None
    body = plaintext[7:]
    for type_length in (1, 4):
        index = type_length + 81
        if index < len(body) and len(body) == index + 1 + _PAGE_RECORD_SIZE * body[index]:
            return body[index]
    return None


def refused_empty_pages(plaintexts: list[bytes] | tuple[bytes, ...]) -> list[int]:
    """Positions of page writes with no keys that the remote must not receive.

    The screen list writes a page without keys at the position equal to its slot byte, whatever
    row is there (DSP 0x2002153d), so after a reorder it overwrites another remote's row; that
    hid a remote and shifted every tile by one. The one empty page that is safe is the header of
    a new IR remote, which goes at the end of the list and is followed at once by the IR sync start
    (`0F 62 0C <count> 01`) of the same install.
    """
    refused = []
    for index, plaintext in enumerate(plaintexts):
        if page_record_count(plaintext) != 0:
            continue
        following = bytes(plaintexts[index + 1]) if index + 1 < len(plaintexts) else b""
        if following[:3] == b"\x0f\x62\x0c" and following[4:5] == b"\x01":
            continue
        refused.append(index)
    return refused


def rewrite_native_page_control_mode(packet: bytes, control_mode: int) -> bytes:
    """Change only the screen profile byte in a valid native 0F6206 page packet."""
    if not 0 <= control_mode <= 0xFF:
        raise ValueError("control mode must fit in one byte")
    if len(packet) < 90 or packet[:3] != b"\x0f\x62\x06":
        raise ValueError("expected a complete 0F6206 page packet")
    body = bytearray(packet[7:])
    declared_length = int.from_bytes(packet[3:5], "big")
    expected_crc = int.from_bytes(packet[5:7], "big")
    if declared_length != len(body) or crc16_modbus(body) != expected_crc:
        raise ValueError("the saved 0F6206 page packet has an invalid length or CRC")
    if body[1] == 0 and len(body) >= 5:
        device_type_length = 4
    else:
        device_type_length = 1
    mode_offset = 1 + device_type_length + 1
    if len(body) <= mode_offset:
        raise ValueError("the saved page packet has no control mode field")
    body[mode_offset] = control_mode
    crc = crc16_modbus(body).to_bytes(2, "big")
    return packet[:5] + crc + bytes(body)


def rewrite_native_page_icon(packet: bytes, icon: int) -> bytes:
    """Change only the wire icon byte and CRC in a native page packet."""
    if not 0 <= icon <= 0xFF:
        raise ValueError("icon must fit in one byte")
    if len(packet) < 90 or packet[:3] != b"\x0f\x62\x06":
        raise ValueError("expected a complete 0F6206 page packet")
    body = bytearray(packet[7:])
    declared_length = int.from_bytes(packet[3:5], "big")
    expected_crc = int.from_bytes(packet[5:7], "big")
    if declared_length != len(body) or crc16_modbus(body) != expected_crc:
        raise ValueError("the saved 0F6206 page packet has an invalid length or CRC")
    device_type_length = 4 if body[1] == 0 and len(body) >= 5 else 1
    icon_offset = 1 + device_type_length + 2
    if len(body) <= icon_offset:
        raise ValueError("the saved page packet has no icon field")
    body[icon_offset] = icon
    crc = crc16_modbus(body).to_bytes(2, "big")
    return packet[:5] + crc + bytes(body)


def build_hid_edit_page(
    *, remote_index: int, device_type_name: str, device_id: str, name: str,
    keys: list[dict], page_index: int = 0, icon: int = 0,
) -> bytes:
    """Official getHidEditKeysCmd records: HID usage or uploaded custom IR name.

    IR names reference separately uploaded transferZipData(type=3) payloads.
    This builder neither uploads those payloads nor changes the existing HID bond.
    """
    device_type = DEVTYPE.get(device_type_name.upper())
    if device_type not in (0xF0, 0xF1, 0xF2, 0xF3):
        raise ValueError("expected a HID device type")
    if not 0 <= page_index <= 4 or len(keys) > (18 if page_index == 0 else 15):
        raise ValueError("invalid HID page or button count")
    records = []
    indexes = set()
    for key in keys:
        index = int(key["index"])
        if not 0 <= index <= (18 if page_index == 0 else 14) or index in indexes:
            raise ValueError("invalid or duplicate button position")
        indexes.add(index)
        if "ir_name" in key:
            ir_name = str(key["ir_name"])
            encoded = ir_name.encode("utf-8")
            if not encoded or len(encoded) > 31 or "/" in ir_name or "\x00" in ir_name:
                raise ValueError("IR key name must be 1–31 UTF-8 bytes without slash or NUL")
            function = int(key.get("function", 0x07D3))
            if not 1 <= function <= 0xFFFF:
                raise ValueError("IR button icon function must be nonzero and fit in two bytes")
            key_type, field = 2, pad(encoded, 32)
        else:
            usage = bytes(key["hid_usage"])
            if len(usage) != 2:
                raise ValueError("HID usage must contain two bytes")
            function, key_type, field = int.from_bytes(usage, "big"), 6, pad(usage, 32)
        records.append({"keyIndex": index, "keyFun": function, "key_type": key_type, "field32": field})
    return build_create(
        remote_index=remote_index, device_type=device_type, control_type=CTRL_HID,
        control_mode=0, icon=icon, device_id=device_id, name=name,
        ble_key_type=6, keys=records, page_index=page_index,
    )


def build_hid_ir_transfer(*, device_id: str, key_name: str, code: bytes) -> tuple[tuple[str, bytes, frozenset[int]], ...]:
    """Named custom IR upload from official HID editor (transfer type 3).

    Code is the decompressed codeToHex payload, not a bank offset or gzip/base64 text.
    The device acknowledges these transfers like the captured full-bank transfer: initialise
    answers ``10 00`` (accepted here alongside ``01``), parts and finish answer ``00`` or ``01``.
    Requiring ``01`` everywhere rejected a healthy first step. Storage is checked up front
    (``0F 63 06``), so a ``10`` is not mistaken for a full remote.
    """
    encoded = key_name.encode("utf-8")
    if not encoded or len(encoded) > 31 or "/" in key_name or "\x00" in key_name:
        raise ValueError("IR key name must be 1–31 UTF-8 bytes without slash or NUL")
    return build_ir_transfer_sequence(
        id_to_bytes(device_id), code, data_type=3, transfer_name=key_name
    )


def build_delete_native_key(
    *, remote_index: int, device_type: int, device_id: bytes, page: int, index: int,
) -> bytes:
    """Clear one key with V48 0F 62 04 01.

    ARM 33c4 encodes page*20 + index. DSP 20022533 clears that key record.
    """
    if not 0 <= remote_index < MAX_REMOTE_SLOTS or not 0 <= device_type <= 0xFF:
        raise ValueError("invalid native remote slot or device type")
    if len(device_id) != 11 or not 0 <= page <= 4 or not 0 <= index < 20:
        raise ValueError("invalid native remote ID or key position")
    return (
        bytes([0x0F, 0x62, 0x04, 1, remote_index, device_type, CTRL_NATIVE])
        + device_id + bytes([page, index])
    )


def build_delete_hid_keys(*, remote_index: int, device_type_name: str, device_id: str) -> bytes:
    """Official getDeleteHIDKeysCmd(page=255), preserving the remote entry/bond."""
    device_type = DEVTYPE.get(device_type_name.upper())
    if device_type not in (0xF0, 0xF1, 0xF2, 0xF3):
        raise ValueError("expected a HID device type")
    return bytes([0x0F, 0x62, 0x04, 1, remote_index, device_type, CTRL_HID]) + id_to_bytes(device_id) + b"\xff\xff"


def build_delete(
    remote_index: int,
    device_type: int | bytes,
    control_type: int,
    device_id: str,
) -> bytes:
    """Delete a remote (0F 62 04 02; deleteDeviceByIdBin).

    Layout: 0F 62 04 02 <remoteIndex> <devType> <ctrlType> <deviceID 11B reversed>.
    """
    compact = device_id.replace(":", "").replace("-", "")
    # Cloud IR remotes use an opaque 11-byte remoteID, while BLE/native targets use a
    # six-byte MAC reversed and padded to the same field width.
    device_id_bytes = bytes.fromhex(compact) if len(compact) == 22 else id_to_bytes(device_id)
    return (
        bytes([0x0F, 0x62, 0x04, 0x02, remote_index & 0xFF])
        + device_type_bytes(device_type)
        + bytes([control_type & 0xFF])
        + device_id_bytes
    )


def sort_id_kind(control_type: int) -> int:
    """How V48 finds a row for the order command: 1 = by the 11-byte id, 0 = by the 6-byte MAC.

    Always by the id. By MAC the DSP takes the first row with that address, so rows that share one
    (native profiles on one bridge) leave all but one with a stale slot: a duplicate and a gap
    in the list, and every tile below the gap opens its neighbour. The ARM side ignores the byte.
    """
    return 1


def build_sort_devices(rows: list[tuple[int, int, int, bytes]]) -> bytes:
    """The official ``sortDevice`` command, `0F 62 0A`: the complete order of the device table.

    ``rows`` is one ``(new_slot, device_type, control_type, id11)`` per installed remote, every row
    exactly once, with the new slots forming 0..n-1. ARM ``0x3930`` checks the length and CRC and that
    the count equals the number of installed remotes, then ``0x58ac`` moves each matching entry
    (matched by its full id) to its new slot; DSP ``0x20020d94`` sets the same slot in its rows
    (matched by the full id, whatever the type). A partial or repeated list would leave
    duplicates, so it is refused here.
    """
    count = len(rows)
    if not 2 <= count <= MAX_REMOTE_SLOTS:
        raise ValueError("a reorder needs between 2 and 25 remotes")
    if sorted(row[0] for row in rows) != list(range(count)):
        raise ValueError("the new slots must be each of 0..n-1 exactly once")
    if len({bytes(row[3]) for row in rows}) != count:
        raise ValueError("two remotes carry the same id, so their order cannot be set")
    body = bytearray([count])
    for slot, device_type, control_type, identifier in rows:
        if len(identifier) != 11 or not 0 <= device_type <= 0xFF:
            raise ValueError("each remote needs a one-byte device type and an 11-byte id")
        body += bytes([slot, device_type, sort_id_kind(control_type)]) + bytes(identifier)
    return b"\x0f\x62\x0a" + s16(len(body)) + s16(crc16_modbus(bytes(body))) + bytes(body)


def build_rename(
    *, remote_index: int, device_type: int | bytes, control_type: int,
    device_id: bytes, name: str,
) -> bytes:
    """Rename an existing remote (official app's ``changeBleDeviceName`` command)."""
    if len(device_id) != 11:
        raise ValueError("device id must be exactly 11 bytes")
    name_bytes = bytearray(pad(name.encode("utf-8"), 64))
    name_bytes[63] = 0
    return (
        bytes([0x0F, 0x62, 0x07, remote_index & 0xFF])
        + device_type_bytes(device_type)
        + bytes([control_type & 0xFF])
        + device_id
        + bytes(name_bytes)
    )


def build_ir_empty_remote(
    *, remote_index: int, device_type: int, remote_id: bytes, name: str, icon: int = 0
) -> bytes:
    """Create the header-only IR remote written before the official sync transaction."""
    if len(remote_id) != 11:
        raise ValueError("IR remote id must be exactly 11 bytes")
    name_bytes = bytearray(pad(name.encode("utf-8"), 64))
    name_bytes[63] = 0
    body = (
        bytes([remote_index & 0xFF, device_type & 0xFF, CTRL_IR, 0, icon & 0xFF])
        + remote_id
        + bytes(name_bytes)
        + b"\x00\x00\x00"
    )
    return (
        b"\x0f\x62\x06"
        + s16(len(body))
        + s16(crc16_modbus(body))
        + body
    )


def build_ir_sync(remote_count: int, phase: int) -> bytes:
    """Build the official 0F620C IR sync boundary (phase 1=start, 3=end)."""
    if phase not in (1, 3):
        raise ValueError("IR sync phase must be 1 (start) or 3 (end)")
    return bytes([0x0F, 0x62, 0x0C, remote_count & 0xFF, phase])


def build_ir_transfer_sequence(
    remote_id: bytes,
    code_bank: bytes,
    *,
    data_type: int = 0,
    transfer_name: str = "",
) -> tuple[tuple[str, bytes, frozenset[int]], ...]:
    """Build the 0F6201/02/03 transfer recovered from the official application.

    The WoRWS wire acknowledgements for these three commands differ from normal command
    acknowledgements: the captured successful transfer returned 10 00 for initialise and
    00 00 (the part number) for part zero.  Accept those values alongside firmware variants
    that return the usual 01 status.
    """
    if len(remote_id) != 11:
        raise ValueError("IR remote id must be exactly 11 bytes")
    if not code_bank:
        raise ValueError("IR code bank must not be empty")
    name = bytearray(pad(transfer_name.encode("utf-8"), 32))
    name[31] = 0
    total_len = len(code_bank).to_bytes(4, "big")
    parts = [
        code_bank[offset:offset + IR_TRANSFER_PART_SIZE]
        for offset in range(0, len(code_bank), IR_TRANSFER_PART_SIZE)
    ]
    commands: list[tuple[str, bytes, frozenset[int]]] = [
        (
            "ir_transfer_init",
            b"\x0f\x62\x01" + remote_id + bytes([data_type & 0xFF]) + bytes(name) + total_len,
            frozenset({0x01, 0x10}),
        )
    ]
    for index, part in enumerate(parts):
        commands.append(
            (
                f"ir_transfer_part_{index}",
                b"\x0f\x62\x02" + s16(index) + s16(crc16_modbus(part)) + part,
                frozenset({0x00, 0x01}),
            )
        )
    commands.append(
        (
            "ir_transfer_finish",
            b"\x0f\x62\x03"
            + s16(len(parts))
            + total_len
            + s16(crc16_modbus(code_bank)),
            frozenset({0x00, 0x01}),
        )
    )
    return tuple(commands)


def studio_pages_from_packets(packets: tuple[bytes, ...]) -> list[dict]:
    """Describe validated IR pages without discarding code-bank references."""
    positions = {value: key for key, value in TAG.items()}
    pages = []
    for packet in packets:
        rewrite_ir_page(packet, remote_index=packet[7], name="")
        body = packet[7:]
        page = body[81]
        buttons = []
        for offset in range(83, len(body), 36):
            record = body[offset:offset + 36]
            # Type 4 records navigate between pages; they are not presses sent to a device.
            if record[3] == 4 or (page == 0 and record[0] == KATA_POSITION):
                continue
            index = record[0]
            function = int.from_bytes(record[1:3], "big")
            buttons.append({
                "index": index, "function": function,
                "label": positions.get(index, f"Function {function}") if page == 0
                else f"Function {function}",
            })
        pages.append({"index": page, "name": "Main" if page == 0 else f"Page {page}", "buttons": buttons})
    return pages


def rewrite_ir_page(
    packet: bytes, *, remote_index: int, name: str, icon: int | None = None
) -> bytes:
    """Validate an IR page and rewrite its slot, name and optional icon with a fresh CRC."""
    if len(packet) < 90 or packet[:3] != b"\x0f\x62\x06":
        raise ValueError("invalid IR page packet")
    body_len = int.from_bytes(packet[3:5], "big")
    body = bytearray(packet[7:])
    if body_len != len(body) or crc16_modbus(body) != int.from_bytes(packet[5:7], "big"):
        raise ValueError("IR page length or CRC is invalid")
    if body[2] != CTRL_IR or len(body) != 83 + 36 * body[82]:
        raise ValueError("IR page body layout is invalid")
    body[0] = remote_index & 0xFF
    if icon is not None:
        body[4] = icon & 0xFF
    name_bytes = bytearray(pad(name.encode("utf-8"), 64))
    name_bytes[63] = 0
    body[16:80] = name_bytes
    return (
        b"\x0f\x62\x06"
        + s16(len(body))
        + s16(crc16_modbus(body))
        + bytes(body)
    )


def build_ir_pages(
    *,
    remote_index: int,
    device_type: int,
    remote_id: bytes,
    name: str,
    key_map: list[tuple[int, int, int]],
    icon: int = 0,
    max_pages: int = 5,
) -> tuple[bytes, ...]:
    """Build generic WoRWS IR pages from ``(keyFun, offset, length)`` entries.

    The official app uses the same 83-byte page header and 36-byte key records.  A key
    record references a slice of the separately uploaded code bank; it does not embed the
    IR payload.  WoRWS supports up to five pages with eighteen screen positions each.
    """
    if len(remote_id) != 11:
        raise ValueError("IR remote id must be exactly 11 bytes")
    if not key_map:
        raise ValueError("IR key map must not be empty")
    if len(key_map) > max_pages * 18:
        raise ValueError("IR key map contains more than 90 displayable keys")
    name_bytes = bytearray(pad(name.encode("utf-8"), 64))
    name_bytes[63] = 0
    pages: list[bytes] = []
    for page_index, first in enumerate(range(0, len(key_map), 18)):
        page_keys = key_map[first:first + 18]
        positions = EDITABLE_MAIN_POSITIONS if page_index == 0 else range(18)
        body = bytearray(
            bytes([
                remote_index & 0xFF,
                device_type & 0xFF,
                CTRL_IR,
                0,
                icon & 0xFF,
            ])
            + remote_id
            + bytes(name_bytes)
            + bytes([0, page_index & 0xFF, len(page_keys) & 0xFF])
        )
        for key_index, (key_fun, offset, length) in zip(positions, page_keys):
            if not 0 <= key_fun <= 0xFFFF:
                raise ValueError("IR key function must fit in two bytes")
            if not 0 <= offset <= 0xFFFFFFFF or not 0 < length <= 0xFFFF:
                raise ValueError("IR code-bank reference is out of range")
            body += (
                bytes([key_index])
                + s16(key_fun)
                + b"\x01"
                + offset.to_bytes(4, "big")
                + s16(length)
                + bytes(26)
            )
        pages.append(
            b"\x0f\x62\x06"
            + s16(len(body))
            + s16(crc16_modbus(body))
            + bytes(body)
        )
    return tuple(pages)


# ---- IR TV pages, as the official app lays them out (urc-bundle.js, the TV key handler) -----
#
# A cloud key map names its keys with the app's own ids (Power = 11, Volume up = 9, ...). The
# remote does not look those ids up: it finds a key by the firmware function id the app writes
# next to the screen position (Power = 105, Volume up = 15, ...), and the main page puts each
# default key on its own position (Power on ON and OFF, Volume up on VOLADD, ...). The other
# keys go to four sub-pages, opened from the A-D soft keys, in the order of the key map.
TV_REMOTE_TYPES = (2, 16)
_TV_FUNCTION = {
    9: 15, 1: 16, 3: 17, 7: 18, 5: 13, 11: 105, 13: 19, 39: 12,
    15: 41, 17: 42, 19: 43, 21: 44, 23: 45, 25: 46, 27: 47, 29: 48, 31: 49,
    51: 200, 53: 201, 55: 202, 30: 203, 34: 21, 40: 22, 46: 23, 44: 24, 32: 25, 36: 26,
    38: 27, 42: 28, 57: 114, 22: 211, 24: 212, 26: 213, 28: 214, 18: 220, 2: 221, 4: 222,
    50: 223, 6: 224, 20: 109, 10: 101, 12: 102, 14: 103, 16: 104, 48: 111, 8: 106,
    45: 7, 47: 8, 43: 9, 49: 10, 41: 11,
}
_TV_MAIN_POSITION = {
    11: TAG["ON"], 3: TAG["CHUP"], 7: TAG["CHDOWN"], 9: TAG["VOLADD"], 1: TAG["VOLDEL"],
    13: TAG["SOUNDOFF"], 5: TAG["HOME"], 39: TAG["BACK"], 45: TAG["LEFT"], 47: TAG["RIGHT"],
    43: TAG["UP"], 49: TAG["DOWN"], 41: TAG["OK"],
}
_TV_SUBPAGE_KEYS = {
    1: (15, 17, 19, 21, 23, 25, 27, 29, 31, 51, 53, 55, 30),
    2: (32, 34, 40, 36, 38, 44, 46, 42),
    3: (22, 24, 26, 28, 57),
    4: (6, 18, 2, 20, 4, 50, 10, 12, 14, 16, 48, 8),
}
# The keys whose presence switches the A, B and C soft keys on (the digits without the
# three-code key, playback, inputs).
_TV_SOFT_KEYS = {
    TAG["A"]: (15, 17, 19, 21, 23, 25, 27, 29, 31, 51, 53, 55),
    TAG["B"]: (36, 32, 34, 40, 38, 42, 44, 46),
    TAG["C"]: (57, 22, 24, 26, 28),
}
_TV_SOFT_FUNCTION = {TAG["A"]: 39, TAG["B"]: 20, TAG["C"]: 210, TAG["D"]: 100}
_TV_POWER = 11
_TV_MAIN_KEYS = tuple(_TV_MAIN_POSITION)


def build_tv_pages(
    *,
    remote_index: int,
    device_type: int,
    remote_id: bytes,
    name: str,
    key_map: list[tuple[int, int, int]],
    icon: int = 0,
    custom_keys: frozenset[str] = frozenset(),
    learned_keys: tuple[tuple[str, str], ...] = (),
) -> tuple[bytes, ...]:
    """Build the pages the official app writes for an IR TV from a cloud key map.

    ``key_map`` holds ``(key id, offset, length)``; a key listed in ``custom_keys`` was uploaded
    on its own and is referenced by name. Power is written twice, on ON and on OFF, the way
    the app does. The soft keys A-D show only the sub-pages that have keys. ``learned_keys`` are
    the account's ``keyDetail`` entries as ordered ``(keyName, keyType)``: a learned default key
    that the key map lacks goes to its own page, and a free-named ("text") key to page 4.
    """
    if len(remote_id) != 11:
        raise ValueError("IR remote id must be exactly 11 bytes")
    name_bytes = bytearray(pad(name.encode("utf-8"), 64))
    name_bytes[63] = 0

    def block(key: int, start: int, length: int) -> tuple[int, bytes]:
        if str(key) in custom_keys:
            label = str(key).encode("utf-8")[:31]
            return 2, label.ljust(32, b"\0")
        if not 0 <= start <= 0xFFFFFFFF or not 0 < length <= 0xFFFF:
            raise ValueError("IR code-bank reference is out of range")
        return 1, (start.to_bytes(4, "big") + length.to_bytes(2, "big")).ljust(32, b"\0")

    def record(position: int, function: int, kind: int, payload: bytes = b"") -> bytes:
        return bytes([position]) + function.to_bytes(2, "big") + bytes([kind]) + payload.ljust(32, b"\0")

    keys = [entry for entry in key_map if entry[0] in _TV_FUNCTION]
    learned = [(str(name), str(key_type)) for name, key_type in learned_keys]
    present = {entry[0] for entry in keys}
    present |= {int(name) for name, _type in learned if name.isdigit() and int(name) in _TV_FUNCTION}
    has_power = (_TV_POWER in present or str(_TV_POWER) in custom_keys
                 or (str(_TV_POWER), "key") in learned)
    pages: list[bytes] = []
    for page in range(5):
        records: list[bytes] = []
        placed: set[str] = set()
        wanted = _TV_MAIN_KEYS if page == 0 else _TV_SUBPAGE_KEYS[page]
        for key, start, length in keys:
            if key == _TV_POWER and has_power:
                continue
            if key not in wanted:
                continue
            kind, payload = block(key, start, length)
            position = _TV_MAIN_POSITION[key] if page == 0 else len(records)
            records.append(record(position, _TV_FUNCTION[key], kind, payload))
            placed.add(str(key))
        for name, key_type in learned:
            # The app's keyDetail loop: keys the key map did not place on this page.
            if name in placed:
                continue
            number = int(name) if name.isdigit() else None
            is_default = number in _TV_FUNCTION
            label = name.encode("utf-8")[:31]
            if page == 4:
                if len(records) < 15 and (key_type == "text" or not is_default):
                    records.append(record(len(records), 115, 2, label))
                    placed.add(name)
            elif is_default and number in wanted and number != _TV_POWER:
                position = _TV_MAIN_POSITION[number] if page == 0 else len(records)
                records.append(record(position, _TV_FUNCTION[number], 2, label))
                placed.add(name)
        if page == 0:
            for position in (TAG["A"], TAG["B"], TAG["C"], TAG["D"]):
                if position == TAG["D"]:
                    shown = any(key in present for key in _TV_SUBPAGE_KEYS[4]) or any(
                        key_type == "text" or not (name.isdigit() and int(name) in _TV_FUNCTION)
                        for name, key_type in learned)
                else:
                    shown = any(key in present for key in _TV_SOFT_KEYS[position])
                # The app puts the soft key's own function id in the first two payload bytes.
                function = _TV_SOFT_FUNCTION[position]
                records.append(record(position, function, 4 if shown else 254,
                                      function.to_bytes(2, "big")))
            if has_power:
                power = next((entry for entry in keys if entry[0] == _TV_POWER), None)
                kind, payload = block(*(power or (_TV_POWER, 0, 1)))
                for position in (TAG["ON"], TAG["OFF"]):
                    records.append(record(position, _TV_FUNCTION[_TV_POWER], kind, payload))
        elif not records:
            continue
        body = bytes([remote_index & 0xFF, device_type & 0xFF, CTRL_IR, 0, icon & 0xFF]) \
            + remote_id + bytes(name_bytes) + bytes([0, page, len(records)]) + b"".join(records)
        pages.append(b"\x0f\x62\x06" + s16(len(body)) + s16(crc16_modbus(body)) + body)
    return tuple(pages)


# V48 ARM slot table at cd34() + 0x24 has 25 device records.
MAX_REMOTE_SLOTS = 25
# Category limits used by the SwitchBot app. HID is also counted among the BLE devices.
MAX_IR_REMOTES = 10
MAX_BLE_REMOTES = 15
MAX_HID_REMOTES = 3


def remaining_remote_slots(installed: int) -> int:
    return max(0, MAX_REMOTE_SLOTS - installed)


def remaining_remote_kind_slots(table, control_type: int) -> int:
    """Apply the shared device-table limit and the relevant category limits."""
    free = remaining_remote_slots(len(table))
    counts = Counter(row[2] for row in table)
    if control_type == CTRL_IR:
        return min(free, max(0, MAX_IR_REMOTES - counts[CTRL_IR]))
    if control_type in (CTRL_NATIVE, CTRL_HID):
        free = min(free, max(0, MAX_BLE_REMOTES - counts[CTRL_NATIVE] - counts[CTRL_HID]))
        if control_type == CTRL_HID:
            free = min(free, max(0, MAX_HID_REMOTES - counts[CTRL_HID]))
    return free


def require_remote_slot(installed: int) -> None:
    if not remaining_remote_slots(installed):
        raise ValueError("The Universal Remote has no free device slots.")


def parse_added_devices(raw: bytes) -> list[tuple[int, int, int, bytes]]:
    """Parse the unencrypted 0F 63 07 response into 14-byte table entries."""
    if len(raw) < 9 or raw[:4] != b"\x01\x00\x00\x00":
        raise ValueError(f"unexpected device-table response header: {raw.hex()}")
    body_length = int.from_bytes(raw[4:6], "big")
    body = raw[8:8 + body_length]
    if len(body) != body_length:
        raise ValueError("truncated device-table response")
    count = body[0]
    items: list[tuple[int, int, int, bytes]] = []
    offset = 1
    for _ in range(count):
        # Newer SwitchBot products use a four-byte device type beginning with 00;
        # legacy products use one byte.  The remainder of each table record is fixed.
        type_length = 4 if offset + 4 <= len(body) and body[offset + 1] == 0 else 1
        record_length = 1 + type_length + 1 + 11
        entry = body[offset:offset + record_length]
        if len(entry) != record_length:
            raise ValueError("truncated device-table entry")
        device_type = int.from_bytes(entry[1:1 + type_length], "big")
        control_offset = 1 + type_length
        items.append((entry[0], device_type, entry[control_offset], entry[control_offset + 1:]))
        offset += record_length
    if offset != len(body):
        raise ValueError(
            f"device-table count/length mismatch: count={count}, body_length={len(body)}"
        )
    return items


def parse_device_appearances(
    raw: bytes, control_types: tuple[int, ...] | None = None
) -> dict[tuple[int, int, bytes], tuple[int, int]]:
    """Read V48 0F6305 model modes and icons, keyed by slot, type and ID.

    Native entries by default; ``control_types`` picks other transports (HID, IR) instead.
    """
    if len(raw) < 9 or raw[:4] != b"\x01\x00\x00\x00":
        raise ValueError("Unexpected device details response header")
    length = int.from_bytes(raw[4:6], "big")
    if length != len(raw) - 8 or length != 1 + raw[8] * 80:
        raise ValueError("Incomplete or malformed device details response")
    appearances = {}
    for offset in range(9, len(raw), 80):
        slot, device_type, control_type, mode, icon = raw[offset:offset + 5]
        if control_type in (control_types or (CTRL_NATIVE,)):
            identity = (slot, device_type, raw[offset + 5:offset + 16])
            if identity in appearances:
                raise ValueError("Duplicate Native entry in device details")
            appearances[identity] = (mode, icon)
    return appearances


def build_set_state_ac(temp: int, mode: int, fan: int, power_on: bool) -> bytes:
    """AC set-state (0F 41 02): draws temperature/mode/fan on the remote's screen.

    Field semantics are the appliance's AC model; exposed for the documented AC use-case. For a
    non-AC editable remote the screen is driven by the remote's own page, not this command.
    """
    return bytes([0x0F, 0x41, 0x02, temp & 0xFF, mode & 0xFF, fan & 0xFF, 0x01 if power_on else 0x00])


def default_universal_keys() -> list[dict]:
    """A sensible default UniversalBLE (HID) key set (ON/OFF/UP/DOWN/OK)."""
    return [
        {"keyIndex": TAG["ON"], "keyFun": TAG["ON"]},
        {"keyIndex": TAG["OFF"], "keyFun": TAG["OFF"]},
        {"keyIndex": TAG["UP"], "keyFun": TAG["UP"]},
        {"keyIndex": TAG["DOWN"], "keyFun": TAG["DOWN"]},
        {"keyIndex": TAG["OK"], "keyFun": TAG["OK"]},
    ]


def build_remote(
    device_type_name: str,
    remote_index: int,
    name: str,
    device_id: str,
    icon_name: str = "light",
    buttons: list[str] | None = None,
    control_mode: int = 0,
) -> bytes:
    """Build a create command for either a HID or a native-device remote by type name.

    HID types (UNIVERSAL_BLE/GOOGLE_TV/FIRE_TV/APPLE_TV): controlType 4, keyFun keys, needs a
    prior HID-pair. Native types use controlType 0 and point at the fake-device add-on MAC.
    """
    key = device_type_name.upper()
    icon = ICON.get(icon_name.lower(), 1)
    if key in NATIVE_DEVTYPE:
        return build_native_pages(
            device_type_name=key, remote_index=remote_index, name=name,
            device_id=device_id, icon_name=icon_name, control_mode=control_mode,
        )[0]
    if key in DEVTYPE:
        names = buttons or ["ON", "OFF", "UP", "DOWN", "OK"]
        keys = [
            {"keyIndex": TAG[name], "keyFun": TAG[name]}
            for name in names if name in TAG and name != "KATA"
        ]
        return build_create(
            remote_index=remote_index, device_type=DEVTYPE[key],
            control_type=CTRL_HID, control_mode=control_mode, icon=icon,
            device_id=device_id, name=name, ble_key_type=BLE_KEY_TYPE_UNIVERSAL, keys=keys,
        )
    raise ValueError(f"unknown device_type {device_type_name!r}")


def build_native_pages(
    *,
    device_type_name: str,
    remote_index: int,
    name: str,
    device_id: str,
    icon_name: str = "light",
    control_mode: int = 0,
    event_remote_id: str | None = None,
) -> tuple[bytes, ...]:
    """Build every 0F6206 page written by the app for a supported native device.

    Layouts and page numbers mirror the app's native BleKeyHandlerFactory handlers.
    """
    key = device_type_name.upper()
    if key not in NATIVE_PROFILE_ALIASES:
        raise ValueError(f"unknown native layout {key!r}")
    if not native_device_type_supported(key):
        raise ValueError("WoRWS local page writes require a one-byte native device type")
    profile_name = NATIVE_PROFILE_ALIASES[key]
    profile = NATIVE_PROFILE_LAYOUTS[profile_name]
    effective_control_mode = int(profile.get("control_mode", control_mode))
    common = {
        "remote_index": remote_index,
        "device_type": NATIVE_DEVTYPE[key],
        "control_type": CTRL_NATIVE,
        "control_mode": effective_control_mode,
        "icon": ICON.get(icon_name.lower(), 1),
        "device_id": device_id,
        "name": name,
        "ble_key_type": 0,
    }
    pages: list[bytes] = []
    for page_index, page_keys in profile["pages"].items():
        keys = page_keys() if callable(page_keys) else [dict(item) for item in page_keys]
        pages.append(build_create(
            **common,
            keys=_tag_bridge_keys(
                keys, remote_id=event_remote_id, remote_slot=remote_index,
                page_index=page_index, profile_id=int(profile["id"]),
                number=bool(profile.get("number")),
            ),
            page_index=page_index,
        ))
    return tuple(pages)


def build_custom_native_pages(
    *,
    remote_index: int,
    name: str,
    device_id: str,
    icon_name: str,
    event_remote_id: str,
    main_buttons: list[str] | dict[str, str],
    page_buttons: dict[int, list[str]],
    template: str = "FAN",
    control_mode: int | None = None,
    device_type_name: str | None = None,
    glyphs: dict[str, int] | None = None,
    icon_only: dict[str, int] | None = None,
    number_range: dict | None = None,
) -> tuple[tuple[int, bytes], ...]:
    """Build editable pages while retaining the selected native screen profile."""
    template = NATIVE_PROFILE_ALIASES.get(template.upper(), template.upper())
    profile = NATIVE_PROFILE_LAYOUTS.get(template)
    if profile is None:
        raise ValueError(f"unknown native screen profile {template!r}")
    device_type_name = device_type_name or native_profile_device_type(template)
    if not device_type_name or not native_device_type_supported(device_type_name):
        raise ValueError("WoRWS local page writes require a one-byte native device type")
    layout = custom_native_layout(
        main_buttons, page_buttons, template=template, icon_only=icon_only)
    common = {
        "remote_index": remote_index,
        "device_type": NATIVE_DEVTYPE[device_type_name.upper()],
        "control_type": CTRL_NATIVE,
        "control_mode": int(profile.get("control_mode", 0) if control_mode is None else control_mode),
        "icon": ICON.get(icon_name.lower(), 1),
        "device_id": device_id,
        "name": name,
        "ble_key_type": 0,
    }
    glyphs = glyphs or {}

    def page_keys(page_index, keys):
        tagged = _tag_bridge_keys(
            keys, remote_id=event_remote_id, remote_slot=remote_index,
            page_index=page_index, profile_id=0xFE, number=bool(profile.get("number")),
            number_range_value=number_range,
        )
        for key in tagged:
            glyph = glyphs.get(f"p{page_index}_k{key['keyIndex']}")
            if glyph is not None:
                if page_index == 0 and key["keyIndex"] + 1 in page_buttons:
                    validate_native_menu_glyph(glyph)
                if not key.get("cmd") and "field32" not in key:
                    # Page links use the default field derived from the original function.
                    key["field32"] = pad(s16(key["keyFun"]), 32)
                key["keyFun"] = glyph
        return tagged

    return tuple(
        (
            page_index,
            build_create(
                **common,
                keys=page_keys(page_index, keys),
                page_index=page_index,
            ),
        )
        for page_index, keys in layout.items()
    )


def build_custom_native_bind_sequence(
    *,
    remote_index: int,
    name: str,
    device_id: str,
    icon_name: str,
    event_remote_id: str,
    main_buttons: list[str] | dict[str, str],
    page_buttons: dict[int, list[str]],
    template: str = "FAN",
    control_mode: int | None = None,
    device_type_name: str | None = None,
    glyphs: dict[str, int] | None = None,
    icon_only: dict[str, int] | None = None,
    comm_key: tuple[int, bytes] | None = None,
    number_range: dict | None = None,
) -> tuple[tuple[str, bytes], ...]:
    """Return all pages for an editable Native Bridge remote."""
    profile_name = NATIVE_PROFILE_ALIASES.get(template.upper(), template.upper())
    number = bool(NATIVE_PROFILE_LAYOUTS.get(profile_name, {}).get("number"))
    pages = build_custom_native_pages(
        remote_index=remote_index,
        name=name,
        device_id=device_id,
        icon_name=icon_name,
        event_remote_id=event_remote_id,
        main_buttons=main_buttons,
        page_buttons=page_buttons,
        template=template,
        control_mode=control_mode,
        device_type_name=device_type_name,
        glyphs=glyphs,
        icon_only=icon_only,
        number_range=number_range,
    )
    return _with_comm_key(
        tuple((f"bind_page_{page_index}", command) for page_index, command in pages),
        number=number, comm_key=comm_key, device_id=device_id,
    )


def _with_comm_key(
    stages: tuple[tuple[str, bytes], ...], *, number: bool,
    comm_key: tuple[int, bytes] | None, device_id: str,
) -> tuple[tuple[str, bytes], ...]:
    """Give a number tile's address its communication key after its pages.

    The remote sends the number only to an address it holds a key for, and deleting the row
    (every rewrite does) clears that address's key (ARM c724), so each bind gives it again.
    """
    if not number or comm_key is None:
        return stages
    key_id, key = comm_key
    return (*stages,
            ("number_key", build_comm_key(key_id, key)),
            ("number_key_address", build_comm_key_address(key_id, device_id)))


def devtype_byte(device_type_name: str) -> int:
    """Return the devType byte for a type name (for delete)."""
    key = device_type_name.upper()
    if key in NATIVE_DEVTYPE:
        return NATIVE_DEVTYPE[key]
    if key in DEVTYPE:
        return DEVTYPE[key]
    if key == "IR_TV":
        return 0x02
    raise ValueError(f"unknown device_type {device_type_name!r}")


def control_type_for(device_type_name: str) -> int:
    key = device_type_name.upper()
    if key in NATIVE_DEVTYPE:
        return CTRL_NATIVE
    if key == "IR_TV":
        return CTRL_IR
    return CTRL_HID


