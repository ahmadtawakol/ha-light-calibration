"""The calibrated (virtual) light entity."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event

from . import capability
from .calibration import CalibrationProfile
from .color_math import rgb_to_kelvin, split_level
from .session import CalibrationSession
from .const import (
    CONF_ORIGINAL_ID,
    CONF_POINTS,
    CONF_REFERENCE,
    CONF_TARGET,
    DEFAULT_TRANSITION,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

DEFAULT_MIN_KELVIN = 2000
# What a turn_on that names no colour gets when there is no colour to keep.
DEFAULT_KELVIN = 2700
# Requests to a light that is already on are held this long and only the last
# one is sent. Adaptive Lighting, sleep-mode switches, intensity dials and
# mirrors can each fire within half a second of one another; some fixtures
# (Govee over LAN) flash when commands arrive that close together.
COALESCE_SECONDS = 0.3
DEFAULT_MAX_KELVIN = 6500


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([CalibratedLight(hass, entry)])


class CalibratedLight(LightEntity):
    """Presents a corrected view of a miscalibrated light.

    Asked for 2700K at 40%, it works out what THIS fixture needs to be sent to
    actually look like 2700K at 40%, and sends that instead.
    """

    _attr_has_entity_name = False
    _attr_should_poll = False
    _attr_supported_features = LightEntityFeature.TRANSITION

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self._entry = entry
        self._target: str = entry.data[CONF_TARGET]
        self._reference: str = entry.data.get(CONF_REFERENCE, "")
        self._profile = CalibrationProfile.from_list(entry.data.get(CONF_POINTS))
        _LOGGER.debug("%s: loaded %d calibration points", entry.title, len(self._profile.points))

        self._attr_name = entry.title
        self._attr_unique_id = f"{entry.entry_id}_calibrated"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="Light Calibration",
            model="Calibrated light",
        )

        # Claim the entity_id the real light used to have. __init__.py has
        # already moved the real one out of the way.
        original = entry.data.get(CONF_ORIGINAL_ID)
        if original:
            self.entity_id = original

        self._attr_color_mode = ColorMode.COLOR_TEMP
        self._attr_brightness: int | None = None
        self._attr_color_temp_kelvin: int | None = None
        self._attr_rgb_color: tuple[int, int, int] | None = None
        self._attr_is_on = False
        # False until something asks us for a colour: until then the colour we
        # report is read back from the fixture rather than remembered.
        self._requested = False

        self._session: CalibrationSession | None = hass.data.get(DOMAIN, {}).get(
            entry.entry_id
        )
        self._enabled = self._session.enabled if self._session else True
        self._empty = CalibrationProfile([])
        self._pending: dict[str, Any] | None = None
        self._pending_handle = None

    # ------------------------------------------------------------------ setup
    async def async_added_to_hass(self) -> None:
        self._sync_from_target()
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self._target], self._handle_target_change
            )
        )
        if self._session:
            self.async_on_remove(self._session.add_listener(self._handle_session))

    @callback
    def _handle_session(self) -> None:
        """React to the calibration switch being flipped.

        Re-send the last request through the new path so the fixture visibly
        jumps between raw and corrected -- that is the whole point of the switch.
        """
        if not self._session or self._session.enabled == self._enabled:
            return
        self._enabled = self._session.enabled
        self.async_write_ha_state()
        if self._attr_is_on:
            self.hass.async_create_task(self._async_reapply())

    async def _async_reapply(self) -> None:
        kwargs: dict[str, Any] = {}
        if self._attr_brightness is not None:
            kwargs[ATTR_BRIGHTNESS] = self._attr_brightness
        if self._attr_rgb_color:
            kwargs[ATTR_RGB_COLOR] = self._attr_rgb_color
        elif self._attr_color_temp_kelvin:
            kwargs[ATTR_COLOR_TEMP_KELVIN] = self._attr_color_temp_kelvin
        await self.async_turn_on(**kwargs)

    @property
    def _active_profile(self) -> CalibrationProfile:
        """The stored profile, or a pass-through one when calibration is off."""
        if self._session and not self._session.enabled:
            return self._empty
        return self._profile

    @callback
    def _handle_target_change(self, event: Event) -> None:
        self._sync_from_target()
        self.async_write_ha_state()

    @callback
    def _sync_from_target(self) -> None:
        """Follow the real light's on/off and capabilities.

        Colour and brightness keep whatever was last *requested* of us -- that
        is the whole point: the numbers you asked for are the numbers you see,
        even though the fixture is being driven with different ones. Before
        anything has asked (straight after a restart) the colour is read back
        from the fixture instead -- see _derive_color.
        """
        state = self.hass.states.get(self._target)
        if state is None:
            self._attr_is_on = False
            return
        self._attr_is_on = state.state == STATE_ON
        if not self._attr_is_on:
            return
        if self._attr_brightness is None:
            self._attr_brightness = state.attributes.get(ATTR_BRIGHTNESS)
        if not self._requested:
            self._derive_color(state)

    @callback
    def _derive_color(self, state: State) -> None:
        """Report the request that would have left the fixture as it is.

        The drive path in async_turn_on run backwards: a colour-capable fixture
        is always sent RGB and a tunable-white one a kelvin, so that is what is
        read back and un-corrected. Copying the fixture's own colour_temp_kelvin
        instead reported color_mode color_temp with no colour temperature at
        all, because the fixture it came from is sitting in rgb mode.
        """
        profile = self._active_profile
        level = state.attributes.get(ATTR_BRIGHTNESS) or 255
        brightness_pct = max(1.0, level / 255.0 * 100.0)
        kelvin, rgb = None, None
        if capability.supports_color(self.hass, self._target):
            if raw := state.attributes.get(ATTR_RGB_COLOR):
                kelvin, rgb = profile.request_for_command(
                    split_level(tuple(raw))[0], brightness_pct
                )
        elif raw := state.attributes.get(ATTR_COLOR_TEMP_KELVIN):
            kelvin = profile.kelvin_for_kelvin_command(raw, brightness_pct)

        if rgb is not None:
            self._attr_color_mode = ColorMode.RGB
            self._attr_rgb_color = rgb
            self._attr_color_temp_kelvin = None
        else:
            # Nothing to read back: report what a turn_on naming no colour sends.
            self._attr_color_mode = ColorMode.COLOR_TEMP
            self._attr_color_temp_kelvin = int(kelvin or DEFAULT_KELVIN)
            self._attr_rgb_color = None

    @property
    def supported_color_modes(self) -> set[ColorMode]:
        """Advertise only what the fixture behind us can actually do.

        A tunable-white fixture gets colour temperature alone -- claiming RGB
        would put a colour wheel on a light that cannot show a colour.
        """
        if capability.supports_color(self.hass, self._target):
            return {ColorMode.COLOR_TEMP, ColorMode.RGB}
        return {ColorMode.COLOR_TEMP}

    @property
    def available(self) -> bool:
        """Follow the real fixture.

        This entity has taken over the original entity_id, so it is the only
        thing anything points at. If the fixture drops off the network that has
        to surface here -- reporting "off" instead tells every automation and
        dashboard the light is fine when it is not there at all.
        """
        state = self.hass.states.get(self._target)
        return state is not None and state.state != STATE_UNAVAILABLE

    @property
    def min_color_temp_kelvin(self) -> int:
        """Advertise the reference light's range, not the target's.

        The point of calibration is that the fixture's own limits stop mattering
        -- driven in RGB it can render below its native colour-temp floor.
        """
        state = self.hass.states.get(self._reference) if self._reference else None
        if state:
            return state.attributes.get("min_color_temp_kelvin") or DEFAULT_MIN_KELVIN
        return DEFAULT_MIN_KELVIN

    @property
    def max_color_temp_kelvin(self) -> int:
        state = self.hass.states.get(self._reference) if self._reference else None
        if state:
            return state.attributes.get("max_color_temp_kelvin") or DEFAULT_MAX_KELVIN
        return DEFAULT_MAX_KELVIN

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "calibrated_target": self._target,
            "reference_light": self._reference,
            "calibration_points": len(self._profile.points),
            "calibrated": self._profile.is_calibrated,
            "calibration_applied": bool(self._session.enabled) if self._session else True,
        }

    # ------------------------------------------------------------------ action
    async def async_turn_on(self, **kwargs: Any) -> None:
        brightness = kwargs.get(ATTR_BRIGHTNESS, self._attr_brightness or 255)
        profile = self._active_profile
        color_capable = capability.supports_color(self.hass, self._target)

        # A colour and a level are separate things, so a request carrying both
        # is split before either is used -- see split_level.
        requested_rgb = None
        if ATTR_RGB_COLOR in kwargs:
            requested_rgb, level = split_level(tuple(kwargs[ATTR_RGB_COLOR]))
            brightness *= level
        elif (
            ATTR_COLOR_TEMP_KELVIN not in kwargs
            and self._attr_color_mode == ColorMode.RGB
            and self._attr_rgb_color is not None
        ):
            # A turn_on that names no colour (a motion light re-sending "on",
            # say) keeps the colour the light is showing, rather than falling
            # through to the kelvin default and flashing it white.
            requested_rgb = tuple(self._attr_rgb_color)

        brightness_pct = max(1.0, min(100.0, brightness / 255.0 * 100.0))
        data: dict[str, Any] = {ATTR_ENTITY_ID: self._target}

        if requested_rgb is not None and color_capable:
            rgb, out_pct = profile.command_for_rgb(requested_rgb, brightness_pct)
            data[ATTR_RGB_COLOR] = list(rgb)
            self._attr_color_mode = ColorMode.RGB
            self._attr_rgb_color = requested_rgb
            self._attr_color_temp_kelvin = None
        else:
            # A tunable-white fixture cannot show a colour, so a colour request
            # is resolved to the nearest colour temperature here rather than
            # being left to core's rgb-to-kelvin fallback, which would drop the
            # correction and shift the result by hundreds of kelvin.
            if requested_rgb is not None:
                kelvin = rgb_to_kelvin(requested_rgb)
            else:
                kelvin = kwargs.get(
                    ATTR_COLOR_TEMP_KELVIN, self._attr_color_temp_kelvin or DEFAULT_KELVIN
                )
            if color_capable:
                rgb, out_pct = profile.command_for_kelvin(kelvin, brightness_pct)
                data[ATTR_RGB_COLOR] = list(rgb)
            else:
                out_kelvin, out_pct = profile.kelvin_command_for_kelvin(
                    kelvin, brightness_pct
                )
                data[ATTR_COLOR_TEMP_KELVIN] = out_kelvin
            self._attr_color_mode = ColorMode.COLOR_TEMP
            self._attr_color_temp_kelvin = int(kelvin)
            self._attr_rgb_color = None

        was_on = self._attr_is_on and self.hass.states.is_state(self._target, STATE_ON)
        self._attr_brightness = int(round(brightness))
        self._attr_is_on = True
        self._requested = True
        data["brightness_pct"] = out_pct
        transition = kwargs.get(ATTR_TRANSITION, DEFAULT_TRANSITION)
        if transition:
            data[ATTR_TRANSITION] = transition

        _LOGGER.debug(
            "%s: asked for %s -> driving %s with %s",
            self.entity_id,
            kwargs,
            self._target,
            {k: v for k, v in data.items() if k != ATTR_ENTITY_ID},
        )
        context = self._context
        self._cancel_pending()
        if was_on:
            # Already on: hold briefly, so a burst of adjustments reaches the
            # fixture as one command. Turning on is never delayed.
            self._pending = data
            self._pending_handle = self.hass.loop.call_later(
                COALESCE_SECONDS, lambda: self.hass.async_create_task(self._async_flush(context))
            )
        else:
            await self.hass.services.async_call(
                "light", "turn_on", data, blocking=False, context=context
            )
        self.async_write_ha_state()

    @callback
    def _cancel_pending(self) -> None:
        if self._pending_handle is not None:
            self._pending_handle.cancel()
            self._pending_handle = None
        self._pending = None

    async def _async_flush(self, context) -> None:
        data, self._pending, self._pending_handle = self._pending, None, None
        if data is not None:
            await self.hass.services.async_call(
                "light", "turn_on", data, blocking=False, context=context
            )

    async def async_will_remove_from_hass(self) -> None:
        self._cancel_pending()

    async def async_turn_off(self, **kwargs: Any) -> None:
        data: dict[str, Any] = {ATTR_ENTITY_ID: self._target}
        if ATTR_TRANSITION in kwargs:
            data[ATTR_TRANSITION] = kwargs[ATTR_TRANSITION]
        self._attr_is_on = False
        self._cancel_pending()
        await self.hass.services.async_call(
            "light", "turn_off", data, blocking=False, context=self._context
        )
        self.async_write_ha_state()
