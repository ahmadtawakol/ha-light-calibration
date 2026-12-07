"""The calibrated light's published state, through Home Assistant itself.

Unlike the rest of this directory this needs Home Assistant, because what is
asserted is the state Home Assistant composes from the entity -- the thing a
dashboard, a template or Adaptive Lighting actually reads. Skipped without it:

    uv run --no-project --python 3.14 \
        --with pytest-homeassistant-custom-component pytest tests/

The regression: straight after a restart every calibrated light reported
``color_mode: color_temp`` with ``color_temp_kelvin: None`` and
``rgb_color: None``. It copied the fixture's colour temperature, and the
fixture has none -- it sits in rgb mode, because that is how it is driven.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from homeassistant.components.light import ColorMode
from homeassistant.const import STATE_OFF, STATE_ON
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
    async_mock_service,
)

from custom_components.light_calibration.calibration import (
    CalibrationProfile,
)
from custom_components.light_calibration.const import (
    CONF_ORIGINAL_ID,
    CONF_POINTS,
    CONF_TARGET,
    DOMAIN,
)
from custom_components.light_calibration.light import CalibratedLight

RAW = "light.fixture_raw"
WRAPPED = "light.fixture"

# Which attribute has to carry the colour in each mode.
ATTR_FOR_MODE = {
    ColorMode.COLOR_TEMP: "color_temp_kelvin",
    ColorMode.HS: "hs_color",
    ColorMode.RGB: "rgb_color",
    ColorMode.RGBW: "rgbw_color",
    ColorMode.RGBWW: "rgbww_color",
    ColorMode.XY: "xy_color",
}

PROFILE = [
    {"type": "white", "kelvin": 2000, "brightness": 10,
     "kelvin_offset": -150, "tint": 12, "brightness_actual": 14},
    {"type": "white", "kelvin": 2700, "brightness": 40,
     "kelvin_offset": -250, "tint": 20, "brightness_actual": 45},
    {"type": "white", "kelvin": 4000, "brightness": 80,
     "kelvin_offset": -400, "tint": 8, "brightness_actual": 85},
] + [
    {"type": "color", "hue": h, "brightness": 60, "hue_shift": 8, "saturation": 85}
    for h in (0, 60, 120, 180, 240, 300)
]

COLOUR = ["color_temp", "rgb"]

# What the fixture can be found doing when nothing has asked us for a colour.
FIXTURE_STATES = {
    # The state seen live: a warm white, driven -- as always -- in RGB.
    "rgb warm white": {"supported_color_modes": COLOUR, "color_mode": "rgb",
                       "rgb_color": (255, 151, 32), "brightness": 2},
    "rgb saturated red": {"supported_color_modes": COLOUR, "color_mode": "rgb",
                          "rgb_color": (255, 36, 0), "brightness": 128},
    "hs fixture": {"supported_color_modes": ["color_temp", "hs"], "color_mode": "hs",
                   "hs_color": (42.2, 49.0), "rgb_color": (255, 218, 130),
                   "brightness": 186},
    "colour fixture left in color_temp": {
        "supported_color_modes": COLOUR, "color_mode": "color_temp",
        "color_temp_kelvin": 3000, "rgb_color": (255, 180, 107), "brightness": 200},
    "tunable white": {"supported_color_modes": ["color_temp"],
                      "color_mode": "color_temp", "color_temp_kelvin": 3000,
                      "brightness": 100},
    "on, colour not reported": {"supported_color_modes": COLOUR,
                                "color_mode": "rgb", "brightness": 50},
}


def assert_colour_is_reported(state) -> None:
    """The attribute that ``color_mode`` names is populated while on."""
    assert state.state == STATE_ON
    mode = state.attributes["color_mode"]
    assert mode in state.attributes["supported_color_modes"]
    attribute = ATTR_FOR_MODE[mode]
    assert state.attributes.get(attribute) is not None, (
        f"color_mode is {mode} but {attribute} is None: {dict(state.attributes)}"
    )


@pytest.fixture
async def platform(hass):
    platform = MockEntityPlatform(hass, domain="light", platform_name=DOMAIN)
    yield platform
    await platform.async_reset()       # cancels any coalesced command


async def add_light(hass, platform) -> CalibratedLight:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Fixture",
        data={CONF_TARGET: RAW, CONF_ORIGINAL_ID: WRAPPED, CONF_POINTS: PROFILE},
    )
    entry.add_to_hass(hass)
    platform.config_entry = entry       # the light has a device, which needs one
    light = CalibratedLight(hass, entry)
    await platform.async_add_entities([light])
    await hass.async_block_till_done()
    return light


@pytest.mark.parametrize("fixture", FIXTURE_STATES.values(), ids=FIXTURE_STATES)
async def test_colour_is_reported_before_anything_has_asked(hass, platform, fixture):
    hass.states.async_set(RAW, STATE_ON, fixture)
    await add_light(hass, platform)
    assert_colour_is_reported(hass.states.get(WRAPPED))


async def test_a_white_reads_back_as_the_request_that_drives_it(hass, platform):
    """Not just populated: the kelvin that makes us send what the fixture shows."""
    profile = CalibrationProfile.from_list(PROFILE)
    sent = profile.command_for_kelvin(2200, 40)[0]
    hass.states.async_set(RAW, STATE_ON, {
        "supported_color_modes": COLOUR, "color_mode": "rgb",
        "rgb_color": sent, "brightness": 102})                  # 40%
    await add_light(hass, platform)
    state = hass.states.get(WRAPPED)
    assert state.attributes["color_mode"] == ColorMode.COLOR_TEMP
    kelvin = state.attributes["color_temp_kelvin"]
    assert profile.command_for_kelvin(kelvin, 40)[0] == sent
    assert abs(kelvin - 2200) <= 25


async def test_a_fixture_showing_a_colour_reads_back_as_that_colour(hass, platform):
    hass.states.async_set(RAW, STATE_ON, FIXTURE_STATES["rgb saturated red"])
    await add_light(hass, platform)
    state = hass.states.get(WRAPPED)
    assert state.attributes["color_mode"] == ColorMode.RGB
    assert state.attributes["rgb_color"] != (255, 36, 0)   # the hue shift is undone


async def test_colour_follows_the_fixture_until_something_asks(hass, platform):
    hass.states.async_set(RAW, STATE_ON, FIXTURE_STATES["on, colour not reported"])
    await add_light(hass, platform)
    hass.states.async_set(RAW, STATE_ON, FIXTURE_STATES["rgb warm white"])
    await hass.async_block_till_done()
    assert hass.states.get(WRAPPED).attributes["color_temp_kelvin"] < 2500


async def test_colour_is_reported_when_the_fixture_loads_after_us(hass, platform):
    """At startup the fixture's integration can finish after this one."""
    await add_light(hass, platform)
    hass.states.async_set(RAW, STATE_ON, FIXTURE_STATES["rgb warm white"])
    await hass.async_block_till_done()
    assert_colour_is_reported(hass.states.get(WRAPPED))


@pytest.mark.parametrize(
    "request_",
    [{"color_temp_kelvin": 3000}, {"rgb_color": (255, 0, 0)},
     {"rgb_color": (80, 0, 0)}, {}, {"brightness": 40}],
    ids=["kelvin", "rgb", "dim rgb", "nothing", "brightness only"],
)
@pytest.mark.parametrize("before", [STATE_OFF, STATE_ON])
async def test_colour_is_reported_after_a_request(hass, platform, request_, before):
    async_mock_service(hass, "light", "turn_on")
    attributes = FIXTURE_STATES["rgb warm white"] if before == STATE_ON else {
        "supported_color_modes": COLOUR}
    hass.states.async_set(RAW, before, attributes)
    light = await add_light(hass, platform)
    await light.async_turn_on(**request_)
    assert_colour_is_reported(hass.states.get(WRAPPED))


async def test_a_request_is_still_what_is_reported_afterwards(hass, platform):
    """The existing contract: the numbers asked for are the numbers shown."""
    async_mock_service(hass, "light", "turn_on")
    hass.states.async_set(RAW, STATE_ON, FIXTURE_STATES["rgb warm white"])
    light = await add_light(hass, platform)
    await light.async_turn_on(color_temp_kelvin=3000)
    hass.states.async_set(RAW, STATE_ON, FIXTURE_STATES["rgb saturated red"])
    await hass.async_block_till_done()
    state = hass.states.get(WRAPPED)
    assert state.attributes["color_mode"] == ColorMode.COLOR_TEMP
    assert state.attributes["color_temp_kelvin"] == 3000
