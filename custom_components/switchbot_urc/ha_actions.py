"""Home Assistant actions saved in Studio, validated the way an automation's are.

`async_validate_actions_config` alone returns a service call unchanged: it expects the script
schema to have run first (Home Assistant's `STATIC_VALIDATION_ACTION_TYPES`). Without that
schema a value such as `{{ value }}` stays a plain string and the service receives it as text.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import async_validate_actions_config


async def validate_actions(hass, actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The script schema (templates compiled), then Home Assistant's own checks."""
    return await async_validate_actions_config(hass, cv.SCRIPT_SCHEMA(deepcopy(actions)))
