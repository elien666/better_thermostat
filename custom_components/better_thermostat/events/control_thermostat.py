"""Keep a wall thermostat and the room's heating target in step.

The control thermostat is a climate entity the user turns but that heats
nothing itself. Its setpoint mirrors the room's heating target in both
directions: a turn at it becomes the room's target, and a target that moves by
any other path is written to it. It is never calibrated, and its mode is never
read or written.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import logging
from typing import TYPE_CHECKING

from homeassistant.components.climate.const import (
    ATTR_TARGET_TEMP_STEP,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_TEMPERATURE,
)
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError

from custom_components.better_thermostat.core.target_change import ChangeCause
from custom_components.better_thermostat.utils.helpers import (
    celsius_to_system_temperature,
    device_setpoint_step,
    is_own_context,
    normalize_step,
    read_setpoint_celsius,
    setpoint_echo_window,
    state_says_nothing,
)
from custom_components.better_thermostat.utils.scheduler import request_control_cycle
from custom_components.better_thermostat.utils.target_changes import change_cause

if TYPE_CHECKING:
    from homeassistant.core import Event, EventStateChangedData

    from custom_components.better_thermostat.climate import BetterThermostat

_LOGGER = logging.getLogger(__name__)

# A wall thermostat has one setpoint.
SETPOINT_KEYS = (ATTR_TEMPERATURE,)

# How long a written value is recognised when the device reports it late. Two
# writes in quick succession can answer in order, and the answer to the first
# one is not a turn at the device.
ECHO_MEMORY_SECONDS = 30.0


@dataclass(slots=True)
class ControlThermostatWrites:
    """The setpoints recently written to the control thermostat, in °C."""

    sent: deque[tuple[float, float]] = field(default_factory=lambda: deque(maxlen=8))

    def remember(self, setpoint: float, now: float) -> None:
        """Keep a written setpoint and the moment it went out."""
        self.sent.append((setpoint, now))

    def is_echo(self, setpoint: float, window: float, now: float) -> bool:
        """Return whether ``setpoint`` answers a recent write."""
        return any(
            now - sent_at <= ECHO_MEMORY_SECONDS and abs(setpoint - sent) < window
            for sent, sent_at in self.sent
        )


def _on_device_grid(
    self: BetterThermostat, state: State, target: float
) -> tuple[float, float]:
    """Return ``target`` as the device can hold it.

    Returns
    -------
    tuple[float, float]
        The value to send in the system unit and the same value in °C.
    """
    system = celsius_to_system_temperature(self.hass, target)
    step = normalize_step(state.attributes.get(ATTR_TARGET_TEMP_STEP))
    value = round(system / step) * step
    lowest = state.attributes.get("min_temp")
    highest = state.attributes.get("max_temp")
    if lowest is not None:
        value = max(float(lowest), value)
    if highest is not None:
        value = min(float(highest), value)
    value = round(value, 2)
    # The offset between the two units cancels out in the difference.
    degree = celsius_to_system_temperature(
        self.hass, target + 1.0
    ) - celsius_to_system_temperature(self.hass, target)
    return value, target + (value - system) / degree


async def sync_control_thermostat(self: BetterThermostat) -> None:
    """Write the room's heating target to the control thermostat if it differs."""
    entity_id = self.control_thermostat_entity_id
    if entity_id is None or self.startup_running or self.devices_released:
        return
    state = self.hass.states.get(entity_id)
    target = self.heat_target_temperature
    if state_says_nothing(state) or target is None:
        return
    value, value_celsius = _on_device_grid(self, state, target)
    current = read_setpoint_celsius(
        self, state, SETPOINT_KEYS, "sync_control_thermostat()"
    )
    step = device_setpoint_step(self, state, "sync_control_thermostat()")
    if current is not None and abs(current - value_celsius) < setpoint_echo_window(
        step
    ):
        return
    self.control_thermostat_writes.remember(value_celsius, self.clock.monotonic())
    _LOGGER.debug(
        "better_thermostat %s: writing %s to control thermostat %s",
        self.device_name,
        value,
        entity_id,
    )
    try:
        await self.hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: entity_id, ATTR_TEMPERATURE: value},
            blocking=True,
            context=self.command_contexts.open_unrelated(),
        )
    except HomeAssistantError as err:
        # The room's heating does not depend on the wall thermostat; the next
        # move of the target, or its return, writes again.
        _LOGGER.warning(
            "better_thermostat %s: could not write the target to %s: %s",
            self.device_name,
            entity_id,
            err,
        )


async def trigger_control_thermostat_change(
    self: BetterThermostat, event: Event[EventStateChangedData]
) -> None:
    """Take a turn at the control thermostat as the room's heating target."""
    if self.startup_running or self.devices_released:
        return
    new_state = event.data.get("new_state")
    old_state = event.data.get("old_state")
    if new_state is None or state_says_nothing(new_state):
        return
    if state_says_nothing(old_state):
        # The device is back and may hold a target that is long outdated.
        await sync_control_thermostat(self)
        return
    if is_own_context(self, event.context):
        return

    previous = read_setpoint_celsius(
        self, old_state, SETPOINT_KEYS, "trigger_control_thermostat_change()"
    )
    reported = read_setpoint_celsius(
        self, new_state, SETPOINT_KEYS, "trigger_control_thermostat_change()"
    )
    current_target = self.heat_target_temperature
    if previous is None or reported is None or current_target is None:
        return
    step = device_setpoint_step(self, new_state, "trigger_control_thermostat_change()")
    window = setpoint_echo_window(step)
    if (
        # An attribute refresh, such as a new room temperature.
        abs(reported - previous) < window
        # The target in force, as this device holds it.
        or abs(reported - current_target) < window
        or self.control_thermostat_writes.is_echo(
            reported, window, self.clock.monotonic()
        )
    ):
        return

    entity_id = new_state.entity_id
    _LOGGER.debug(
        "better_thermostat %s: control thermostat %s set to %s",
        self.device_name,
        entity_id,
        reported,
    )
    self.last_user_change_monotonic = self.clock.monotonic()
    with change_cause(
        self,
        ChangeCause.CONTROL_THERMOSTAT,
        origin=event.context,
        device_report=True,
        entity_id=entity_id,
    ):
        self.heat_target_temperature = self._applied_target(reported)
        self._enforce_cool_above_heat()
        self._record_manual_targets(heating=True, cooling=False)
    self._supersede_held_device_reports()
    self.async_write_ha_state()
    request_control_cycle(self, origin=event.context)
    # The room may have clamped the value, which the device has to show.
    await sync_control_thermostat(self)
