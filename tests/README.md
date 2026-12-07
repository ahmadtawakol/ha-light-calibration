# Tests

`color_math.py` and `calibration.py` are pure and dependency-free, so these run
offline with no Home Assistant checkout.

```bash
uv run --with pytest pytest tests/
```

`conftest.py` loads the two modules straight from their files into a synthetic
`light_calibration` package. Importing them the normal way would run the real
package `__init__.py` first, which imports Home Assistant.

Most of what is asserted here is a regression. The specific values are load
bearing: the `kelvin_to_rgb` anchors pin this module to Home Assistant's own
colour utility,
and the routing and hue-wrap tests pin bugs that made the light show the wrong
colour entirely.

## `test_light.py`: needs Home Assistant

The calibrated light's published state can only be checked against Home
Assistant's own `LightEntity`, so this one file runs against
`pytest-homeassistant-custom-component` and is skipped without it:

```bash
uv run --no-project --python 3.14 \
    --with pytest-homeassistant-custom-component pytest tests/
```

`pytest.ini` turns on `asyncio_mode = auto` for it. It pins the rule that
the attribute `color_mode` names is never `None` while the light is on,
including straight after a restart, before anything has asked it for a colour.
