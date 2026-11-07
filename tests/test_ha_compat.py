"""Regression tests for the Home Assistant 2026.11 compatibility changes.

These run against a real Home Assistant instance from the test harness
(`pytest-homeassistant`, or `pytest-homeassistant-custom-component` on Home
Assistant before 2026.11), going through Home Assistant's own flow manager and
entity platform rather than calling the integration's functions directly:

* options flows: saving no longer relies on a config entry update listener
  (an error from 2026.12 next to `OptionsFlowWithReload`), and the entry still
  reloads exactly when it should;
* the `release_link` action ships its `services.yaml` and strings;
* the integral energy sensor keeps its running total when its entity id is
  renamed (2026.11 renames in place only for entities that opt in);
* the Bluetooth climate entity provides the native temperature members.

Run: ``python -m pytest tests/test_ha_compat.py``
"""

from __future__ import annotations

import importlib.util
import logging
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.components.climate import ClimateEntity
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import translation
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

try:
    from pytest_homeassistant.common import MockConfigEntry, MockEntityPlatform
except ImportError:  # the harness used before Home Assistant 2026.11
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        MockEntityPlatform,
    )

import custom_components.ecoflow_iot as integration
from custom_components.ecoflow_iot.ble import climate as ble_climate
from custom_components.ecoflow_iot.const import (
    CONF_ACCESS_KEY,
    CONF_ADDRESS,
    CONF_DEVICE_NAME,
    CONF_ENABLE_MQTT,
    CONF_INVERT_GRID_SIGN,
    CONF_LAST_HOLDING_PROXY,
    CONF_LOCAL_NAME,
    CONF_MODEL,
    CONF_MQTT_INSECURE_TLS,
    CONF_MQTT_REFRESH_INTERVAL,
    CONF_MQTT_STALE_SECONDS,
    CONF_POLL_INTERVAL,
    CONF_PREFERRED_PROXY,
    CONF_REGION,
    CONF_RESET_GRID_ENERGY,
    CONF_SECRET_KEY,
    CONF_SERIAL,
    CONF_TRANSPORT,
    CONF_UPDATE_PERIOD,
    CONF_USER_ID,
    DATA_RESET_ENERGY_IDS,
    DEFAULT_PREFERRED_PROXY,
    DOMAIN,
    RESET_ENERGY_KEYS,
    TRANSPORT_BLE,
)
from custom_components.ecoflow_iot.devices.base import (
    EcoFlowIntegralSensorEntityDescription,
)
from custom_components.ecoflow_iot.models import DeviceState
from custom_components.ecoflow_iot.sensor import EcoFlowIntegralSensor

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

SERIAL = "R631ZEB4SF9X0001"


# ---------------------------------------------------------------------------
# Options flows
# ---------------------------------------------------------------------------


class _FakeBleCoordinator:
    """Stands in for the live link: records what the options flow tells it."""

    def __init__(self, preferred_proxy: str = DEFAULT_PREFERRED_PROXY) -> None:
        self.preferred_proxy = preferred_proxy
        self.configured: list[dict[str, Any]] = []

    def configure(self, **settings: Any) -> None:
        self.configured.append(settings)

    async def async_stop(self) -> None:
        """Called when Home Assistant unloads the entry at the end of a test."""


def _add_ble_entry(
    hass: HomeAssistant,
    *,
    state: ConfigEntryState = ConfigEntryState.LOADED,
    coordinator: _FakeBleCoordinator | None = None,
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="River 3 Plus",
        data={
            CONF_TRANSPORT: TRANSPORT_BLE,
            CONF_ADDRESS: "AA:BB:CC:DD:EE:01",
            CONF_SERIAL: SERIAL,
            CONF_LOCAL_NAME: "EF-R631XXXX",
            CONF_MODEL: "River 3 Plus",
            CONF_DEVICE_NAME: "River 3 Plus",
            CONF_USER_ID: "1234567890",
        },
        # State the form knows nothing about; saving the form must keep it.
        options={CONF_LAST_HOLDING_PROXY: "living-room-proxy"},
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, state)
    if coordinator is not None:
        entry.runtime_data = coordinator
    return entry


async def _save_options(
    hass: HomeAssistant, entry: MockConfigEntry, user_input: dict[str, Any]
) -> dict[str, Any]:
    """Open the entry's options flow, submit ``user_input`` and return the result."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    return result


@pytest.fixture
def reloads(hass: HomeAssistant):
    """Record the reloads Home Assistant schedules instead of running them."""
    with patch.object(hass.config_entries, "async_schedule_reload") as schedule:
        yield schedule


async def test_ble_options_apply_the_period_without_dropping_the_link(
    hass: HomeAssistant, enable_bluetooth: None, reloads: MagicMock
) -> None:
    """A new report interval reaches the live link; the entry is not reloaded."""
    coordinator = _FakeBleCoordinator()
    entry = _add_ble_entry(hass, coordinator=coordinator)

    await _save_options(
        hass, entry, {CONF_UPDATE_PERIOD: 30, CONF_PREFERRED_PROXY: ""}
    )

    assert coordinator.configured == [{"update_period": 30}]
    reloads.assert_not_called()
    assert entry.options[CONF_UPDATE_PERIOD] == 30
    # The proxy that last held the link is bookkeeping, not a form field.
    assert entry.options[CONF_LAST_HOLDING_PROXY] == "living-room-proxy"


async def test_ble_options_reload_the_entry_when_the_proxy_changes(
    hass: HomeAssistant, enable_bluetooth: None, reloads: MagicMock
) -> None:
    """A different preferred proxy needs a new link, so the entry reloads once."""
    coordinator = _FakeBleCoordinator()
    entry = _add_ble_entry(hass, coordinator=coordinator)

    await _save_options(
        hass, entry, {CONF_UPDATE_PERIOD: 10, CONF_PREFERRED_PROXY: "kitchen-proxy"}
    )

    reloads.assert_called_once_with(entry.entry_id)
    # The reload sets the new interval up itself; the old link is not touched.
    assert coordinator.configured == []
    assert entry.options[CONF_PREFERRED_PROXY] == "kitchen-proxy"


async def test_ble_options_for_an_entry_that_is_not_loaded(
    hass: HomeAssistant, enable_bluetooth: None, reloads: MagicMock
) -> None:
    """An entry waiting to retry has no link to change; saving must still work."""
    entry = _add_ble_entry(hass, state=ConfigEntryState.SETUP_RETRY)

    await _save_options(
        hass, entry, {CONF_UPDATE_PERIOD: 20, CONF_PREFERRED_PROXY: "kitchen-proxy"}
    )

    reloads.assert_not_called()
    assert entry.options[CONF_UPDATE_PERIOD] == 20
    assert entry.options[CONF_PREFERRED_PROXY] == "kitchen-proxy"


@pytest.mark.parametrize("stored", [DEFAULT_PREFERRED_PROXY, "kitchen-proxy"])
async def test_ble_options_form_lists_the_automatic_choice_with_its_own_label(
    hass: HomeAssistant, enable_bluetooth: None, stored: str
) -> None:
    """"No preferred proxy" is the empty value, which cannot be a translation key.

    hassfest rejects an empty key in the strings, so the choice carries its own
    label; an entry that never named a proxy keeps showing it as selected.
    """
    entry = _add_ble_entry(hass)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_PREFERRED_PROXY: stored}
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] is FlowResultType.FORM
    schema = result["data_schema"].schema
    marker = next(key for key in schema if key.schema == CONF_PREFERRED_PROXY)
    config = schema[marker].config
    assert marker.default() == stored
    assert config["options"][0] == {
        "value": DEFAULT_PREFERRED_PROXY,
        "label": "Automatic (strongest signal)",
    }
    if stored:
        # A proxy that is configured but offline is still listed.
        assert {"value": stored, "label": stored} in config["options"]
    assert "translation_key" not in config


_CLOUD_OPTIONS: dict[str, Any] = {
    CONF_ENABLE_MQTT: True,
    CONF_POLL_INTERVAL: 60,
    CONF_MQTT_STALE_SECONDS: 120,
    CONF_MQTT_REFRESH_INTERVAL: 30,
    CONF_MQTT_INSECURE_TLS: False,
    CONF_INVERT_GRID_SIGN: True,
}


class _FakeCloudCoordinator:
    """Enough of the cloud coordinator for the options flow and for unloading."""

    def __init__(self) -> None:
        self.devices = {
            SERIAL: SimpleNamespace(
                entity_descriptions=lambda platform: [
                    SimpleNamespace(key=key) for key in RESET_ENERGY_KEYS
                ]
            )
        }

    async def async_shutdown(self) -> None:
        """Called when Home Assistant unloads the entry at the end of a test."""


def _add_cloud_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="EcoFlow",
        data={
            CONF_REGION: "eu",
            CONF_ACCESS_KEY: "access-key",
            CONF_SECRET_KEY: "secret-key",
        },
        options=dict(_CLOUD_OPTIONS),
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.runtime_data = _FakeCloudCoordinator()
    return entry


async def test_cloud_options_reload_the_entry_when_a_value_changes(
    hass: HomeAssistant, reloads: MagicMock
) -> None:
    entry = _add_cloud_entry(hass)

    await _save_options(
        hass,
        entry,
        {**_CLOUD_OPTIONS, CONF_POLL_INTERVAL: 120, CONF_RESET_GRID_ENERGY: False},
    )

    reloads.assert_called_once_with(entry.entry_id)
    assert entry.options[CONF_POLL_INTERVAL] == 120


async def test_cloud_options_do_not_reload_when_nothing_changed(
    hass: HomeAssistant, reloads: MagicMock
) -> None:
    entry = _add_cloud_entry(hass)

    await _save_options(hass, entry, {**_CLOUD_OPTIONS, CONF_RESET_GRID_ENERGY: False})

    reloads.assert_not_called()


async def test_cloud_grid_energy_reset_forces_one_reload(
    hass: HomeAssistant, reloads: MagicMock
) -> None:
    """The queued reset only reaches the entities when the entry is rebuilt."""
    entry = _add_cloud_entry(hass)

    await _save_options(hass, entry, {**_CLOUD_OPTIONS, CONF_RESET_GRID_ENERGY: True})

    reloads.assert_called_once_with(entry.entry_id)
    # The reset is queued for the rebuilt entities to pick up ...
    queued = hass.data[DOMAIN][entry.entry_id][DATA_RESET_ENERGY_IDS]
    assert queued == {f"{SERIAL}_{key}" for key in RESET_ENERGY_KEYS}
    # ... and the checkbox itself is an action, never a stored option.
    assert CONF_RESET_GRID_ENERGY not in entry.options

    reloads.reset_mock()
    await _save_options(
        hass,
        entry,
        {**_CLOUD_OPTIONS, CONF_POLL_INTERVAL: 90, CONF_RESET_GRID_ENERGY: True},
    )

    # A change plus a reset is still a single reload.
    reloads.assert_called_once_with(entry.entry_id)


async def test_cloud_setup_registers_no_update_listener(hass: HomeAssistant) -> None:
    """Home Assistant refuses `OptionsFlowWithReload` next to an update listener."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_REGION: "eu",
            CONF_ACCESS_KEY: "access-key",
            CONF_SECRET_KEY: "secret-key",
        },
        options=dict(_CLOUD_OPTIONS),
    )
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.async_setup = AsyncMock()
    coordinator.async_shutdown = AsyncMock()
    coordinator.devices = {}
    with (
        patch.object(integration, "EcoFlowCoordinator", return_value=coordinator),
        patch.object(integration, "_async_register_card", new=AsyncMock()),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", new=AsyncMock()
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)

        assert entry.state is ConfigEntryState.LOADED
        assert not entry.update_listeners

        # The real flow manager would raise if a listener were registered.
        with patch.object(hass.config_entries, "async_schedule_reload") as reload:
            await _save_options(
                hass,
                entry,
                {**_CLOUD_OPTIONS, CONF_POLL_INTERVAL: 180, CONF_RESET_GRID_ENERGY: False},
            )
        reload.assert_called_once_with(entry.entry_id)

        assert await hass.config_entries.async_unload(entry.entry_id)


# ---------------------------------------------------------------------------
# The release_link action
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["en", "de"])
async def test_release_link_action_is_described(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, language: str
) -> None:
    """`services.yaml` and the strings exist and agree with the action's schema."""
    integration._async_register_services(hass)

    caplog.clear()
    descriptions = await async_get_all_descriptions(hass)

    assert "services.yaml" not in caplog.text
    field = descriptions[DOMAIN][integration.SERVICE_RELEASE_LINK]["fields"][
        integration.ATTR_RESUME_AFTER
    ]
    assert field["default"] == integration.DEFAULT_RESUME_AFTER
    # The selector the UI shows accepts exactly what the action's schema accepts.
    number = field["selector"]["number"]
    assert (number["min"], number["max"]) == (0, 900)
    integration.RELEASE_LINK_SCHEMA({integration.ATTR_RESUME_AFTER: number["min"]})
    integration.RELEASE_LINK_SCHEMA({integration.ATTR_RESUME_AFTER: number["max"]})
    with pytest.raises(vol.Invalid):
        integration.RELEASE_LINK_SCHEMA({integration.ATTR_RESUME_AFTER: 901})

    # Names and descriptions come from the translations, not from services.yaml.
    translations = await translation.async_get_translations(
        hass, language, "services", {DOMAIN}
    )
    prefix = f"component.{DOMAIN}.services.{integration.SERVICE_RELEASE_LINK}"
    for key in (
        f"{prefix}.name",
        f"{prefix}.description",
        f"{prefix}.fields.{integration.ATTR_RESUME_AFTER}.name",
        f"{prefix}.fields.{integration.ATTR_RESUME_AFTER}.description",
    ):
        assert translations.get(key), key


# ---------------------------------------------------------------------------
# Entity id changes (Home Assistant 2026.11 renames opted-in entities in place)
# ---------------------------------------------------------------------------


class _Coordinator(DataUpdateCoordinator[dict[str, DeviceState]]):
    """The few things `EcoFlowEntity` reads from the cloud coordinator."""

    def __init__(self, hass: HomeAssistant, entry: MockConfigEntry) -> None:
        super().__init__(
            hass,
            logging.getLogger(__name__),
            config_entry=entry,
            name="test",
            update_interval=timedelta(hours=1),
        )
        self.devices = {SERIAL: SimpleNamespace(model_name="Stream Ultra")}
        self.data = {SERIAL: DeviceState(sn=SERIAL, quota={"grid": 100.0})}


@pytest.mark.skipif(
    not hasattr(Entity, "async_entity_id_changed"),
    reason="Home Assistant before 2026.11 always removes and re-adds on a rename",
)
async def test_integral_energy_sensor_keeps_its_total_when_renamed(
    hass: HomeAssistant,
) -> None:
    entry = _add_cloud_entry(hass)
    description = EcoFlowIntegralSensorEntityDescription(
        key="grid_import_energy",
        name="Grid import energy",
        mqtt_key="grid",
        power_fn=lambda quota: quota.get("grid"),
    )
    sensor = EcoFlowIntegralSensor(_Coordinator(hass, entry), SERIAL, description)

    added: list[str] = []
    original = EcoFlowIntegralSensor.async_added_to_hass

    async def counting(self: EcoFlowIntegralSensor) -> None:
        added.append(self.entity_id)
        await original(self)

    with patch.object(EcoFlowIntegralSensor, "async_added_to_hass", counting):
        platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
        await platform.async_add_entities([sensor])

        registry = er.async_get(hass)
        old_entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{SERIAL}_grid_import_energy"
        )
        assert old_entity_id is not None
        sensor._energy_wh = 123.4  # noqa: SLF001 - energy accumulated so far
        sensor.async_write_ha_state()
        assert hass.states.get(old_entity_id).state == "123.4"

        new_entity_id = "sensor.renamed_grid_import_energy"
        registry.async_update_entity(old_entity_id, new_entity_id=new_entity_id)
        await hass.async_block_till_done()

    # Renamed in place: the same entity object carries on, it is not rebuilt.
    assert added == [old_entity_id]
    assert sensor.entity_id == new_entity_id
    assert hass.states.get(old_entity_id) is None
    assert hass.states.get(new_entity_id).state == "123.4"
    assert sensor.native_value == 123.4


# ---------------------------------------------------------------------------
# Climate temperature members (renamed with the native_ prefix in 2026.11)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not hasattr(ClimateEntity, "native_temperature_unit"),
    reason="Home Assistant before 2026.11 only knows the old temperature names",
)
def test_ble_climate_provides_the_native_temperature_members(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """2026.11 logs a warning for every climate class still on the old names."""

    class OldNames(ClimateEntity):  # what the integration looked like before
        @property
        def temperature_unit(self) -> str:
            return "°C"

        @property
        def current_temperature(self) -> float | None:
            return None

    assert "deprecated" in caplog.text, "Home Assistant no longer reports old names"

    # Home Assistant reports when a class is created, which happened at import.
    # Create the integration's climate class again, in a module of its own.
    caplog.clear()
    spec = importlib.util.spec_from_file_location(
        f"{ble_climate.__name__}_again", ble_climate.__file__
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert "deprecated" not in caplog.text
    # What is served is the integration's own property, not a shim Home
    # Assistant put in place of a missing native_ name.
    for name in (
        "native_temperature_unit",
        "native_current_temperature",
        "native_target_temperature",
        "native_target_temperature_low",
        "native_target_temperature_high",
    ):
        assert isinstance(vars(module.EcoFlowBleClimate)[name], property), name
