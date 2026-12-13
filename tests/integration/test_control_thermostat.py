"""A control thermostat and the room's heating target show the same value.

A turn at the wall unit sets the room's target, a target that moves by any
other path is shown on the wall unit, and the wall unit's answer to a write is
not taken for a turn.
"""

from unittest.mock import patch

from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_TEMPERATURE,
    HVACMode,
)
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import Context
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.better_thermostat.utils.const import CONF_CONTROL_THERMOSTAT
from custom_components.better_thermostat.utils.helpers import entry_settings

from .conftest import (
    BT_ENTITY,
    WRITE_BUDGET,
    SimulatedClimate,
    accepted_form,
    build_devices,
    make_entry,
    set_room_sensor,
    setup_entry,
    wait_for,
    wait_for_startup,
)
from .device_profiles import GENERIC_HEAT_TRV, DeviceProfile

WALL_ID = "climate.fake_wall_thermostat"

WALL = DeviceProfile(
    name="wall_thermostat",
    integration="generic_thermostat",
    calibration="target_temp_based",
    has_device_registry_entry=False,
    entity_id=WALL_ID,
    entity_name="fake wall thermostat",
    hvac_modes=(HVACMode.HEAT, HVACMode.OFF),
    hvac_mode=HVACMode.HEAT,
    min_temp=4.5,
    max_temp=30.5,
    target_temperature_step=0.5,
    current_temperature=20.0,
    target_temperature=17.0,
)


async def _room(hass):
    """Set up a room with one TRV and a wall unit, and let it settle."""
    device, wall = await build_devices(hass, GENERIC_HEAT_TRV, WALL)
    set_room_sensor(hass, 19.0)
    template = make_entry(GENERIC_HEAT_TRV)
    entry = MockConfigEntry(
        domain=template.domain,
        title=template.title,
        data={**template.data, CONF_CONTROL_THERMOSTAT: WALL_ID},
        version=template.version,
        minor_version=template.minor_version,
    )
    await setup_entry(hass, entry)
    bt = await wait_for_startup(hass, entry)
    assert await wait_for(hass, lambda: _shown(wall) == bt.heat_target_temperature)
    return bt, device, wall


def _shown(wall: SimulatedClimate) -> float | None:
    return wall.target_temperature


async def _turn(hass, wall: SimulatedClimate, temperature: float) -> None:
    """Turn the wall unit's dial."""
    with patch(WRITE_BUDGET, 0.0):
        wall._attr_native_target_temperature = temperature
        wall.async_set_context(Context())
        wall.async_write_ha_state()
        await hass.async_block_till_done()


async def _set_target(hass, temperature: float) -> None:
    with patch(WRITE_BUDGET, 0.0):
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: BT_ENTITY, "temperature": temperature},
            blocking=True,
        )
        await hass.async_block_till_done()


async def test_the_wall_unit_shows_the_target_from_the_start(hass):
    bt, _, wall = await _room(hass)

    assert _shown(wall) == bt.heat_target_temperature


async def test_a_new_target_is_shown_on_the_wall_unit(hass):
    bt, _, wall = await _room(hass)

    await _set_target(hass, 22.5)

    assert await wait_for(hass, lambda: _shown(wall) == 22.5)
    assert bt.heat_target_temperature == 22.5


async def test_a_turn_at_the_wall_unit_sets_the_room(hass):
    bt, device, wall = await _room(hass)
    # The head's setpoint is calibrated, so it is compared with its own past.
    before = device.target_temperature

    with patch(WRITE_BUDGET, 0.0):
        await _turn(hass, wall, 23.0)
        assert await wait_for(hass, lambda: device.target_temperature > before)

    assert bt.heat_target_temperature == 23.0
    assert bt.target_changes.latest.cause.value == "control_thermostat"
    assert bt.target_changes.latest.entity_id == WALL_ID


async def test_a_late_answer_to_an_earlier_write_is_not_a_turn(hass):
    """Two writes in a row may be answered in order, under no context of BT's."""
    bt, _, wall = await _room(hass)

    await _set_target(hass, 21.0)
    await _set_target(hass, 23.0)
    await _turn(hass, wall, 21.0)

    assert bt.heat_target_temperature == 23.0


async def test_an_attribute_refresh_is_not_a_turn(hass):
    bt, _, wall = await _room(hass)
    await _set_target(hass, 21.0)
    before = bt.target_changes.latest

    wall._attr_native_current_temperature = 24.0
    wall.async_write_ha_state()
    await hass.async_block_till_done()

    assert bt.heat_target_temperature == 21.0
    assert bt.target_changes.latest is before


async def test_a_wall_unit_that_returns_is_given_the_target(hass):
    bt, _, wall = await _room(hass)
    wall._attr_available = False
    wall.async_write_ha_state()
    await hass.async_block_till_done()
    await _set_target(hass, 22.0)

    wall._attr_available = True
    wall.async_write_ha_state()

    assert await wait_for(hass, lambda: _shown(wall) == 22.0)
    assert bt.heat_target_temperature == 22.0


async def test_a_value_outside_the_room_range_is_corrected_on_the_wall_unit(hass):
    """The wall unit goes down to 4.5, the room only to its head's minimum."""
    bt, _, wall = await _room(hass)

    await _turn(hass, wall, 4.5)

    assert await wait_for(hass, lambda: bt.heat_target_temperature == bt.bt_min_temp)
    assert await wait_for(hass, lambda: _shown(wall) == bt.bt_min_temp)


async def test_a_wall_unit_that_refuses_a_write_leaves_the_room_heating(hass):
    bt, _, wall = await _room(hass)

    with patch.object(
        wall, "async_set_temperature", side_effect=HomeAssistantError("no")
    ):
        await _set_target(hass, 22.0)

    assert bt.heat_target_temperature == 22.0


async def test_released_devices_leave_the_wall_unit_alone(hass):
    bt, _, wall = await _room(hass)
    before = _shown(wall)
    bt.devices_released = True

    await _set_target(hass, 22.0)
    await _turn(hass, wall, 25.0)

    assert _shown(wall) == 25.0
    assert bt.heat_target_temperature == 22.0
    assert before != 22.0


async def _submit_options(hass, entry, control_thermostat: str):
    """Submit the first options step with ``control_thermostat`` chosen."""
    form = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        accepted_form(form, **{CONF_CONTROL_THERMOSTAT: control_thermostat}),
    )
    return result


async def test_the_options_offer_the_wall_unit_and_keep_it(hass):
    await build_devices(hass, GENERIC_HEAT_TRV, WALL)
    set_room_sensor(hass, 19.0)
    entry = make_entry(GENERIC_HEAT_TRV)
    await setup_entry(hass, entry)
    await wait_for_startup(hass, entry)

    result = await _submit_options(hass, entry, WALL_ID)
    while result["type"] is FlowResultType.FORM:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], accepted_form(result)
        )
    await hass.async_block_till_done()

    assert entry_settings(entry)[CONF_CONTROL_THERMOSTAT] == WALL_ID


async def test_a_head_of_the_room_is_refused_as_wall_unit(hass):
    await build_devices(hass, GENERIC_HEAT_TRV)
    set_room_sensor(hass, 19.0)
    entry = make_entry(GENERIC_HEAT_TRV)
    await setup_entry(hass, entry)
    await wait_for_startup(hass, entry)

    result = await _submit_options(hass, entry, GENERIC_HEAT_TRV.entity_id)

    assert result["errors"] == {CONF_CONTROL_THERMOSTAT: "control_thermostat_is_device"}


async def test_a_climate_without_a_target_is_refused_as_wall_unit(hass):
    await build_devices(hass, GENERIC_HEAT_TRV)
    set_room_sensor(hass, 19.0)
    entry = make_entry(GENERIC_HEAT_TRV)
    await setup_entry(hass, entry)
    await wait_for_startup(hass, entry)
    hass.states.async_set("climate.no_target", "heat", {"supported_features": 0})

    result = await _submit_options(hass, entry, "climate.no_target")

    assert result["errors"] == {
        CONF_CONTROL_THERMOSTAT: "control_thermostat_no_target_temperature"
    }
