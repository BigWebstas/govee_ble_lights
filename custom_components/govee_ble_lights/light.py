from __future__ import annotations

import array
import asyncio
import contextlib
import gzip
import logging
import random
from datetime import timedelta
from functools import lru_cache
from typing import NamedTuple

from enum import IntEnum
import bleak_retry_connector
from bleak_retry_connector import BleakClientWithServiceCache

from bleak import BleakClient
from bleak.exc import BleakCharacteristicNotFoundError, BleakError
from govee_local_api import GoveeDevice
from homeassistant.components import bluetooth
from homeassistant.components.light import (ATTR_BRIGHTNESS, ATTR_RGB_COLOR, ATTR_EFFECT, ColorMode, LightEntity,
                                            LightEntityFeature, ATTR_COLOR_TEMP_KELVIN)

from homeassistant.core import HomeAssistant, callback
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import homeassistant.util.color as color_util

from .const import DOMAIN
from pathlib import Path
import json
from .coordinator import SCAN_INTERVAL
from .govee_crypto import (ENCRYPTION_VERSION_AES_GCM, EncryptedSession, GoveeCryptoError, LegacyEncryptedSession,
                           parse_encryption_version)
from .govee_utils import prepareMultiplePacketsData
import base64
import homeassistant.util.dt as dt_util
from . import Hub

_LOGGER = logging.getLogger(__name__)

UUID_CONTROL_CHARACTERISTIC = '00010203-0405-0607-0809-0a0b0c0d2b11'
UUID_NOTIFY_CHARACTERISTIC = '00010203-0405-0607-0809-0a0b0c0d2b10'
UUID_ENCRYPTION_VERSION = '00010203-0405-0607-0809-0a0b0c0d2b12'
# Seconds the link is kept open after the last write, so a burst of commands shares one connection
# (and one key exchange). Writes are unacknowledged, so this also lets the last packets leave.
BLE_IDLE_HOLD = 10
# Seconds before each retry of a failed turn-on or turn-off (a newer command cancels them).
BLE_RETRY_DELAYS = (5, 15, 45)
# Lights connecting at once across the integration; adapters and proxies have few slots.
BLE_CONNECT_LIMIT = 2
BLE_CONNECT_SLOTS_KEY = "_ble_connect_slots"
# How often each light's power and brightness are read back.
BLE_POLL_INTERVAL = timedelta(minutes=5)
# The first read happens a random number of seconds after startup, so lights do not all connect together.
BLE_FIRST_POLL_DELAY = (10, 60)
# Minimum seconds between reads triggered by advertisements from an unavailable light.
BLE_REAPPEAR_POLL_GAP = 60
# Consecutive failed operations before a light is shown as unavailable.
BLE_UNAVAILABLE_AFTER = 3
# Consecutive failed handshakes before a remembered encryption scheme is detected again.
BLE_SCHEME_FORGET_AFTER = 3
# Errors that mean "the light could not be reached"; callers see them all as ConnectionError.
BLE_LINK_ERRORS = (BleakError, TimeoutError, OSError, EOFError, GoveeCryptoError)
# Seconds after sending a power command before querying `aa 01` to confirm the light acted on it.
BLE_VERIFY_DELAY = 0.25
# Seconds to wait for the `aa 01` power-status reply.
BLE_VERIFY_TIMEOUT = 1.0
# Total attempts (initial send + resends) when the light reports the wrong power state.
BLE_POWER_VERIFY_ATTEMPTS = 2
# Brief pause after v1 key confirmation so the light activates its session key before the first command.
BLE_V1_CONFIRM_DELAY = 0.05
# Cap on buffered unsolicited BLE notifications per connection.
BLE_NOTIFY_QUEUE_MAX = 64
# Key in hass.data[DOMAIN] tracking active BLE light entities so idle links can be preempted.
BLE_LIGHTS_KEY = "_ble_lights"
# Seconds segment writes are collected before being sent, so segments set together share frames.
BLE_SEGMENT_BATCH_WINDOW = 0.1
# Seconds to wait for the reply to a key exchange with a light already known to be encrypted...
BLE_HANDSHAKE_TIMEOUT = 5
# ...and for the probe that finds out whether an unknown light is encrypted (real ones answer in ms).
BLE_PROBE_TIMEOUT = 1.5
BLE_SCHEME_V1 = 'v1'
BLE_SCHEME_V2 = 'v2'
BLE_SCHEME_PLAIN = 'plain'
# Consecutive silent probes before a light is treated as plain and no longer probed.
BLE_PLAIN_AFTER_MISSES = 3
# Seconds to batch scheme changes before writing them to disk.
BLE_SCHEME_SAVE_DELAY = 1
# Models whose scene upload is framed as [0x0c, type + 0x3b] + payload[1:] instead of
# [0x02] + payload (confirmed for H70B1 from a Govee Home app capture).
PICTURE_SCENE_MODELS = ['H70B1']
# Models that upload a scene as plain `a3` packets (no 02 header) with the payload's first byte
# raised by this offset (confirmed for H6095 from a Govee Home app capture, 2026-11-17).
RAISED_TYPE_SCENE_MODELS: dict[str, int] = {'H6095': 8}
# Models that only switch to an uploaded scene after `33 05 04 <sceneCode lo> <hi> <extra>`.
# H3501, H7093 and R16D0 keep the generic `02` header (confirmed on hardware).
ACTIVATED_SCENE_MODELS = ['H6095', 'H3501', 'H7093', 'R16D0']
# Models that start their built-in scenes (a sceneCode but no payload in the catalog) from the
# activation frame alone. Must also be in ACTIVATED_SCENE_MODELS. Confirmed on hardware.
CODE_ONLY_SCENE_MODELS = ['R16D0']
# Seconds to let a light ack a scene upload before the activation frame follows (the app waits
# for the ack, which arrives within ~0.2 s).
BLE_SCENE_ACTIVATE_DELAY = 0.25

# Segments per BLE model when it differs from the 15 the segment bitmask addresses.
# R16D0: count, colour and brightness writes confirmed by `aa a5` read-back (the cloud API groups them into 3).
BLE_SEGMENT_COUNTS: dict[str, int] = {'R16D0': 7}
BLE_DEFAULT_SEGMENTS = 15
SEGMENTED_MODELS = ['H6053', 'H6072', 'H6102', 'H6199', 'H70B1', 'H6095', 'H7092', 'H619D', 'R16D0']

class LedCommand(IntEnum):
    """ A control command packet's type. """
    POWER = 0x01
    BRIGHTNESS = 0x04
    COLOR = 0x05


class LedMode(IntEnum):
    """
    The mode in which a color change happens in.
    
    Currently only manual is supported.
    """
    MANUAL = 0x02
    MICROPHONE = 0x06
    SCENES = 0x05
    SEGMENTS = 0x15


class _AckWait(NamedTuple):
    """Wait on the notify channel for a decoded frame starting with `prefix`, capped at `timeout` s."""
    prefix: int
    timeout: float


def _find_capability(capabilities: list, cap_type: str, instance: str) -> dict | None:
    for cap in capabilities:
        if cap.get('type') == cap_type and cap.get('instance') == instance:
            return cap
    return None


def _segment_count(capability: dict, default: int = 15) -> int:
    """Read the number of controllable segments from a segment_color_setting capability."""
    try:
        for field in capability['parameters']['fields']:
            if field.get('fieldName') == 'segment':
                return int(field['size']['max'])
    except (KeyError, TypeError, ValueError):
        pass
    return default


async def _load_cloud_scenes(hass: HomeAssistant, hub: Hub, sku: str, device: str, has_diy_scenes: bool) -> list[dict]:
    """Fetch the cloud scene/DIY-scene catalog for a device and cache it for later lookup."""
    scenes = []

    try:
        scenes += await hub.api.list_scenes(sku, device)
    except Exception:
        _LOGGER.exception("Failed to load light scenes for %s", sku)

    if has_diy_scenes:
        try:
            for scene in await hub.api.list_diy_scenes(sku, device):
                scenes.append({**scene, 'name': f"DIY: {scene['name']}"})
        except Exception:
            _LOGGER.exception("Failed to load DIY scenes for %s", sku)

    store = Store(hass, 1, f"{DOMAIN}/effect_list_{sku}.json")
    scenes.sort(key=lambda scene: scene['name'].casefold())
    await store.async_save(scenes)
    return scenes


async def _resolve_cloud_scene(hass: HomeAssistant, sku: str, effect_name: str) -> dict:
    """Look up a previously cached cloud scene by its display name."""
    store = Store(hass, 1, f"{DOMAIN}/effect_list_{sku}.json")
    scenes = await store.async_load()
    return next(scene for scene in scenes if scene['name'] == effect_name)


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities):
    if config_entry.entry_id in hass.data[DOMAIN]:
        hub: Hub = hass.data[DOMAIN][config_entry.entry_id]
    else:
        return

    if hub.devices is not None:
        devices = hub.devices
        for device in devices:
            if device['type'] == 'devices.types.light':
                _LOGGER.info("Adding device: %s", device)

                light_entity = GoveeAPILight(hub, device)

                lan_device = None
                if hub.lan_controller is not None:
                    lan_device = next(
                        (d for d in hub.lan_controller.devices if d.fingerprint == device["device"]), None
                    )
                    if lan_device is not None:
                        _LOGGER.info("Cloud device %s matched LAN device at %s",
                                     device["device"], lan_device.ip)

                if lan_device is not None:
                    light_entity = GoveeHybridLight(hub, device, lan_device=lan_device)

                entities = [light_entity]
                segment_cap = _find_capability(device.get("capabilities", []),
                                               'devices.capabilities.segment_color_setting',
                                               'segmentedColorRgb')
                if segment_cap is not None:
                    count = _segment_count(segment_cap)
                    _LOGGER.info("Adding %d segments for device: %s", count, device["device"])
                    entities += [GoveeAPISegmentLight(hub, device, index) for index in range(count)]
                async_add_entities(entities)
    elif hub.address is not None:
        ble_device = bluetooth.async_ble_device_from_address(hass, hub.address.upper(), True)
        # Parse the scene catalog in the executor: the entity reads it on every state write.
        await hass.async_add_executor_job(_read_catalog, config_entry.data["model"])
        ble_light = GoveeBluetoothLight(hub, ble_device, config_entry)
        entities = [ble_light]
        if ble_light._is_segmented:
            count = BLE_SEGMENT_COUNTS.get(ble_light._model, BLE_DEFAULT_SEGMENTS)
            entities += [GoveeBLESegmentLight(ble_light, index) for index in range(count)]
        async_add_entities(entities)
    elif hub.lan_controller is not None:
        async_add_entities([GoveeLANLight(device) for device in hub.lan_controller.devices])


class GoveeAPILight(CoordinatorEntity, LightEntity):
    _attr_color_mode = ColorMode.RGB
    _attr_should_poll = False

    def __init__(self, hub: Hub, device: dict) -> None:
        """Initialize an API light."""
        super().__init__(hub.coordinator, context=device["device"])

        self.hub = hub

        self._state = None
        self._brightness = None

        self.device_data = device
        self.sku = self.device_data["sku"]
        self.device = self.device_data["device"]

        self._attr_name = device["deviceName"]

        color_modes: set[ColorMode] = set()
        self._has_diy_scenes = False

        for cap in device["capabilities"]:
            if cap['instance'] == 'powerSwitch':
                color_modes.add(ColorMode.ONOFF)
            if cap['instance'] == 'brightness':
                color_modes.add(ColorMode.BRIGHTNESS)
            if cap['instance'] == 'colorTemperatureK':
                color_modes.add(ColorMode.COLOR_TEMP)
                self._attr_min_color_temp_kelvin = cap['parameters']['range']['min']
                self._attr_max_color_temp_kelvin = cap['parameters']['range']['max']
                self._attr_min_mireds = color_util.color_temperature_kelvin_to_mired(self._attr_min_color_temp_kelvin)
                self._attr_max_mireds = color_util.color_temperature_kelvin_to_mired(self._attr_max_color_temp_kelvin)
            if cap['instance'] == 'colorRgb':
                color_modes.add(ColorMode.RGB)
            if cap['instance'] == 'lightScene':
                self._attr_supported_features = LightEntityFeature(
                    LightEntityFeature.EFFECT | LightEntityFeature.FLASH | LightEntityFeature.TRANSITION
                )
            if cap['instance'] == 'diyScene':
                self._has_diy_scenes = True
                self._attr_supported_features = LightEntityFeature(
                    LightEntityFeature.EFFECT | LightEntityFeature.FLASH | LightEntityFeature.TRANSITION
                )

        if ColorMode.ONOFF in color_modes:
            self._attr_supported_color_modes = {ColorMode.ONOFF}
        if ColorMode.BRIGHTNESS in color_modes:
            self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        if ColorMode.COLOR_TEMP in color_modes:
            self._attr_supported_color_modes = {ColorMode.COLOR_TEMP}
        if ColorMode.RGB in color_modes:
            self._attr_supported_color_modes = {ColorMode.RGB}

        self._state = None
        self._brightness = None

    @property
    def device_info(self) -> dict:
        return {
            "identifiers": {(DOMAIN, self.device)},
            "name": self.device_data["deviceName"],
            "manufacturer": "Govee",
            "model": self.sku,
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self.coordinator.async_request_refresh()
        await self.update_scenes()

    @property
    def available(self) -> bool:
        return super().available and (self.coordinator.data or {}).get(self.device) is not None

    def _handle_coordinator_update(self) -> None:
        state = (self.coordinator.data or {}).get(self.device)
        if state is not None:
            for cap in state["capabilities"]:
                if cap['instance'] == 'powerSwitch':
                    self._state = cap['state']['value'] == 1
                if cap['instance'] == 'brightness':
                    self._brightness = cap['state']['value']
                if cap['instance'] == 'colorTemperatureK':
                    value = cap['state']['value']
                    if value != 0:
                        self._attr_color_temp_kelvin = value
                        self._attr_color_temp = color_util.color_temperature_kelvin_to_mired(value)
                if cap['instance'] == 'colorRgb':
                    num = cap['state']['value']
                    self._attr_rgb_color = ((num >> 16) & 0xFF, (num >> 8) & 0xFF, num & 0xFF)
        super()._handle_coordinator_update()

    async def update_scenes(self):
        if LightEntityFeature.EFFECT not in self.supported_features:
            return
        if self._attr_effect_list:
            return

        _LOGGER.info("Updating device effects: %s", self.device_data)
        scenes = await _load_cloud_scenes(self.hass, self.hub, self.sku, self.device, self._has_diy_scenes)
        self._attr_effect_list = [scene['name'] for scene in scenes]
        self.async_write_ha_state()

    @property
    def name(self) -> str:
        return self._attr_name

    @property
    def unique_id(self) -> str:
        return self.device

    @property
    def brightness(self):
        return self._brightness

    @property
    def is_on(self) -> bool | None:
        return self._state

    async def async_turn_on(self, **kwargs) -> None:
        self._state = True

        if ATTR_BRIGHTNESS in kwargs:
            brightness = kwargs.get(ATTR_BRIGHTNESS, 255)
            await self.hub.api.set_brightness(self.sku, self.device, (brightness / 255) * 100)
            self._brightness = brightness

        if ATTR_RGB_COLOR in kwargs:
            red, green, blue = kwargs.get(ATTR_RGB_COLOR)
            await self.hub.api.set_color_rgb(self.sku, self.device, red, green, blue)
            self._attr_effect = None

        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            kelvin = kwargs.get(ATTR_COLOR_TEMP_KELVIN)
            await self.hub.api.set_color_temp(self.sku, self.device, kelvin)
            self._attr_effect = None

        if ATTR_EFFECT in kwargs:
            effect_name = kwargs.get(ATTR_EFFECT)
            scene = await _resolve_cloud_scene(self.hass, self.sku, effect_name)
            _LOGGER.info("Set scene: %s", scene)
            instance = 'diyScene' if isinstance(scene['value'], int) else 'lightScene'
            await self.hub.api.set_scene(self.sku, self.device, scene['value'], instance)
            self._attr_effect = effect_name

        await self.hub.api.toggle_power(self.sku, self.device, 1)
        # Govee's state endpoint doesn't report the active scene, so it's tracked optimistically.
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        await self.hub.api.toggle_power(self.sku, self.device, 0)
        self._state = False


class _SegmentLight(LightEntity):
    """One controllable segment of a Govee light.

    Neither the cloud API nor BLE offers per-segment power or state read-back, so
    on/off is emulated with segmented brightness and the state here is optimistic.
    Subclasses supply the transport via `_send_color` and `_send_brightness`.
    """

    _attr_color_mode = ColorMode.RGB
    _attr_supported_color_modes = {ColorMode.RGB}
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, index: int, unique_id: str) -> None:
        self._index = index
        self._attr_name = f"Segment {index + 1}"
        self._attr_unique_id = unique_id

        self._state = None
        self._brightness = 255
        self._attr_rgb_color = (255, 255, 255)

    async def _send_color(self, red: int, green: int, blue: int) -> None:
        raise NotImplementedError

    async def _send_brightness(self, percent: int) -> None:
        raise NotImplementedError

    @property
    def is_on(self) -> bool | None:
        return self._state

    @property
    def brightness(self):
        return self._brightness

    async def async_turn_on(self, **kwargs) -> None:
        if ATTR_RGB_COLOR in kwargs:
            red, green, blue = kwargs[ATTR_RGB_COLOR]
            await self._send_color(red, green, blue)
            self._attr_rgb_color = (red, green, blue)

        if ATTR_BRIGHTNESS in kwargs:
            brightness = kwargs[ATTR_BRIGHTNESS]
            await self._send_brightness(round(brightness / 255 * 100))
            self._brightness = brightness
        elif ATTR_RGB_COLOR not in kwargs:
            # Plain toggle on: re-assert the last colour so the segment lights up.
            red, green, blue = self._attr_rgb_color
            await self._send_color(red, green, blue)

        self._state = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        await self._send_brightness(0)
        self._state = False
        self.async_write_ha_state()


class GoveeAPISegmentLight(_SegmentLight):
    """One segment of a Govee light, driven through the cloud API."""

    def __init__(self, hub: Hub, device: dict, index: int) -> None:
        super().__init__(index, f"{device['device']}_segment_{index}")
        self.hub = hub
        self.device_data = device
        self.sku = device["sku"]
        self.device = device["device"]

    @property
    def device_info(self) -> dict:
        return {
            "identifiers": {(DOMAIN, self.device)},
            "name": self.device_data["deviceName"],
            "manufacturer": "Govee",
            "model": self.sku,
        }

    async def _send_color(self, red: int, green: int, blue: int) -> None:
        await self.hub.api.set_segment_rgb(self.sku, self.device, [self._index], red, green, blue)

    async def _send_brightness(self, percent: int) -> None:
        await self.hub.api.set_segment_brightness(self.sku, self.device, [self._index], percent)


class GoveeLANLight(LightEntity):
    """A Govee light controlled over the local network (LAN UDP API).

    State is pushed by the govee-local-api controller's own status-poll and
    discovery loop, so this entity doesn't poll on its own.
    """

    _attr_color_mode = ColorMode.RGB
    _attr_supported_color_modes = {ColorMode.RGB}
    _attr_should_poll = False

    def __init__(self, device: GoveeDevice) -> None:
        self._device = device
        self._attr_name = "GOVEE Light"
        self._attr_unique_id = device.fingerprint

    @property
    def device_info(self) -> dict:
        return {
            "identifiers": {(DOMAIN, self._device.fingerprint)},
            "name": "GOVEE Light",
            "manufacturer": "Govee",
            "model": self._device.sku,
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._device.set_update_callback(lambda device: self.async_write_ha_state())

    async def async_will_remove_from_hass(self) -> None:
        self._device.set_update_callback(None)
        await super().async_will_remove_from_hass()

    @property
    def available(self) -> bool:
        # getattr guard: is_connected was added in govee-local-api 3.0.0; an
        # older cached install (unpinned before this integration required
        # >=3.0.0) would otherwise crash every state update.
        return getattr(self._device, "is_connected", True)

    @property
    def is_on(self) -> bool | None:
        return self._device.on

    @property
    def brightness(self):
        return round(self._device.brightness / 100 * 255)

    @property
    def rgb_color(self):
        return self._device.rgb_color

    async def async_turn_on(self, **kwargs) -> None:
        if ATTR_RGB_COLOR in kwargs:
            red, green, blue = kwargs[ATTR_RGB_COLOR]
            await self._device.set_rgb_color(red, green, blue)

        if ATTR_BRIGHTNESS in kwargs:
            brightness = kwargs[ATTR_BRIGHTNESS]
            await self._device.set_brightness(round(brightness / 255 * 100))

        await self._device.turn_on()

    async def async_turn_off(self, **kwargs) -> None:
        await self._device.turn_off()


_JSONS_DIR = Path(__file__).parent / "jsons"


@lru_cache(maxsize=1)
def _catalog_aliases() -> dict[str, str]:
    """Map models whose scene catalog is identical to another shipped model."""
    aliases_path = _JSONS_DIR / "aliases.json"
    if not aliases_path.is_file():
        return {}
    return json.loads(aliases_path.read_text())


@lru_cache(maxsize=None)
def _read_catalog(model: str) -> dict:
    """Parse a model's scene catalog once; callers must treat the result as read-only."""
    canonical = _catalog_aliases().get(model, model)
    gz_path = _JSONS_DIR / f"{canonical}.json.gz"
    if gz_path.is_file():
        return json.loads(gzip.decompress(gz_path.read_bytes()))
    return json.loads((_JSONS_DIR / f"{canonical}.json").read_text())


class GoveeBLEControlMixin:
    """Shared BLE packet-building and local effect-catalog logic.

    Expects the including class to set `self._model`, `self._is_segmented`
    and `self._ble_device`, and to implement a `unique_id` property (used as
    the connection cache key).
    """

    def _load_effects_json(self) -> dict:
        return _read_catalog(self._model)

    def _iter_effects(self):
        """Yield (name, categoryName, categoryIdx, sceneIdx, lightEffectIdx, specialEffectIdx)
        for every applicable scene. specialEffectIdx == -1 means use the lightEffect's own
        scenceParam.

        Govee ships each scene either as a base payload on the lightEffect (`scenceParam`)
        or as per-SKU variants under `specialEffect`. Older code only read `specialEffect`,
        which for many models is empty or tagged for other SKUs, so most scenes never showed.
        """
        json_data = self._load_effects_json()
        for categoryIdx, category in enumerate(json_data['data']['categories']):
            for sceneIdx, scene in enumerate(category['scenes']):
                for leffectIdx, lightEffect in enumerate(scene['lightEffects']):
                    specials = lightEffect.get('specialEffect') or []
                    matched = [
                        idx for idx, se in enumerate(specials)
                        if se.get('scenceParam') and self._model in se.get('supportSku', [])
                    ]
                    if matched:
                        seffectIdxs = matched
                    elif lightEffect.get('scenceParam'):
                        seffectIdxs = [-1]
                    else:
                        seffectIdxs = [idx for idx, se in enumerate(specials) if se.get('scenceParam')][:1]
                        if not seffectIdxs and self._model in CODE_ONLY_SCENE_MODELS and lightEffect.get('sceneCode'):
                            seffectIdxs = [-1]  # built-in scene: started by its code, nothing to upload

                    for seffectIdx in seffectIdxs:
                        name = lightEffect.get('scenceName') or scene['sceneName']
                        if len(scene['lightEffects']) > 1 and scene['sceneName'] not in name:
                            name = f"{scene['sceneName']} {name}"  # a lone "C" means nothing in the effect list
                        yield name, category['categoryName'], categoryIdx, sceneIdx, leffectIdx, seffectIdx

    def _effect_map(self) -> dict[str, tuple[int, int, int, int]]:
        """Map each displayed effect name to its (categoryIdx, sceneIdx, lightEffectIdx,
        specialEffectIdx).

        Displayed names match the plain scene names cloud-API devices show (e.g. "Fall")
        instead of the raw category/index-suffixed form, since BLE devices have no cloud
        catalog to resolve a selection by cloud scene id - the name itself has to double as
        the lookup key. Govee reuses scene names across (and even within) categories, so a
        name is disambiguated with its category in parentheses when it collides with
        another, and with a counter on top of that for same-name-same-category scenes.
        """
        cached = getattr(self, "_effect_map_cache", None)
        if cached is not None:
            return cached
        entries = list(self._iter_effects())
        counts: dict[str, int] = {}
        for name, *_ in entries:
            counts[name] = counts.get(name, 0) + 1

        mapping: dict[str, tuple[int, int, int, int]] = {}
        for name, category_name, categoryIdx, sceneIdx, leffectIdx, seffectIdx in entries:
            label = f"{name} ({category_name})" if counts[name] > 1 else name
            if label in mapping:
                suffix = 2
                while f"{label} #{suffix}" in mapping:
                    suffix += 1
                label = f"{label} #{suffix}"
            mapping[label] = (categoryIdx, sceneIdx, leffectIdx, seffectIdx)
        self._effect_map_cache = mapping
        return mapping

    def _resolve_effect_param(self, categoryIdx: int, sceneIdx: int, leffectIdx: int, seffectIdx: int) -> str:
        lightEffect = self._load_effects_json()['data']['categories'][categoryIdx]['scenes'][sceneIdx]['lightEffects'][
            leffectIdx]
        if seffectIdx < 0:
            return lightEffect.get('scenceParam') or ''
        return lightEffect['specialEffect'][seffectIdx]['scenceParam']

    def _local_ble_effect_list(self) -> list[str]:
        return sorted(self._effect_map(), key=str.casefold)

    def _build_ble_on_commands(self, **kwargs) -> list[bytes]:
        commands = [self._prepareSinglePacketData(LedCommand.POWER, [0x1])]

        if ATTR_BRIGHTNESS in kwargs:
            brightness = kwargs.get(ATTR_BRIGHTNESS, 255)
            # The BLE brightness byte is a 0-100 percentage; Home Assistant's value is 0-255.
            commands.append(self._prepareSinglePacketData(LedCommand.BRIGHTNESS, [round(brightness / 255 * 100)]))

        if ATTR_RGB_COLOR in kwargs:
            red, green, blue = kwargs.get(ATTR_RGB_COLOR)

            if self._is_segmented:
                commands.append(self._prepareSinglePacketData(LedCommand.COLOR,
                                                              [LedMode.SEGMENTS, 0x01, red, green, blue, 0x00, 0x00, 0x00,
                                                               0x00, 0x00, 0xFF, 0x7F]))
            else:
                commands.append(self._prepareSinglePacketData(LedCommand.COLOR, [LedMode.MANUAL, red, green, blue]))
        if ATTR_EFFECT in kwargs:
            effect = kwargs.get(ATTR_EFFECT)
            if len(effect) > 0:
                categoryIndex, sceneIndex, lightEffectIndex, specialEffectIndex = self._effect_map()[effect]

                scene_param = self._resolve_effect_param(categoryIndex, sceneIndex, lightEffectIndex,
                                                         specialEffectIndex)

                if scene_param:
                    commands.extend(self._build_scene_packets(base64.b64decode(scene_param)))
                if self._model in ACTIVATED_SCENE_MODELS:
                    scene_code = self._resolve_effect_code(categoryIndex, sceneIndex, lightEffectIndex)
                    if scene_param:
                        commands.append(_AckWait(0xA3, BLE_SCENE_ACTIVATE_DELAY))  # upload ack (or timeout)
                    commands.append(self._build_scene_activate_command(scene_code))

        return commands

    def _resolve_effect_code(self, categoryIdx: int, sceneIdx: int, leffectIdx: int) -> int:
        lightEffect = self._load_effects_json()['data']['categories'][categoryIdx]['scenes'][sceneIdx]['lightEffects'][
            leffectIdx]
        return int(lightEffect['sceneCode'])

    def _build_scene_activate_command(self, scene_code: int) -> bytes:
        """`33 05 04 <code lo> <code hi> <extra>`; the app's per-scene extra byte is not understood, so 0."""
        return self._prepareSinglePacketData(LedCommand.COLOR, [0x04, *scene_code.to_bytes(2, "little"), 0x00])

    def _build_scene_packets(self, scene: bytes) -> list:
        """Split a catalog scene payload into the chunked 0xa3 packets the light expects."""
        if self._model in RAISED_TYPE_SCENE_MODELS:
            header, scene = [], bytes([(scene[0] + RAISED_TYPE_SCENE_MODELS[self._model]) & 0xFF]) + scene[1:]
        elif self._model in PICTURE_SCENE_MODELS:
            header, scene = [], bytes([0x0c, scene[0] + 0x3b]) + scene[1:]
        else:
            header = [0x02]
        return prepareMultiplePacketsData(0xa3, array.array('B', header), array.array('B', scene))

    @staticmethod
    def _mask_bytes(mask: int) -> list[int]:
        """Little-endian 2-byte segment bitmask (bit i = segment i)."""
        return list(mask.to_bytes(2, "little"))

    def _build_segment_color_command(self, mask: int, red: int, green: int, blue: int) -> bytes:
        return self._prepareSinglePacketData(
            LedCommand.COLOR,
            [LedMode.SEGMENTS, 0x01, red, green, blue, 0x00, 0x00, 0x00, 0x00, 0x00, *self._mask_bytes(mask)])

    def _build_segment_brightness_command(self, mask: int, percent: int) -> bytes:
        return self._prepareSinglePacketData(
            LedCommand.COLOR, [LedMode.SEGMENTS, 0x02, percent, *self._mask_bytes(mask)])

    async def _write_segment(self, kind: str, value, index: int) -> None:
        """Queue one segment's colour ("color", (r, g, b)) or brightness ("brightness", percent).

        Writes arriving within BLE_SEGMENT_BATCH_WINDOW are merged: segments given the same value
        share one frame, and all frames go out over one connection. A segment queued twice keeps
        its last value. Every caller waits for the batch, so each still sees the write's outcome.
        """
        bit = 1 << index
        for key in self._segment_pending:
            if key[0] == kind:
                self._segment_pending[key] &= ~bit
        key = (kind, value)
        self._segment_pending[key] = self._segment_pending.get(key, 0) | bit
        if self._segment_flush is None:
            self._segment_flush = asyncio.ensure_future(self._flush_segments())
        await asyncio.shield(self._segment_flush)  # one caller giving up must not cancel the batch

    async def _flush_segments(self) -> None:
        await asyncio.sleep(BLE_SEGMENT_BATCH_WINDOW)
        pending, self._segment_pending, self._segment_flush = self._segment_pending, {}, None
        commands = [
            self._build_segment_color_command(mask, *value) if kind == "color"
            else self._build_segment_brightness_command(mask, value)
            for (kind, value), mask in pending.items() if mask
        ]
        await self._write_ble_commands(commands)

    def _build_ble_off_command(self) -> bytes:
        return self._prepareSinglePacketData(LedCommand.POWER, [0x0])

    async def _write_ble_commands(self, commands: list, *, verify_power: bool | None = None) -> None:
        """Write every command, connecting first if no link is open; the link then stays open.

        A light accepts one connection at a time and adapters/proxies have few slots, so the link
        is closed BLE_IDLE_HOLD seconds after the last write rather than held for the entity's
        lifetime (and released sooner if another Govee BLE light needs a slot). If a write on a
        link kept from an earlier call fails (the light may have dropped it silently), it is
        retried once on a fresh connection. When `verify_power` is set, the power state is read
        back via `aa 01` and the commands are resent if the light reports the wrong state.
        """
        async with self._ble_lock:
            await self._write_ble_commands_locked(commands, verify_power=verify_power)

    async def _write_ble_commands_locked(self, commands: list, *, verify_power: bool | None = None) -> None:
        self._cancel_idle_close()
        reused = self._ble_client is not None and self._ble_client.is_connected
        try:
            try:
                await self._send_on_link(commands)
            except Exception as err:
                if not reused:
                    raise
                _LOGGER.debug("Kept link to %s failed (%s), retrying on a new connection", self.unique_id, err)
                await self._drop_link()
                reused = False
                await self._send_on_link(commands)

            if verify_power is not None:
                await self._verify_and_retry_power(commands, verify_power, reused=reused)
        except Exception as err:
            if self._ble_scheme == BLE_SCHEME_PLAIN:  # the "plain" guess may be wrong: detect again next time
                self._ble_probe_misses = 0
                self._set_ble_scheme(None)
            if isinstance(err, BLE_LINK_ERRORS) and not isinstance(err, ConnectionError):
                raise ConnectionError(f"Bluetooth error with {self.unique_id}: {err!r}") from err
            raise
        self._arm_idle_close()

    async def _verify_and_retry_power(self, commands: list, expected_on: bool, *, reused: bool) -> None:
        """Confirm via `aa 01` that the light reached `expected_on`; resend once if it did not."""
        action = "on" if expected_on else "off"
        for attempt in range(BLE_POWER_VERIFY_ATTEMPTS):
            if BLE_VERIFY_DELAY > 0:
                await asyncio.sleep(BLE_VERIFY_DELAY)
            try:
                actual = await self._read_power()
            except Exception as err:
                if not reused:
                    await self._drop_link()
                    raise
                _LOGGER.debug(
                    "Status check on kept link to %s failed (%s), reconnecting and retrying turn_%s",
                    self.unique_id, err, action,
                )
                await self._drop_link()
                reused = False
                await self._send_on_link(commands)
                continue

            if actual is expected_on:
                return

            if actual is None:
                # Every encrypted light answers `aa 01`, so silence there means it ignored us.
                if not self._ble_supports_status and self._ble_scheme not in (BLE_SCHEME_V1, BLE_SCHEME_V2):
                    _LOGGER.debug("No power status reply from %s; accepting optimistically", self.unique_id)
                    return
                if attempt + 1 >= BLE_POWER_VERIFY_ATTEMPTS:
                    await self._drop_link()
                    raise ConnectionError(f"{self.unique_id} did not confirm turning {action}")
                _LOGGER.debug(
                    "No power status reply from %s on %s link; reconnecting and retrying turn_%s",
                    self.unique_id, "kept" if reused else "fresh", action,
                )
                await self._drop_link()
                reused = False
                await self._send_on_link(commands)
                continue

            # Light explicitly reported the opposite power state.
            if attempt + 1 >= BLE_POWER_VERIFY_ATTEMPTS:
                raise ConnectionError(f"{self.unique_id} did not turn {action}")
            _LOGGER.warning("%s still %s after turn_%s, retrying", self.unique_id, "on" if actual else "off", action)
            if reused:
                await self._drop_link()
                reused = False
            await self._send_on_link(commands)

    def _ble_connect_slot(self):
        """A shared limit on simultaneous connection attempts across all Govee BLE lights."""
        data = getattr(getattr(self, "hass", None), "data", None)
        if not isinstance(data, dict):
            return contextlib.nullcontext()
        domain_data = data.setdefault(DOMAIN, {})
        if BLE_CONNECT_SLOTS_KEY not in domain_data:
            domain_data[BLE_CONNECT_SLOTS_KEY] = asyncio.Semaphore(BLE_CONNECT_LIMIT)
        return domain_data[BLE_CONNECT_SLOTS_KEY]

    async def _ensure_link(self) -> None:
        """Connect and run the key exchange unless a link is already open. Call with the lock held."""
        if self._ble_client is not None and self._ble_client.is_connected:
            return
        await self._drop_link()
        async with self._ble_connect_slot():
            await self._release_other_idle_links()
            client = await self._connectBluetooth()
            try:
                self._ble_session = await self._open_encrypted_session(client)
            except BaseException:
                self._ble_replies = None
                self._ble_notify_started = False
                await client.disconnect()
                raise
            self._ble_client = client

    async def _send_on_link(self, commands: list) -> None:
        await self._ensure_link()
        self._drain_replies()
        try:
            for command in commands:
                if isinstance(command, _AckWait):
                    await self._wait_for_ack(command.prefix, command.timeout)
                    continue
                if isinstance(command, float):  # a pause between frames, not a frame
                    await asyncio.sleep(command)
                    continue
                await self._ble_client.write_gatt_char(
                    UUID_CONTROL_CHARACTERISTIC,
                    self._ble_session.seal(command) if self._ble_session else command, False)
        except BaseException:
            await self._drop_link()
            raise

    async def _ensure_notify(self, client: BleakClient, *, required: bool = True) -> bool:
        """Subscribe once per connection to `2b10` using a bounded queue (no listener leak)."""
        if self._ble_notify_started and self._ble_replies is not None:
            return True
        replies: asyncio.Queue[bytes] = asyncio.Queue(maxsize=BLE_NOTIFY_QUEUE_MAX)

        def _on_notify(_sender, data) -> None:
            if replies.full():
                try:
                    replies.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            replies.put_nowait(bytes(data))

        try:
            await client.start_notify(UUID_NOTIFY_CHARACTERISTIC, _on_notify)
        except BleakCharacteristicNotFoundError:
            if required:
                raise
            return False
        self._ble_replies = replies
        self._ble_notify_started = True
        return True

    def _drain_replies(self) -> None:
        if self._ble_replies is None:
            return
        while True:
            try:
                self._ble_replies.get_nowait()
            except asyncio.QueueEmpty:
                break

    def _decode_notification(self, raw: bytes) -> bytes | None:
        """Decrypt (when encrypted) and validate a 20-byte notification frame; None if foreign/corrupt."""
        if self._ble_session is not None:
            try:
                return self._ble_session.open(raw)
            except GoveeCryptoError as err:
                _LOGGER.debug("Ignoring undecryptable notification from %s: %s", self.unique_id, err)
                return None
        if len(raw) != 20:
            return None
        checksum = 0
        for b in raw[:19]:
            checksum ^= b
        if checksum != raw[19]:
            return None
        return raw

    async def _wait_for_ack(self, prefix: int, timeout: float) -> None:
        """Wait for a decoded notification starting with `prefix`, falling back to `timeout` s."""
        replies = self._ble_replies
        if replies is None:
            await asyncio.sleep(timeout)
            return
        try:
            async with asyncio.timeout(timeout):
                while self._ble_client is not None:
                    plain = self._decode_notification(await replies.get())
                    if plain is not None and plain[0] == prefix:
                        return
        except TimeoutError:
            return

    async def _query(self, command: LedCommand, valid=lambda value: True) -> int | None:
        """Send an `aa <command>` query; returns the first value byte, or None if the light is silent."""
        if self._ble_client is None or not self._ble_client.is_connected:
            return None
        if not await self._ensure_notify(self._ble_client, required=False) or self._ble_replies is None:
            return None
        replies = self._ble_replies
        self._drain_replies()
        query = self._prepareQueryPacketData(command)
        await self._ble_client.write_gatt_char(
            UUID_CONTROL_CHARACTERISTIC,
            self._ble_session.seal(query) if self._ble_session else query,
            False,
        )
        try:
            async with asyncio.timeout(BLE_VERIFY_TIMEOUT):
                while self._ble_client is not None:
                    plain = self._decode_notification(await replies.get())
                    if plain is not None and plain[0] == 0xAA and plain[1] == command and valid(plain[2]):
                        return plain[2]
        except TimeoutError:
            return None
        return None

    async def _read_power(self) -> bool | None:
        """Query power state with `aa 01`; returns True/False, or None if the light does not answer."""
        value = await self._query(LedCommand.POWER, lambda v: v in (0x00, 0x01))
        if value is None:
            return None
        if not self._ble_supports_status:
            self._ble_supports_status = True
            self._save_ble_prefs()
        self._ble_last_confirmed = dt_util.utcnow()
        return value == 0x01

    def _on_ble_disconnected(self, client: BleakClient) -> None:
        """Clear cached link state immediately when the light or proxy drops the connection."""
        if client is not self._ble_client:
            return
        self._cancel_idle_close()
        self._ble_client = None
        self._ble_session = None
        self._ble_replies = None
        self._ble_notify_started = False

    def _ble_light_registry(self) -> set | None:
        data = getattr(getattr(self, "hass", None), "data", None)
        if not isinstance(data, dict):
            return None
        return data.setdefault(DOMAIN, {}).setdefault(BLE_LIGHTS_KEY, set())

    async def _release_other_idle_links(self) -> None:
        """Close idle links held by sibling Govee BLE lights so proxy connection slots free up."""
        registry = self._ble_light_registry()
        if not registry:
            return
        idle_others = [
            other for other in list(registry)
            if other is not self and other._ble_idle_handle is not None and not other._ble_lock.locked()
        ]
        if not idle_others:
            return
        for other in idle_others:
            other._cancel_idle_close()
        await asyncio.gather(*(other._close_idle_link() for other in idle_others), return_exceptions=True)

    async def _drop_link(self) -> None:
        """Forget and hang up the open link, if any. Call with the lock held."""
        client, self._ble_client, self._ble_session = self._ble_client, None, None
        self._ble_replies = None
        self._ble_notify_started = False
        if client is not None:
            try:
                await client.disconnect()
            except Exception as err:
                _LOGGER.debug("Disconnecting %s failed: %s", self.unique_id, err)

    def _arm_idle_close(self) -> None:
        self._ble_idle_handle = asyncio.get_running_loop().call_later(BLE_IDLE_HOLD, self._start_idle_close)

    def _cancel_idle_close(self) -> None:
        if self._ble_idle_handle is not None:
            self._ble_idle_handle.cancel()
            self._ble_idle_handle = None

    def _start_idle_close(self) -> None:
        self._ble_idle_handle = None
        self._ble_close_task = asyncio.create_task(self._close_idle_link())

    async def _close_idle_link(self) -> None:
        async with self._ble_lock:
            if self._ble_idle_handle is None:  # nothing wrote while this waited for the lock
                await self._drop_link()

    async def _close_ble(self) -> None:
        """Hang up now (entity removal), waiting out any close already under way."""
        self._cancel_idle_close()
        if self._ble_close_task is not None:
            await self._ble_close_task
        async with self._ble_lock:
            await self._drop_link()

    def _set_ble_scheme(self, scheme: str | None) -> None:
        """Change the remembered scheme and persist it, so a restart does not re-learn it."""
        if scheme == self._ble_scheme:
            return
        self._ble_scheme = scheme
        if scheme in (BLE_SCHEME_V1, BLE_SCHEME_V2):
            self._ble_was_encrypted = True
        self._save_ble_prefs()

    def _save_ble_prefs(self) -> None:
        if self._scheme_store is not None:
            self._scheme_store.async_delay_save(
                lambda: {"scheme": self._ble_scheme, "encrypted": self._ble_was_encrypted,
                         "supports_status": bool(self._ble_supports_status)},
                BLE_SCHEME_SAVE_DELAY)

    async def _open_encrypted_session(self, client: BleakClient) -> EncryptedSession | LegacyEncryptedSession | None:
        """Run the key exchange the light needs; None means it takes plain frames.

        Version 2 lights say so on 2b12. Version 1 lights have no marker and ignore plain frames
        silently, so an unknown light is probed with the v1 request: a reply means v1, silence means
        plain. Encrypted results are remembered at once; a light is only remembered as plain after
        BLE_PLAIN_AFTER_MISSES silent probes in a row, so one missed reply cannot pin an encrypted
        light to plain frames. A light that has ever been encrypted is never treated as plain.
        """
        if self._ble_scheme == BLE_SCHEME_PLAIN:
            return None
        if self._ble_scheme is None and await self._reports_encryption_v2(client):
            self._set_ble_scheme(BLE_SCHEME_V2)
        probing = self._ble_scheme is None and not self._ble_was_encrypted
        session = EncryptedSession() if self._ble_scheme == BLE_SCHEME_V2 else LegacyEncryptedSession()

        await self._ensure_notify(client, required=True)
        replies = self._ble_replies
        assert replies is not None
        self._drain_replies()
        await client.write_gatt_char(UUID_CONTROL_CHARACTERISTIC, session.handshake_request(), False)
        try:
            async with asyncio.timeout(BLE_PROBE_TIMEOUT if probing else BLE_HANDSHAKE_TIMEOUT):
                while True:
                    try:
                        session.accept_handshake_response(await replies.get())
                        break
                    except GoveeCryptoError as err:  # not the reply we are waiting for
                        _LOGGER.debug("Ignoring notification from %s during handshake: %s", self.unique_id, err)
        except TimeoutError as err:
            if probing:
                self._ble_probe_misses += 1
                if self._ble_probe_misses >= BLE_PLAIN_AFTER_MISSES:
                    self._set_ble_scheme(BLE_SCHEME_PLAIN)
                return None
            self._ble_handshake_failures += 1
            if self._ble_handshake_failures >= BLE_SCHEME_FORGET_AFTER:
                self._ble_handshake_failures = 0
                self._set_ble_scheme(None)  # the remembered scheme may be stale (firmware update): detect again
            raise ConnectionError(f"Encrypted handshake with {self.unique_id} timed out") from err

        self._ble_probe_misses = 0
        self._ble_handshake_failures = 0
        if isinstance(session, LegacyEncryptedSession):
            self._set_ble_scheme(BLE_SCHEME_V1)
            await client.write_gatt_char(UUID_CONTROL_CHARACTERISTIC, session.confirm_request(), False)
            if BLE_V1_CONFIRM_DELAY > 0:
                await asyncio.sleep(BLE_V1_CONFIRM_DELAY)
        return session

    async def _reports_encryption_v2(self, client: BleakClient) -> bool:
        services = getattr(client, "services", None)
        if services is not None and callable(getattr(services, "get_characteristic", None)):
            if services.get_characteristic(UUID_ENCRYPTION_VERSION) is None:
                return False
        try:
            marker = await client.read_gatt_char(UUID_ENCRYPTION_VERSION)
        except BleakCharacteristicNotFoundError:  # no marker: not a version 2 light
            return False
        return parse_encryption_version(marker) == ENCRYPTION_VERSION_AES_GCM

    async def _connectBluetooth(self) -> BleakClient:
        # Re-resolve the device on every connect: the adapter or proxy that hears the light can
        # change after setup, which leaves the BLEDevice cached at startup pointing nowhere.
        ble_device = bluetooth.async_ble_device_from_address(self.hass, self._mac.upper(), True) or self._ble_device
        if ble_device is None:
            raise ConnectionError(f"No Bluetooth device found for {self.unique_id}")
        try:
            # establish_connection already retries internally; BleakClientWithServiceCache skips
            # GATT service discovery on reconnects.
            return await bleak_retry_connector.establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                self.unique_id,
                disconnected_callback=self._on_ble_disconnected,
            )
        except Exception as err:
            raise ConnectionError(f"Could not connect to {self.unique_id}") from err

    def _prepareQueryPacketData(self, cmd: int, payload: bytes | list[int] = ()) -> bytes:
        return self._preparePacketData(0xAA, cmd, payload)

    def _prepareSinglePacketData(self, cmd, payload):
        return self._preparePacketData(0x33, cmd, payload)

    def _preparePacketData(self, header: int, cmd, payload):
        if not isinstance(cmd, int):
            raise ValueError('Invalid command')
        if not isinstance(payload, (bytes, tuple)) and not (
                isinstance(payload, list) and all(isinstance(x, int) for x in payload)):
            raise ValueError('Invalid payload')
        if len(payload) > 17:
            raise ValueError('Payload too long')

        cmd = cmd & 0xFF
        payload = bytes(payload)

        frame = bytes([header & 0xFF, cmd]) + payload
        # pad frame data to 19 bytes (plus checksum)
        frame += bytes([0] * (19 - len(frame)))

        # The checksum is calculated by XORing all data bytes
        checksum = 0
        for b in frame:
            checksum ^= b

        frame += bytes([checksum & 0xFF])
        return frame


class GoveeBluetoothLight(LightEntity, GoveeBLEControlMixin, RestoreEntity):
    _attr_color_mode = ColorMode.RGB
    _attr_supported_color_modes = {ColorMode.RGB}
    _attr_supported_features = LightEntityFeature(
        LightEntityFeature.EFFECT | LightEntityFeature.FLASH | LightEntityFeature.TRANSITION)
    _attr_should_poll = False  # state is read on this entity's own, staggered schedule

    def __init__(self, hub: Hub, ble_device, config_entry: ConfigEntry) -> None:
        """Initialize an bluetooth light."""
        self._mac = hub.address
        self._model = config_entry.data["model"]
        self._is_segmented = self._model in SEGMENTED_MODELS
        self._ble_device = ble_device
        self._ble_lock = asyncio.Lock()
        self._ble_scheme: str | None = None  # BLE_SCHEME_*, learned from the first successful handshake
        self._ble_probe_misses = 0
        self._ble_was_encrypted = False
        self._ble_handshake_failures = 0
        self._ble_present = True
        self._ble_failures = 0
        self._ble_last_confirmed = None
        self._ble_last_error: str | None = None
        self._last_reappear_poll: float | None = None
        self._availability_listeners: list = []
        self._command_seq = 0  # lets a failed command see that a newer one has replaced it
        self._ble_client: BleakClient | None = None
        self._ble_session = None
        self._ble_replies: asyncio.Queue[bytes] | None = None
        self._ble_notify_started = False
        self._ble_supports_status: bool | None = None
        self._ble_idle_handle: asyncio.TimerHandle | None = None
        self._ble_close_task: asyncio.Task | None = None
        self._off_retry_handle: asyncio.TimerHandle | None = None
        self._off_retry_task: asyncio.Task | None = None
        self._on_retry_handle: asyncio.TimerHandle | None = None
        self._on_retry_task: asyncio.Task | None = None
        self._pending_turn_on: dict | None = None
        self._pending_turn_on_future: asyncio.Future | None = None
        self._segment_pending: dict[tuple, int] = {}
        self._segment_flush: asyncio.Future | None = None
        self._scheme_store: Store | None = None
        self._state = None
        self._brightness = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        registry = self._ble_light_registry()
        if registry is not None:
            registry.add(self)
        self._scheme_store = Store(self.hass, 1, f"{DOMAIN}/ble_scheme_{self.unique_id}.json")
        saved = await self._scheme_store.async_load() or {}
        if saved.get("scheme") in (BLE_SCHEME_V1, BLE_SCHEME_V2, BLE_SCHEME_PLAIN):
            self._ble_scheme = saved["scheme"]
        self._ble_was_encrypted = bool(saved.get("encrypted")) or self._ble_scheme in (BLE_SCHEME_V1, BLE_SCHEME_V2)
        if saved.get("supports_status"):
            self._ble_supports_status = True
        await self._restore_state()
        self._start_monitoring()

    async def _restore_state(self) -> None:
        """Show what was last known until the first read-back."""
        last = await self.async_get_last_state()
        if last is None or last.state not in ("on", "off"):
            return
        self._state = last.state == "on"
        self._brightness = last.attributes.get(ATTR_BRIGHTNESS)
        effect = last.attributes.get(ATTR_EFFECT)
        if effect in self._effect_map():
            self._attr_effect = effect

    def _start_monitoring(self) -> None:
        address = self._mac.upper()
        self.async_on_remove(bluetooth.async_register_callback(
            self.hass, self._on_advertisement,
            bluetooth.BluetoothCallbackMatcher(address=address, connectable=True),
            bluetooth.BluetoothScanningMode.PASSIVE))
        self.async_on_remove(bluetooth.async_track_unavailable(
            self.hass, self._on_gone, address, connectable=True))
        self.async_on_remove(async_call_later(self.hass, random.uniform(*BLE_FIRST_POLL_DELAY), self._async_poll))
        self.async_on_remove(async_track_time_interval(self.hass, self._async_poll, BLE_POLL_INTERVAL))

    @property
    def available(self) -> bool:
        return self._ble_present and self._ble_failures < BLE_UNAVAILABLE_AFTER

    @property
    def extra_state_attributes(self) -> dict:
        attributes = {}
        if self._ble_last_confirmed is not None:
            attributes["last_confirmed"] = self._ble_last_confirmed.isoformat()
        if self._ble_last_error is not None:
            attributes["last_error"] = self._ble_last_error
        return attributes

    def add_availability_listener(self, listener):
        self._availability_listeners.append(listener)
        return lambda: self._availability_listeners.remove(listener)

    def _update_reachability(self, *, present: bool | None = None, failures: int | None = None) -> None:
        was_available = self.available
        if present is not None:
            self._ble_present = present
        if failures is not None:
            self._ble_failures = failures
        if self.available != was_available:
            self.async_write_ha_state()
            for listener in list(self._availability_listeners):
                listener()

    def _record_success(self) -> None:
        self._update_reachability(present=True, failures=0)

    def _record_failure(self, err: Exception) -> None:
        self._ble_last_error = f"{dt_util.utcnow().isoformat(timespec='seconds')} {err}"
        self._update_reachability(failures=self._ble_failures + 1)
        self.async_write_ha_state()

    @callback
    def _on_gone(self, _service_info) -> None:
        self._update_reachability(present=False)

    @callback
    def _on_advertisement(self, _service_info, _change) -> None:
        was_available = self.available
        self._update_reachability(present=True)
        if was_available:
            return
        now = asyncio.get_running_loop().time()
        if self._last_reappear_poll is None or now - self._last_reappear_poll >= BLE_REAPPEAR_POLL_GAP:
            self._last_reappear_poll = now
            self.hass.async_create_task(self._async_poll())

    async def _write_ble_commands_locked(self, commands: list, *, verify_power: bool | None = None) -> None:
        try:
            await super()._write_ble_commands_locked(commands, verify_power=verify_power)
        except ConnectionError as err:
            self._record_failure(err)
            raise
        self._record_success()

    def _command_waiting(self) -> bool:
        return (self._on_retry_handle is not None or self._off_retry_handle is not None
                or any(task is not None and not task.done() for task in (self._on_retry_task, self._off_retry_task)))

    async def _async_poll(self, _now=None) -> None:
        """Read power and brightness back, unless a command is using or about to use the light."""
        if self._ble_lock.locked() or self._command_waiting():
            return
        async with self._ble_lock:
            reused = self._ble_client is not None and self._ble_client.is_connected
            try:
                await self._ensure_link()
                power = await self._read_power()
                if power is None and (self._ble_supports_status
                                      or self._ble_scheme in (BLE_SCHEME_V1, BLE_SCHEME_V2)):
                    raise ConnectionError(f"{self.unique_id} did not answer the status query")
                level = None
                if power is not None:
                    level = await self._query(LedCommand.BRIGHTNESS, lambda v: v <= 100)
            except BLE_LINK_ERRORS as err:
                await self._drop_link()
                if not reused:  # a stale kept link says nothing about the light
                    _LOGGER.debug("Status poll of %s failed: %s", self.unique_id, err)
                    self._record_failure(err)
                return
            if not reused:
                await self._drop_link()  # free the light for the Govee app and the proxy slot for others
            if power is not None:
                self._state = power
            # Keep Home Assistant's finer value while it still matches the light's percentage.
            if level and (self._brightness is None or round(self._brightness / 255 * 100) != level):
                self._brightness = round(level / 100 * 255)
            self._record_success()
            self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        registry = self._ble_light_registry()
        if registry is not None:
            registry.discard(self)
        self._cancel_on_retry()
        self._cancel_off_retry()
        self._cancel_pending_turn_on()
        await self._close_ble()  # never abandon an open link
        await super().async_will_remove_from_hass()

    @property
    def device_info(self) -> dict:
        return {
            "identifiers": {(DOMAIN, self._mac.replace(":", ""))},
            "name": "GOVEE Light",
            "manufacturer": "Govee",
            "model": self._model,
        }

    @property
    def name(self) -> str:
        """Return the name of the switch."""
        return "GOVEE Light"

    @property
    def unique_id(self) -> str:
        """Return a unique, Home Assistant friendly identifier for this entity."""
        return self._mac.replace(":", "")

    @property
    def brightness(self):
        return self._brightness

    @property
    def is_on(self) -> bool | None:
        """Return true if light is on."""
        return self._state

    @property
    def effect_list(self) -> list[str] | None:
        return self._local_ble_effect_list()

    @staticmethod
    def _merge_turn_on_kwargs(base: dict, incoming: dict) -> dict:
        merged = {**base, **incoming}
        if ATTR_EFFECT in incoming:
            merged.pop(ATTR_RGB_COLOR, None)
        elif ATTR_RGB_COLOR in incoming:
            merged.pop(ATTR_EFFECT, None)
        return merged

    def _apply_turn_on_state(self, kwargs: dict) -> None:
        self._state = True
        if ATTR_BRIGHTNESS in kwargs:
            self._brightness = kwargs.get(ATTR_BRIGHTNESS, 255)
        if kwargs.get(ATTR_EFFECT):
            self._attr_effect = kwargs[ATTR_EFFECT]
        elif ATTR_RGB_COLOR in kwargs:
            self._attr_effect = None
        self.async_write_ha_state()

    async def _execute_turn_on_locked(self, kwargs: dict, *, attempt: int = 0, seq: int | None = None) -> None:
        seq = self._command_seq if seq is None else seq
        try:
            await self._write_ble_commands_locked(self._build_ble_on_commands(**kwargs), verify_power=True)
        except ConnectionError as err:
            if seq == self._command_seq:  # no newer command has replaced this one
                if attempt < len(BLE_RETRY_DELAYS):
                    delay = BLE_RETRY_DELAYS[attempt]
                    _LOGGER.warning("Could not turn on %s (%s), retrying in %s s", self.unique_id, err, delay)
                    self._on_retry_handle = asyncio.get_running_loop().call_later(
                        delay, self._start_on_retry, dict(kwargs), attempt + 1
                    )
                else:
                    _LOGGER.warning("Gave up turning on %s: %s", self.unique_id, err)
            raise
        self._apply_turn_on_state(kwargs)

    async def async_turn_on(self, **kwargs) -> None:
        self._command_seq += 1
        self._cancel_off_retry()  # a queued turn-off must not undo this
        self._cancel_on_retry()

        if self._ble_lock.locked():
            # Coalesce rapid bursts (e.g. brightness/color slider drags) while a write is in flight.
            if self._pending_turn_on is not None and self._pending_turn_on_future is not None:
                self._pending_turn_on = self._merge_turn_on_kwargs(self._pending_turn_on, kwargs)
                await asyncio.shield(self._pending_turn_on_future)
                return

            self._pending_turn_on = dict(kwargs)
            future = asyncio.get_running_loop().create_future()
            self._pending_turn_on_future = future
            async with self._ble_lock:
                merged = self._pending_turn_on
                self._pending_turn_on = None
                self._pending_turn_on_future = None
                if merged is None:
                    if not future.done():
                        future.set_result(None)
                    return
                try:
                    await self._execute_turn_on_locked(merged)
                except BaseException as err:
                    if not future.done():
                        future.set_exception(err)
                        future.exception()
                    raise
                if not future.done():
                    future.set_result(None)
            return

        async with self._ble_lock:
            await self._execute_turn_on_locked(kwargs)

    def _start_on_retry(self, kwargs: dict, attempt: int) -> None:
        self._on_retry_handle = None
        self._on_retry_task = asyncio.create_task(self._retry_on(kwargs, attempt, self._command_seq))

    async def _retry_on(self, kwargs: dict, attempt: int, seq: int) -> None:
        async with self._ble_lock:
            if seq != self._command_seq:
                return
            with contextlib.suppress(ConnectionError):  # logged, and rescheduled if attempts remain
                await self._execute_turn_on_locked(kwargs, attempt=attempt, seq=seq)

    def _cancel_on_retry(self) -> None:
        if self._on_retry_handle is not None:
            self._on_retry_handle.cancel()
            self._on_retry_handle = None
        if self._on_retry_task is not None:
            self._on_retry_task.cancel()
            self._on_retry_task = None

    def _cancel_pending_turn_on(self) -> None:
        self._pending_turn_on = None
        if self._pending_turn_on_future is not None:
            if not self._pending_turn_on_future.done():
                self._pending_turn_on_future.set_result(None)
            self._pending_turn_on_future = None

    async def async_turn_off(self, **kwargs) -> None:
        self._command_seq += 1
        self._cancel_on_retry()
        self._cancel_off_retry()
        self._cancel_pending_turn_on()
        await self._execute_turn_off(0, self._command_seq)

    async def _execute_turn_off(self, attempt: int, seq: int) -> None:
        try:
            await self._write_ble_commands([self._build_ble_off_command()], verify_power=False)
        except ConnectionError as err:
            # Turning off is routine and idempotent, so an unreachable light is retried later
            # instead of failing every script that switches off a group containing it.
            if seq != self._command_seq:
                return
            if attempt < len(BLE_RETRY_DELAYS):
                delay = BLE_RETRY_DELAYS[attempt]
                _LOGGER.warning("Could not turn off %s (%s), retrying in %s s", self.unique_id, err, delay)
                self._off_retry_handle = asyncio.get_running_loop().call_later(
                    delay, self._start_off_retry, attempt + 1
                )
            else:
                _LOGGER.warning("Gave up turning off %s: %s", self.unique_id, err)
            return
        self._state = False
        self.async_write_ha_state()

    def _start_off_retry(self, attempt: int) -> None:
        self._off_retry_handle = None
        self._off_retry_task = asyncio.create_task(self._execute_turn_off(attempt, self._command_seq))

    def _cancel_off_retry(self) -> None:
        if self._off_retry_handle is not None:
            self._off_retry_handle.cancel()
            self._off_retry_handle = None
        if self._off_retry_task is not None:
            self._off_retry_task.cancel()
            self._off_retry_task = None


class GoveeBLESegmentLight(_SegmentLight):
    """One segment of a BLE light.

    Writes go through the parent light so they share its single connection,
    encryption session and lock; a segment never connects on its own.
    """

    def __init__(self, parent: GoveeBluetoothLight, index: int) -> None:
        super().__init__(index, f"{parent.unique_id}_segment_{index}")
        self._parent = parent

    @property
    def device_info(self) -> dict:
        return self._parent.device_info

    @property
    def available(self) -> bool:
        return self._parent.available

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._parent.add_availability_listener(self.async_write_ha_state))

    async def _send_color(self, red: int, green: int, blue: int) -> None:
        await self._parent._write_segment("color", (red, green, blue), self._index)

    async def _send_brightness(self, percent: int) -> None:
        await self._parent._write_segment("brightness", percent, self._index)


class GoveeHybridLight(CoordinatorEntity, LightEntity):
    """A cloud-API device that's also visible over LAN.

    Commands are tried LAN first, falling through to the cloud API on any
    error so the light still responds. State for a LAN-backed device is
    pushed live by the LAN controller.

    Effects always go through the cloud API: the scene catalog is the
    cloud's, and the LAN protocol has no way to address those scenes.
    """

    _attr_color_mode = ColorMode.RGB
    _attr_supported_color_modes = {ColorMode.RGB}
    _attr_should_poll = False

    def __init__(self, hub: Hub, device: dict, lan_device=None) -> None:
        super().__init__(hub.coordinator, context=device["device"] if lan_device is None else None)

        self.hub = hub
        self.device_data = device
        self.sku = device["sku"]
        self.device = device["device"]
        self._lan_device = lan_device
        self._last_lan_check = dt_util.utcnow()
        self._cloud_listener_unsub = None

        self._attr_name = device["deviceName"]
        self._attr_effect_list = None
        self._has_diy_scenes = False

        supports_effect = False
        if lan_device is not None:
            for cap in device["capabilities"]:
                if cap['instance'] == 'lightScene':
                    supports_effect = True
                if cap['instance'] == 'diyScene':
                    supports_effect = True
                    self._has_diy_scenes = True

        self._attr_supported_features = LightEntityFeature(
            (LightEntityFeature.EFFECT if supports_effect else LightEntityFeature(0))
            | LightEntityFeature.FLASH | LightEntityFeature.TRANSITION
        )

        self._state = None
        self._brightness = None

    @property
    def device_info(self) -> dict:
        return {
            "identifiers": {(DOMAIN, self.device)},
            "name": self.device_data["deviceName"],
            "manufacturer": "Govee",
            "model": self.sku,
        }

    @property
    def name(self) -> str:
        return self._attr_name

    @property
    def unique_id(self) -> str:
        return self.device

    @property
    def available(self) -> bool:
        if self._lan_device is not None:
            # getattr guard: is_connected was added in govee-local-api 3.0.0;
            # an older cached install would otherwise crash every update.
            return getattr(self._lan_device, "is_connected", True)
        return super().available and (self.coordinator.data or {}).get(self.device) is not None

    @property
    def brightness(self):
        if self._lan_device is not None:
            return round(self._lan_device.brightness / 100 * 255)
        return self._brightness

    @property
    def is_on(self) -> bool | None:
        if self._lan_device is not None:
            return self._lan_device.on
        return self._state

    @property
    def rgb_color(self):
        if self._lan_device is not None:
            return self._lan_device.rgb_color
        return self._attr_rgb_color

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._lan_device is not None:
            self._lan_device.set_update_callback(lambda device: self.async_write_ha_state())
            await self._update_cloud_scenes()
        else:
            await self.coordinator.async_request_refresh()

    async def async_will_remove_from_hass(self) -> None:
        if self._lan_device is not None:
            self._lan_device.set_update_callback(None)
        await super().async_will_remove_from_hass()

    async def _update_cloud_scenes(self) -> None:
        if LightEntityFeature.EFFECT not in self.supported_features:
            return
        if self._attr_effect_list:
            return

        scenes = await _load_cloud_scenes(self.hass, self.hub, self.sku, self.device, self._has_diy_scenes)
        self._attr_effect_list = [scene['name'] for scene in scenes]
        self.async_write_ha_state()

    def _handle_coordinator_update(self) -> None:
        """Absorb cloud-polled state (used when not LAN-backed)."""
        if self._lan_device is None:
            state = (self.coordinator.data or {}).get(self.device)
            if state is not None:
                for cap in state["capabilities"]:
                    if cap['instance'] == 'powerSwitch':
                        self._state = cap['state']['value'] == 1
                    if cap['instance'] == 'brightness':
                        self._brightness = cap['state']['value']
                    if cap['instance'] == 'colorRgb':
                        num = cap['state']['value']
                        self._attr_rgb_color = ((num >> 16) & 0xFF, (num >> 8) & 0xFF, num & 0xFF)
        super()._handle_coordinator_update()

    def _refresh_lan_device(self) -> None:
        """Re-resolve the matched LAN device by fingerprint, throttled to SCAN_INTERVAL.

        `hub.lan_controller.devices` can evict and re-add a device (e.g. after an
        IP change or a dropout), replacing the object this entity matched at
        startup. Without this, a stale `_lan_device` would keep failing forever
        even once the device is reachable again under a fresh object.
        """
        if self.hub.lan_controller is None:
            return
        now = dt_util.utcnow()
        if now - self._last_lan_check < SCAN_INTERVAL:
            return
        self._last_lan_check = now
        self._lan_device = next(
            (d for d in self.hub.lan_controller.devices if d.fingerprint == self.device), None
        )
        if self._lan_device is None:
            self._ensure_cloud_polling()

    def _ensure_cloud_polling(self) -> None:
        """Register for cloud-state polling once the LAN match is lost.

        This entity is set up with no coordinator context (it's normally
        LAN-pushed), so the shared coordinator never fetches its cloud state.
        If `_refresh_lan_device` demotes it to cloud-only, nothing would ever
        populate `is_on`/`brightness`/`rgb_color` or clear `available` without
        this - it would look permanently unavailable even though the cloud
        fallback in `async_turn_on`/`async_turn_off` still works.
        """
        if self._cloud_listener_unsub is not None:
            return
        self._cloud_listener_unsub = self.coordinator.async_add_listener(
            self._handle_coordinator_update, self.device
        )
        self.async_on_remove(self._cloud_listener_unsub)
        self.hass.async_create_task(self.coordinator.async_request_refresh())

    async def async_turn_on(self, **kwargs) -> None:
        await self._send_turn_on(**kwargs)

        # Neither LAN nor cloud state reports the active scene, so it's tracked optimistically.
        if ATTR_EFFECT in kwargs:
            self._attr_effect = kwargs[ATTR_EFFECT]
        elif ATTR_RGB_COLOR in kwargs:
            self._attr_effect = None
        self.async_write_ha_state()

    async def _send_turn_on(self, **kwargs) -> None:
        self._refresh_lan_device()
        self._state = True

        if ATTR_BRIGHTNESS in kwargs:
            self._brightness = kwargs.get(ATTR_BRIGHTNESS, 255)

        if ATTR_EFFECT in kwargs:
            # Always via cloud: govee_local_api's set_scene only knows a small
            # built-in table keyed by generic names ("sunrise", "movie", ...),
            # not cloud scene ids, and silently no-ops on a miss.
            scene = await _resolve_cloud_scene(self.hass, self.sku, kwargs[ATTR_EFFECT])
            instance = 'diyScene' if isinstance(scene['value'], int) else 'lightScene'
            await self.hub.api.set_scene(self.sku, self.device, scene['value'], instance)
            return

        if self._lan_device is not None:
            try:
                if ATTR_RGB_COLOR in kwargs:
                    red, green, blue = kwargs[ATTR_RGB_COLOR]
                    await self._lan_device.set_rgb_color(red, green, blue)
                if ATTR_BRIGHTNESS in kwargs:
                    await self._lan_device.set_brightness(round(self._brightness / 255 * 100))
                await self._lan_device.turn_on()
                return
            except Exception:
                _LOGGER.warning("LAN control failed for %s, falling back", self.device, exc_info=True)

        if ATTR_BRIGHTNESS in kwargs:
            await self.hub.api.set_brightness(self.sku, self.device, (self._brightness / 255) * 100)

        if ATTR_RGB_COLOR in kwargs:
            red, green, blue = kwargs.get(ATTR_RGB_COLOR)
            await self.hub.api.set_color_rgb(self.sku, self.device, red, green, blue)

        await self.hub.api.toggle_power(self.sku, self.device, 1)

    async def async_turn_off(self, **kwargs) -> None:
        self._refresh_lan_device()
        if self._lan_device is not None:
            try:
                await self._lan_device.turn_off()
                self._state = False
                return
            except Exception:
                _LOGGER.warning("LAN control failed for %s, falling back", self.device, exc_info=True)

        await self.hub.api.toggle_power(self.sku, self.device, 0)
        self._state = False
