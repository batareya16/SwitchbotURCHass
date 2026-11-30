"""Communication keys of number (TRV) tiles.

The remote sends a number screen's value only to an address it holds a communication key for,
and then speaks to it like the app to an encrypted SwitchBot device. Studio makes one random key
per tile when the tile is created, keeps it in the tile's record (`number_key_id`, `number_key`),
writes it with the tile's pages (commands._with_comm_key) and gives the same key to the bridge
serving the tile's address, which decrypts the value. Only number tiles get a key: every other
tile stays unencrypted, which keeps their presses fast.
"""
from __future__ import annotations

import logging
import os
from typing import Any

from . import commands as c

_LOGGER = logging.getLogger(__name__)

KEY_ID_FIELD = "number_key_id"
KEY_FIELD = "number_key"
# Key ids are how the remote pairs a key with its address (0F 20 09 <id>, then 0F 20 08 <id>), so
# every tile gets its own. 0x0F and 0xF0 are never used: an encrypted frame starts 57 <key id>,
# and 57 0F / 57 F0 are plain commands.
_RESERVED_KEY_IDS = frozenset({0x00, 0x0F, 0xF0, 0xFF})


def is_number_remote(remote: dict[str, Any]) -> bool:
    """A tile whose screen is the number page: the TRV type, also when its layout is edited."""
    if not isinstance(remote, dict):
        return False
    if str(remote.get("device_type", "")).upper() == "TRV":
        return True
    layout = remote.get("custom_layout")
    template = str(layout.get("template", "")).upper() if isinstance(layout, dict) else ""
    return bool(c.NATIVE_PROFILE_LAYOUTS.get(
        c.NATIVE_PROFILE_ALIASES.get(template, template), {}).get("number"))


def key_of(remote: dict[str, Any] | None) -> tuple[int, bytes] | None:
    """The key kept in a tile's record, or None."""
    if not isinstance(remote, dict):
        return None
    try:
        key_id = int(remote[KEY_ID_FIELD])
        key = bytes.fromhex(str(remote[KEY_FIELD]))
    except (KeyError, TypeError, ValueError):
        return None
    return (key_id, key) if len(key) == 16 and 0 < key_id < 0xFF else None


def new_key(remotes: list[dict[str, Any]]) -> tuple[int, bytes]:
    """A random key with a key id no other tile of this remote uses."""
    used = {key[0] for key in map(key_of, remotes) if key}
    # From 0x80 up first: earlier versions gave every Bridge tile key id 01, and those entries
    # can still be on the remote, where the key id is how a key is paired with its address.
    key_id = next((value for value in [*range(0x80, 0xFF), *range(1, 0x80)]
                   if value not in used and value not in _RESERVED_KEY_IDS), None)
    if key_id is None:
        raise ValueError("No free key id is left for another Thermostat remote.")
    return key_id, os.urandom(16)


def key_fields(key: tuple[int, bytes] | None) -> dict[str, Any]:
    """The record fields that keep a key."""
    return {KEY_ID_FIELD: key[0], KEY_FIELD: key[1].hex()} if key else {}


def address_of(remote: dict[str, Any]) -> str:
    return str(remote.get("physical_device_id") or remote.get("device_id") or "")


async def tell_bridge(hass, remote: dict[str, Any], address: str | None = None) -> bool:
    """Give the bridge a tile's key, so it can read the values sent to that address."""
    key = key_of(remote)
    address = address or address_of(remote)
    if key is None or not address:
        return True
    from . import async_bridge_control

    ok = await async_bridge_control(hass, "comm_key", {
        "address": address, "key_id": key[0], "key": key[1].hex(),
    })
    if not ok:
        _LOGGER.warning("the bridge did not confirm the number key for %s", address)
    return ok


async def forget_on_bridge(hass, remote: dict[str, Any], address: str | None = None) -> None:
    """Drop a tile's key from the bridge after the tile is deleted or moved away."""
    address = address or address_of(remote)
    if key_of(remote) is None or not address:
        return
    from . import async_bridge_control

    if not await async_bridge_control(hass, "comm_key", {"address": address, "key": None}):
        _LOGGER.warning("the bridge did not confirm forgetting the number key for %s", address)
