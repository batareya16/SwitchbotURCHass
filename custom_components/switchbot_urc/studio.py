"""Interactive Home Assistant panel for WoRWS remotes and button mappings."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.script import async_validate_actions_config

from . import commands
from . import device_settings
from . import number_keys
from .catalog import ICONS
from .bindings import (
    LIGHT_MAPPING_DEFAULTS,
    light_mapping_from_rows,
    native_button_label,
    resolve_binding_match,
)
from .const import CONF_ADDRESS, DOMAIN, EVENT_BUTTON
from . import studio_catalog
from . import studio_cloud
from . import studio_manage
from . import studio_physical
from .physical_layout import (
    ir_screen_preview, native_appearance, page_icon_editable, remote_artwork_id,
    remote_original_artwork_id, remote_wire_icon)
from . import studio_remotes
from . import studio_matter
from . import studio_scenes
from .matter_text import (
    CAPTION_MAX_BYTES,
    MIN_INTERVAL_CEILING,
    MIN_INTERVAL_DEFAULT,
    MIN_INTERVAL_FLOOR,
    STUDIO_DEVICE_TYPE as STUDIO_MATTER_TYPE,
    normalize_interval,
)
from . import studio_settings

_LOGGER = logging.getLogger(__name__)

PANEL_URL = "switchbot-urc"
STATIC_URL = "/switchbot_urc_static"
FRONTEND_VERSION = "0.54.2"


def _entry(hass: HomeAssistant, entry_id: str) -> ConfigEntry | None:
    return next(
        (entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.entry_id == entry_id),
        None,
    )


def _binding_for(entry: ConfigEntry, remote_id: str) -> dict[str, Any] | None:
    return next(
        (
            binding
            for binding in entry.options.get("bindings", [])
            if isinstance(binding, dict)
            and str(binding.get("remote_id", "")) == remote_id
        ),
        None,
    )


def _remote_for(entry: ConfigEntry, remote_id: str) -> dict[str, Any] | None:
    return next(
        (
            remote
            for remote in entry.options.get("remotes", [])
            if isinstance(remote, dict)
            and studio_physical.remote_identity(remote) == remote_id
        ),
        None,
    )


def _default_function(position: str, index: int) -> int:
    """What an unassigned position should become when it is first used.

    The panel no longer asks: picking a position on the mock-up is the whole interaction, and a
    dropdown asking "and what is it?" right after was noise. A position carries its own meaning,
    so BACK becomes the Back function without a question.
    """
    return int(commands.TAG.get(str(position).upper(), index))


def _button_record(
    *,
    remote_id: str,
    remote_slot: int | None,
    page: int,
    index: int,
    function: int,
    position: str,
    label: str,
    binding: dict[str, Any] | None,
    button_id: str | None = None,
) -> dict[str, Any]:
    button_id = button_id or f"p{page}_k{index}"
    event_data = {
        "remote_id": remote_id,
        "remote_slot": remote_slot,
        "button_id": button_id,
        "button": label,
        "button_name": label,
        "button_page": page,
        "button_index": index,
        "button_function": function,
    }
    actions = binding.get("button_actions", {}) if binding else {}
    has_override = isinstance(actions, dict) and button_id in actions
    override = actions.get(button_id, []) if has_override else []
    if not isinstance(override, list):
        override = []
    return {
        **event_data,
        "position": position,
        "default_function": function or _default_function(position, index),
        "label": label.replace("_", " ").title(),
        **dict(zip(("preset_action", "preset_match"),
                   resolve_binding_match(binding, event_data) if binding else (None, None))),
        "has_override": has_override,
        "actions": deepcopy(override),
    }


def _remote_pages(remote: dict[str, Any], binding: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return a frontend-safe description of every actionable remote page.

    On a number screen (TRV) ON, + and - do not report their own press: each sends the number
    it shows, as one `number` event. So all three keys stand for that one Number binding.
    """
    pages = _layout_pages(remote, binding)
    if not number_keys.is_number_remote(remote):
        return pages
    for page in pages:
        if page["index"] != 0:
            continue
        page["buttons"] = [
            _button_record(
                remote_id=button["remote_id"], remote_slot=button["remote_slot"], page=0,
                index=button["button_index"], function=button["button_function"],
                position=button["position"], label="Number", binding=binding,
                button_id="number",
            ) if button["button_function"] in commands.NUMBER_FUNCTIONS else button
            for button in page["buttons"]
        ]
    return pages


def _layout_pages(remote: dict[str, Any], binding: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Every actionable page of a remote, from its layout."""
    remote_id = studio_physical.remote_identity(remote)
    remote_slot = remote.get("index") if isinstance(remote.get("index"), int) else None
    result: list[dict[str, Any]] = []
    if remote.get("device_type") == STUDIO_MATTER_TYPE:
        # Four captioned softkeys. keyFun is index + 1, exactly what the remote stores.
        captions = studio_matter.captions_of(remote)
        return [{"index": 0, "name": "Main", "buttons": [
            _button_record(
                remote_id=remote_id, remote_slot=remote_slot, page=0, index=index,
                function=index + 1, position=letter, label=captions[index], binding=binding,
            ) for index, letter in enumerate("ABCD")
        ]}]
    stored_pages = remote.get("studio_pages")
    if isinstance(stored_pages, list):
        positions = {value: key for key, value in commands.TAG.items()}
        for page in stored_pages:
            page_index = int(page["index"])
            result.append({
                "index": page_index,
                "name": str(page.get("name") or ("Main" if page_index == 0 else f"Page {page_index}")),
                "buttons": [
                    _button_record(
                        remote_id=remote_id, remote_slot=remote_slot,
                        page=page_index, index=int(button["index"]),
                        function=int(button["function"]),
                        position=positions.get(int(button["index"]), "") if page_index == 0 else "",
                        label=str(button.get("label") or f"Function {button['function']}"),
                        binding=binding,
                    ) for button in page.get("buttons", [])
                ],
            })
        return result
    device_type = str(remote.get("device_type", "")).upper()
    if device_type in commands.DEVTYPE:
        return [{"index": 0, "name": "Main", "buttons": [
            _button_record(
                remote_id=remote_id, remote_slot=remote_slot, page=0,
                index=commands.TAG[name], function=commands.TAG[name],
                position=name, label=name, binding=binding,
            ) for name in remote.get("buttons", []) if name in commands.TAG
        ]}]
    layout = remote.get("custom_layout")
    if isinstance(layout, dict):
        main = []
        try:
            main_layout = commands.normalize_main_buttons(
                layout.get("main_buttons", {})
            )
        except ValueError:
            main_layout = {}
        for position, name in main_layout.items():
            index = commands.TAG[position]
            try:
                function = commands.custom_action_function(name)
            except ValueError:
                continue
            main.append(
                _button_record(
                    remote_id=remote_id,
                    remote_slot=remote_slot,
                    page=0,
                    index=index,
                    function=function,
                    position=position,
                    label=str(name),
                    binding=binding,
                )
            )
        if main:
            result.append({"index": 0, "name": "Main", "buttons": main})
        page_names = layout.get("page_names", {})
        for raw_page, names in layout.get("pages", {}).items():
            try:
                page = int(raw_page)
            except (TypeError, ValueError):
                continue
            if not isinstance(names, list):
                continue
            default_name = f"Page {'ABCD'[page - 1]}" if 1 <= page <= 4 else f"Page {page}"
            page_name = str(
                page_names.get(str(raw_page), page_names.get(raw_page, default_name))
            )
            buttons = []
            for index, name in enumerate(names):
                try:
                    function = commands.custom_action_function(str(name))
                except ValueError:
                    continue
                buttons.append(
                    _button_record(
                        remote_id=remote_id,
                        remote_slot=remote_slot,
                        page=page,
                        index=index,
                        function=function,
                        position=f"BUTTON_{index + 1}",
                        label=str(name),
                        binding=binding,
                    )
                )
            result.append({"index": page, "name": page_name, "buttons": buttons})
        return result

    device_type = str(remote.get("device_type", "")).upper()
    profile_name = commands.NATIVE_PROFILE_ALIASES.get(device_type)
    profile = commands.NATIVE_PROFILE_LAYOUTS.get(profile_name or "")
    if not profile:
        return []
    positions = {value: key for key, value in commands.TAG.items()}
    function_names: dict[int, str] = {}
    for name, value in commands.CUSTOM_ACTION_FUNCTIONS.items():
        function_names.setdefault(value, name)
    for page, page_keys in profile["pages"].items():
        keys = page_keys() if callable(page_keys) else page_keys
        buttons = []
        for key in keys:
            # Keys the stock profile leaves empty are real positions on the remote's screen.
            # Skipping them made those positions unselectable, so a position like BACK could
            # never be given a function at all.
            index = int(key["keyIndex"])
            function = int(key.get("keyFun", 0))
            fallback = function_names.get(
                function, positions.get(index, f"FUNCTION_{function}")
            )
            label = (native_button_label(device_type, function, fallback)
                     if key.get("cmd")
                     else positions.get(index, f"Position {index}") if page == 0
                     else f"Row {index + 1}")
            buttons.append(
                _button_record(
                    remote_id=remote_id,
                    remote_slot=remote_slot,
                    page=int(page),
                    index=index,
                    function=function,
                    # Only the Main page has physical key positions. A submenu is a list on
                    # the screen, where index 8 is the ninth row and emphatically not "UP".
                    position=(positions.get(index, "") if page == 0 else ""),
                    label=label,
                    binding=binding,
                )
            )
        page_name = "Main" if page == 0 else f"Page {'ABCD'[page - 1]}"
        result.append({"index": page, "name": page_name, "buttons": buttons})
    return result


def _mark_shared_presets(pages: list[dict[str, Any]]) -> None:
    """Say which button a key copies when its Quick bind comes from a shared action name.

    A key without actions of its own runs the Quick bind of its action name, so a key whose action
    is OFF does what the OFF button does. When several buttons get their Quick bind that way, the
    one on Main at the position of that name (else the first) is the original; the others copy it.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for page in pages:
        for button in page["buttons"]:
            match = button.get("preset_match")
            if match and match != button["button_id"] and not button.get("has_override"):
                groups.setdefault(str(match), []).append(button)
    for match, buttons in groups.items():
        if len(buttons) < 2:
            continue
        original = next((button for button in buttons if button["button_page"] == 0
                         and str(button.get("position", "")).upper() == match), buttons[0])
        name = original.get("position") or original.get("label") or match
        for button in buttons:
            if button is not original:
                button["preset_copies"] = {"button_id": original["button_id"], "name": name}


def remote_pages(remote: dict[str, Any], binding: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """One page catalogue shared by Studio and the integration settings."""
    layout = remote.get("physical_layout")
    if isinstance(layout, dict):
        positions = {value: key for key, value in commands.TAG.items()}
        pages = [{"index": page["index"], "name": "Main" if page["index"] == 0 else f"Page {'ABCD'[page['index'] - 1]}",
                  "buttons": [_button_record(
                      remote_id=studio_physical.remote_identity(remote), remote_slot=remote.get("index"),
                      page=page["index"], index=key["index"], function=key.get("function", 0x7D3),
                      position=positions.get(key["index"], "") if page["index"] == 0 else "",
                      label=(commands.custom_action_name(key["function"]) if key["transport"] == "native"
                             else positions.get(key["index"], f"Button {key['index'] + 1}") if page["index"] == 0
                             else f"Button {key['index'] + 1}"), binding=binding,
                  ) for key in page["buttons"]]} for page in layout["pages"]]
    else:
        pages = _remote_pages(remote, binding)
    # Renaming pages and buttons inside Studio was removed: the names come from the remote's
    # own profile, and a second set that only Studio showed was one more thing to keep in step
    # for no benefit. Still applied so a configuration written before that keeps its names.
    _mark_shared_presets(pages)
    labels = remote.get("studio_labels", {})
    for page in pages:
        if page["index"] == 0:
            page["buttons"] = [
                button for button in page["buttons"]
                if button["button_index"] != commands.KATA_POSITION
            ]
        page["name"] = labels.get(f"page_{page['index']}", page["name"])
        for button in page["buttons"]:
            button["label"] = labels.get(button["button_id"], button["label"])
    return pages


def _reachability(remote: dict[str, Any]) -> dict[str, str]:
    """Whether pressing this remote's buttons can reach Home Assistant at all.

    Offering a Home Assistant action for a button whose press never arrives is the single most
    confusing thing the panel can do, so the answer travels with every remote.
    """
    device_type = str(remote.get("device_type", "")).upper()
    if device_type == STUDIO_MATTER_TYPE:
        return {
            "level": "full",
            "text": "Presses reach Home Assistant from the remote's Bluetooth advertisements, "
                    "so a Bluetooth adapter or proxy must be in range.",
        }
    if device_type.startswith("IR_") or device_type == "IR_TV":
        return {
            "level": "none",
            "text": "Infrared only. The remote transmits straight to the appliance and nothing "
                    "comes back, so Home Assistant never sees these presses.",
        }
    if device_type in commands.DEVTYPE:
        # Treated like IR in the panel: a HID press goes to the paired host, and that host is
        # normally a TV or a streaming box rather than Home Assistant. Offering a mapping that
        # only fires in one unusual setup caused more confusion than it was worth.
        return {
            "level": "none",
            "text": "HID. Presses go to the host this remote is paired with — usually a TV or a "
                    "set-top box, not Home Assistant. Choose the key's HID function here; the "
                    "paired host decides what it does.",
        }
    return {
        "level": "full",
        "text": "Home Assistant button mappings use the SwitchBot URC Bridge add-on.",
    }


def _repair_identities(hass, entry) -> None:
    """Make sure no two remotes can answer to the same identity, once per entry.

    Done here because this is what every Studio read goes through, so a configuration written
    before remotes had ids of their own is repaired the first time the panel is opened.
    """
    store = hass.data.setdefault(DOMAIN, {}).setdefault("_identity_repair", set())
    if entry.entry_id in store:
        return
    store.add(entry.entry_id)
    try:
        studio_remotes.ensure_distinct_identities(hass, entry)
    except Exception:  # noqa: BLE001 - a repair must never stop the panel from opening
        _LOGGER.exception("could not give every remote its own identity")


def _matter_payload(remote: dict[str, Any]) -> dict[str, Any]:
    """What the text-remote editor needs: what is on the remote, and what each caption is made of."""
    captions = list(studio_matter.captions_of(remote))
    templates = [str(item or "") for item in (remote.get("matter_templates") or [])][:4]
    templates += [""] * (4 - len(templates))
    return {
        "captions": captions,
        "max_bytes": CAPTION_MAX_BYTES,
        # A templated caption is edited as its template; the text on the remote is in `captions`.
        "fields": [template or caption for template, caption in zip(templates, captions)],
        "min_interval": normalize_interval(remote.get("matter_min_interval", MIN_INTERVAL_DEFAULT)),
        "interval_range": [MIN_INTERVAL_FLOOR, MIN_INTERVAL_CEILING],
    }


def _icon_name(code: int) -> str:
    """The catalog name of a wire icon byte; bytes the app has no name for keep a hex label."""
    return next((name for name, value in commands.ICON.items() if value == code),
                f"0x{code:02x}")


def _tile_slot(remote: dict[str, Any], table_slots: dict[bytes, int]) -> tuple[int | None, bool]:
    """Where a remote sits in the remote's own list, and whether the device table said so.

    The slot saved with a remote goes stale when the remote's table changes under it (a sync that
    restores other tiles, an order applied elsewhere), so the last table read wins when it names
    this remote.
    """
    identity = studio_physical.local_identity_bytes(remote)
    if identity is not None and identity in table_slots:
        return table_slots[identity], True
    saved = remote.get("index")
    return (saved if isinstance(saved, int) else None), False


def _serialize_entry(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    _repair_identities(hass, entry)
    registry = er.async_get(hass)
    unique_id = f"{str(entry.data[CONF_ADDRESS]).replace(':', '').lower()}_battery"
    battery_entity = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    battery_state = hass.states.get(battery_entity) if battery_entity else None
    remotes = []
    cached_table = studio_physical.cached_device_table(hass, entry)
    table_slots = {bytes(row[3]): row[0] for row in cached_table} if cached_table else {}
    slot_from_table: set[str] = set()
    for remote in entry.options.get("remotes", []):
        if not isinstance(remote, dict) or not studio_physical.remote_identity(remote):
            continue
        remote_id = studio_physical.remote_identity(remote)
        tile_slot, from_table = _tile_slot(remote, table_slots)
        if from_table:
            slot_from_table.add(remote_id)
        binding = _binding_for(entry, remote_id)
        layout = remote.get("custom_layout")
        device_type = str(remote.get("device_type", "Unknown"))
        if isinstance(layout, dict) and layout.get("template"):
            device_type = str(layout["template"])
        appearance = native_appearance(remote)
        artwork_id = remote_artwork_id(remote)
        remotes.append(
            {
                "remote_id": remote_id,
                "name": str(remote.get("name") or remote_id),
                "device_type": device_type,
                "reachability": _reachability(remote),
                "layout_editable": not remote.get("ir_profile_pending", False),
                "remote_slot": tile_slot,
                "ir_screen_preview": ir_screen_preview(remote),
                "can_move": str(remote.get("device_type", "")).upper() in commands.NATIVE_DEVTYPE,
                "icon": str(remote.get("icon", "")),
                "icon_code": remote.get("icon_code") if isinstance(remote.get("icon_code"), int) else None,
                **appearance,
                "artwork_id": artwork_id,
                "can_test_native_icon": str(remote.get("device_type", "")).upper()
                    in commands.NATIVE_DEVTYPE,
                # A native remote the app set up and Studio never wrote: its pages cannot be read
                # back, so what Studio shows is the stock profile, which may not be what is on it.
                "layout_assumed": str(remote.get("device_type", "")).upper() in commands.NATIVE_DEVTYPE
                    and not (remote.get("physical_layout") or remote.get("physical_packets")
                             or remote.get("custom_layout")),
                "binding": deepcopy(binding) if binding else None,
                "pages": remote_pages(remote, binding),
                **({"matter": _matter_payload(remote)}
                   if remote.get("device_type") == STUDIO_MATTER_TYPE else {}),
            }
        )
        # The picture the "Type default" / "Original" tile gives back, so the editor can show it.
        if str(remote.get("device_type", "")).upper() in commands.NATIVE_DEVTYPE:
            remotes[-1]["default_artwork_id"] = commands.native_artwork_id(
                commands.NATIVE_DEVTYPE[str(remote["device_type"]).upper()], 0,
                appearance["control_mode"])
        elif remote.get("device_type") == STUDIO_MATTER_TYPE:
            remotes[-1]["default_artwork_id"] = commands.DEVICE_ARTWORK[0x27]
        else:
            remotes[-1]["default_artwork_id"] = remote_original_artwork_id(remote)
        if remote.get("device_type") == STUDIO_MATTER_TYPE:
            # The text remote's placeholder icon name says nothing about the wire byte, which is
            # what the home list reads (V48 0x2002ee50), so report the byte's own name and art.
            code = remote.get("icon_code") if type(remote.get("icon_code")) is int else 0
            remotes[-1].update({
                "icon": _icon_name(code), "icon_code": code,
                "artwork_id": commands.NATIVE_ICON_ARTWORK.get(code),
            })
        elif (wire_icon := remote_wire_icon(remote)) is not None:
            # HID and IR tiles carry the byte in their saved Main page; the name stored beside
            # it is only the app's placeholder.
            remotes[-1].update({
                "icon": _icon_name(wire_icon), "icon_code": wire_icon,
                "icon_editable": page_icon_editable(remote),
            })
    # Two tiles must never claim one place: the panel moves tiles by their slot, and a shared slot
    # draws one of them as the other. The one the table names keeps the slot; a stale record loses
    # it and is simply not draggable until the next read of the remote's table.
    claimed: set[int] = set()
    for item in sorted(remotes, key=lambda row: row["remote_id"] not in slot_from_table):
        slot = item["remote_slot"]
        if type(slot) is not int:
            continue
        if slot in claimed:
            item["remote_slot"] = None
        else:
            claimed.add(slot)
    # The remote's own list order, whatever order the records were saved in. The remote lists its
    # rows from the highest slot down, so the highest slot comes first here too.
    remotes.sort(key=lambda item: (type(item["remote_slot"]) is not int,
                                   -item["remote_slot"] if type(item["remote_slot"]) is int else 0))
    remotes.extend(studio_scenes.serialized_remotes(hass, entry))
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    return {
        "entry_id": entry.entry_id,
        "firmware_version": entry.data.get(device_settings.FIRMWARE_KEY),
        "title": entry.title,
        "address": entry.data[CONF_ADDRESS],
        "battery": battery_state.state if battery_state else None,
        "remotes": remotes,
        "scene_limit": studio_scenes.SCENE_LIMIT,
        "scene_error": runtime.get("studio_scenes_error", ""),
        # Drawn on the remote's own screen, so the panel can show the device as it looks.
        "icons": list(ICONS),
        # Firmware illustration (profile id) that each nonzero wire icon selects on a native or
        # text-remote tile; "device" is icon 0, which keeps the device type's own artwork.
        # Wire byte of every icon name, so the panel can compare what is chosen with what the
        # remote carries instead of comparing names.
        "icon_codes": dict(commands.ICON),
        "icon_artwork": {name: commands.NATIVE_ICON_ARTWORK[code]
                         for name, code in commands.ICON.items()
                         if code in commands.NATIVE_ICON_ARTWORK},
    }


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/studio/get",
                                vol.Optional("refresh", default=False): bool})
@websocket_api.async_response
async def ws_studio_get(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return device and scene remotes together, loading scenes on first open or Refresh."""
    entries = hass.config_entries.async_entries(DOMAIN)
    for entry in entries:
        runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        if msg.get("refresh") or "studio_scenes" not in runtime:
            try:
                await studio_scenes.refresh_scenes(hass, entry)
            except Exception as err:
                _LOGGER.warning("Could not refresh scene remotes: %s", err)
                runtime["studio_scenes_error"] = "Could not read scene remotes. Wake the Universal Remote and press Refresh."
    connection.send_result(
        msg["id"],
        {"entries": [_serialize_entry(hass, entry) for entry in entries]},
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/studio/save_button_action",
        vol.Required("entry_id"): str,
        vol.Required("remote_id"): str,
        vol.Required("button_id"): str,
        vol.Required("mode"): vol.In(("actions", "disabled", "preset")),
        vol.Optional("actions", default=[]): list,
    }
)
@websocket_api.async_response
async def ws_studio_save_button_action(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Validate and save an exact physical-button override."""
    entry = _entry(hass, msg["entry_id"])
    remote = _remote_for(entry, msg["remote_id"]) if entry else None
    if entry is None or remote is None:
        connection.send_error(msg["id"], "not_found", "Remote not found")
        return
    current_binding = _binding_for(entry, msg["remote_id"])
    if msg["button_id"] == commands.KATA_BUTTON_ID:
        connection.send_error(msg["id"], "reserved_button", "KATA is reserved for the Universal Remote")
        return
    known_button_ids = {
        button["button_id"]
        for page in remote_pages(remote, current_binding)
        for button in page["buttons"]
    }
    if msg["button_id"] not in known_button_ids:
        connection.send_error(msg["id"], "not_found", "Button not found")
        return
    actions = deepcopy(msg["actions"])
    if msg["mode"] == "actions":
        if not actions:
            connection.send_error(
                msg["id"], "empty_actions", "Add at least one action"
            )
            return
        try:
            await async_validate_actions_config(hass, deepcopy(actions))
        except Exception as err:  # noqa: BLE001
            connection.send_error(msg["id"], "invalid_actions", str(err))
            return
    options = deepcopy(dict(entry.options))
    bindings = [item for item in options.get("bindings", []) if isinstance(item, dict)]
    binding = next(
        (item for item in bindings if str(item.get("remote_id", "")) == msg["remote_id"]),
        None,
    )
    if binding is None:
        binding = {
            "remote_id": msg["remote_id"],
            "remote_name": str(remote.get("name") or msg["remote_id"]),
            "entity_id": "",
            "profile": "custom",
            "enabled": True,
            "mappings": {},
            "button_actions": {},
        }
        bindings.append(binding)
    button_actions = binding.setdefault("button_actions", {})
    if not isinstance(button_actions, dict):
        button_actions = binding["button_actions"] = {}
    if msg["mode"] == "preset":
        button_actions.pop(msg["button_id"], None)
    elif msg["mode"] == "disabled":
        button_actions[msg["button_id"]] = []
    else:
        button_actions[msg["button_id"]] = actions
    options["bindings"] = bindings
    hass.config_entries.async_update_entry(entry, options=options)
    connection.send_result(msg["id"], _serialize_entry(hass, entry))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/studio/quick_bind",
        vol.Required("entry_id"): str,
        vol.Required("remote_id"): str,
        vol.Required("entity_id"): str,
    }
)
@callback
def ws_studio_quick_bind(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Create or replace a whole-remote light preset from Studio."""
    entry = _entry(hass, msg["entry_id"])
    remote = _remote_for(entry, msg["remote_id"]) if entry else None
    if entry is None or remote is None:
        connection.send_error(msg["id"], "not_found", "Remote not found")
        return
    if not msg["entity_id"].startswith("light."):
        connection.send_error(msg["id"], "invalid_entity", "Choose a light entity")
        return
    options = deepcopy(dict(entry.options))
    bindings = [item for item in options.get("bindings", []) if isinstance(item, dict)]
    old = next(
        (item for item in bindings if str(item.get("remote_id", "")) == msg["remote_id"]),
        None,
    )
    button_actions = deepcopy(old.get("button_actions", {})) if old else {}
    bindings = [item for item in bindings if str(item.get("remote_id", "")) != msg["remote_id"]]
    bindings.append(
        {
            "remote_id": msg["remote_id"],
            "remote_name": str(remote.get("name") or msg["remote_id"]),
            "entity_id": msg["entity_id"],
            "profile": "light",
            "enabled": True,
            "mappings": light_mapping_from_rows(LIGHT_MAPPING_DEFAULTS),
            "button_actions": button_actions,
        }
    )
    options["bindings"] = bindings
    hass.config_entries.async_update_entry(entry, options=options)
    connection.send_result(msg["id"], _serialize_entry(hass, entry))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/studio/test_button",
        vol.Required("entry_id"): str,
        vol.Required("remote_id"): str,
        vol.Required("button_id"): str,
    }
)
@callback
def ws_studio_test_button(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Re-fire one normalized button event for an explicit Studio preview."""
    entry = _entry(hass, msg["entry_id"])
    remote = _remote_for(entry, msg["remote_id"]) if entry else None
    if entry is None or remote is None:
        connection.send_error(msg["id"], "not_found", "Remote not found")
        return
    binding = _binding_for(entry, msg["remote_id"])
    button = next(
        (
            button
            for page in remote_pages(remote, binding)
            for button in page["buttons"]
            if button["button_id"] == msg["button_id"]
        ),
        None,
    )
    if button is None:
        connection.send_error(msg["id"], "not_found", "Button not found")
        return
    hass.bus.async_fire(
        EVENT_BUTTON,
        {
            key: value
            for key, value in button.items()
            if key
            in {
                "remote_id",
                "remote_slot",
                "button_id",
                "button",
                "button_name",
                "button_page",
                "button_index",
                "button_function",
            }
        }
        | {
            "source": "studio",
            "address": entry.data[CONF_ADDRESS],
            "worws_address": entry.data[CONF_ADDRESS],
        }
        # A test of a number screen's Number button needs a number for its `{{ value }}`.
        | ({"value": 21.0} if button["button_id"] == "number" else {}),
    )
    connection.send_result(msg["id"], {"fired": True})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/studio/subscribe"})
@callback
def ws_studio_subscribe(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Stream normalized physical presses to the interactive panel."""

    @callback
    def _forward(event: Event) -> None:
        connection.send_event(msg["id"], dict(event.data))

    connection.subscriptions[msg["id"]] = hass.bus.async_listen(EVENT_BUTTON, _forward)
    connection.send_result(msg["id"])


async def async_register_studio(hass: HomeAssistant) -> None:
    """Register the static panel and its WebSocket API once per HA process."""
    store = hass.data.setdefault(DOMAIN, {})
    lock = store.setdefault("_studio_registration_lock", asyncio.Lock())
    async with lock:
        if store.get("_studio_registered"):
            return
        if not store.get("_studio_commands_registered"):
            websocket_api.async_register_command(hass, ws_studio_get)
            studio_physical.register(hass)
            studio_remotes.register(hass)
            studio_catalog.register(hass)
            studio_cloud.register(hass)
            studio_manage.register(hass)
            studio_scenes.register(hass)
            studio_matter.register(hass)
            studio_settings.register(hass)
            websocket_api.async_register_command(hass, ws_studio_save_button_action)
            websocket_api.async_register_command(hass, ws_studio_quick_bind)
            websocket_api.async_register_command(hass, ws_studio_test_button)
            websocket_api.async_register_command(hass, ws_studio_subscribe)
            store["_studio_commands_registered"] = True
        if not store.get("_studio_static_registered"):
            frontend_dir = Path(__file__).parent / "frontend"
            await hass.http.async_register_static_paths(
                [StaticPathConfig(STATIC_URL, str(frontend_dir), cache_headers=False)]
            )
            store["_studio_static_registered"] = True
        if not frontend.async_panel_exists(hass, PANEL_URL):
            await panel_custom.async_register_panel(
                hass=hass,
                frontend_url_path=PANEL_URL,
                webcomponent_name="switchbot-urc-panel",
                module_url=f"{STATIC_URL}/switchbot-urc-panel.js?v={FRONTEND_VERSION}",
                sidebar_title="Remote Studio",
                sidebar_icon="mdi:remote-tv",
                # Must stay False: the panel builds Home Assistant's own `ha-selector` for the
                # action editor, and an iframe has its own custom-element registry where that tag
                # is never defined. The element already implements the hass/narrow/route/panel
                # property contract that the non-iframe loader uses.
                embed_iframe=False,
                require_admin=True,
                handle_safe_area=True,
            )
        store["_studio_registered"] = True
