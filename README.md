# Battery-powered temperature & humidity sensor (CircuitPython → MQTT)

A CircuitPython sensor node. Each time it wakes, it reads an **SHT41**
(temperature and humidity) and a **MAX17048** fuel gauge (battery). It then
publishes the readings to MQTT and **deep-sleeps** until the next reading.
Home Assistant picks it up automatically through MQTT discovery.

What it publishes:

- Temperature in °F and °C, and relative humidity
- Battery percent, voltage and charge rate
- Estimated remaining capacity (mAh), **readings remaining**, and **days
  remaining** (one decimal)

## Requirements

### Hardware

| Part | Notes |
|---|---|
| **An Adafruit board with native Wi-Fi and a STEMMA QT port** | Espressif boards such as the QT Py ESP32-S3 / ESP32-S2 / ESP32-C3, Feather ESP32-S3 / ESP32-S2 / ESP32 V2, MagTag. Developed and tested on a **QT Py ESP32-S3 (no PSRAM)**; the others should work but are untested. |
| **SHT41** temperature/humidity breakout (I2C 0x44) | Any SHT4x (SHT40/41/45) STEMMA QT breakout. |
| **MAX17048** fuel gauge (I2C 0x36) | A STEMMA QT breakout, or built into newer Feather ESP32-S2/S3 boards. |
| **LiPo battery** | 3.7 V single cell. Set its capacity in `BATTERY_MAH`. QT Py boards also need a charger such as the LiPoly BFF. |

Connect both sensors to the board's STEMMA QT port, chaining them with
STEMMA QT cables. The code looks for them on `board.STEMMA_I2C()` first, then
on `board.I2C()`. Either sensor can be left out: without the SHT41 you get
battery data only, and without the MAX17048 you get temperature and humidity
only.

**Boards this won't work on as-is:**

- **AirLift boards** (an ESP32 co-processor, like the PyPortal or Metro M4
  AirLift). They have no native `wifi` module.
- **Older Feather ESP32-S2/S3 revisions with an LC709203F** gauge instead of
  the MAX17048. Temperature and humidity still publish, but there are no
  battery stats.
- **Pico W / Pico 2 W.** CircuitPython supports Wi-Fi and deep sleep on them,
  but they have no STEMMA QT port or `board.I2C`, so you'd need to edit
  `find_i2c()` to use your own pins.

### Software

- **CircuitPython 10 or newer.** Tested on 11.0.0. Earlier versions can't read
  the float and boolean values in `settings.toml`.
- Libraries from the Adafruit bundle that matches your CircuitPython version,
  in `/lib`:
  `adafruit_sht4x`, `adafruit_max1704x`, `adafruit_minimqtt`,
  `adafruit_connection_manager`, `adafruit_register`, `adafruit_bus_device`,
  `adafruit_ticks`
- An MQTT broker reachable over plain TCP (e.g. Mosquitto). TLS is not used.

## Quick start

1. **Install CircuitPython** on the board from <https://circuitpython.org/downloads>.
2. **Install the libraries.** With [circup](https://github.com/adafruit/circup),
   this also pulls in the dependencies:
   ```sh
   circup install adafruit_sht4x adafruit_max1704x adafruit_minimqtt
   ```
   Or copy the folders and files listed above from the
   [library bundle](https://circuitpython.org/libraries) into `CIRCUITPY/lib/`.
3. **Configure.** Copy `settings.toml.example` to the drive as
   `settings.toml`, then fill in the lines marked `CHANGE ME`: Wi-Fi, broker
   address, and a unique `MQTT_CLIENT_ID`.
4. **Copy the code.** Copy `networking.py` first and `code.py` last, because
   saving `code.py` restarts the board.
5. **Watch it run** on the serial console (e.g. `tio /dev/ttyACM0`, or Mu or
   Thonny). Every wake prints the readings, then `MQTT: published 9/9` and
   `Sleeping until next reading`.

To test, set `MQTT_INTERVAL = 60`. Set it back afterwards.

> **Boards without native USB** (ESP32-C3, ESP32-C6, original ESP32) don't
> show a CIRCUITPY drive. Copy the files with the
> [web workflow](https://docs.circuitpython.org/en/latest/docs/workflows.html#web)
> or Thonny instead.

## MQTT topics

The topics are under `MQTT_TOPIC_PREFIX`. With `MQTT_RETAIN = true` they are
retained, so a new subscriber gets the last reading right away instead of
waiting up to an interval.

| Topic | Example | Unit |
|---|---|---|
| `temperature_f` | `71.4` | °F |
| `temperature_c` | `21.9` | °C |
| `humidity` | `45.9` | % RH |
| `battery/percent` | `98.4` | % |
| `battery/voltage` | `4.20` | V |
| `battery/charge_rate` | `-0.4` | %/h (from the gauge; negative = discharging) |
| `battery/remaining_mah` | `2658` | mAh |
| `battery/readings_remaining` | `10725` | readings |
| `battery/days_remaining` | `112.6` | days |

## Home Assistant

With the MQTT integration already set up, there's nothing to configure in
Home Assistant. On its first wake the board publishes
[MQTT discovery](https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery)
configs (retained), then re-sends them about once a day. A device named
`HA_DEVICE_NAME` then appears under **Settings → Devices & services → MQTT**.

- Temperature and humidity go **unavailable** after three missed readings, so
  you can tell when the sensor has stopped reporting.
- The battery details are diagnostic entities.
- The °C entity is disabled by default, because HA converts temperatures to
  your units anyway.
- To turn discovery off, set `HA_DISCOVERY = false`.

To remove the device for good, publish an empty retained message to each
`homeassistant/sensor/<client_id>/<sensor>/config` topic. If you only delete
it in HA, it comes back at the next re-send.

## How the battery estimate works

```
remaining_mah   = BATTERY_MAH × percent / 100
mAh per reading = (AWAKE_MA × awake_s + SLEEP_MA × (MQTT_INTERVAL − awake_s)) / 3600
readings left   = remaining_mah / mAh per reading
days left       = readings left × MQTT_INTERVAL / 86400
```

`awake_s` is measured on every wake. It's kept as a running average in
`alarm.sleep_memory` (about 5–8 s on a QT Py ESP32-S3). With the defaults, a
full 2700 mAh battery at a 15-minute interval comes out at roughly
11,000 readings, or about 115 days. Treat the defaults as a starting point:
check the real percent drop after a few days on battery and adjust
`AWAKE_MA` and `SLEEP_MA` to match.

## Things to know

- **USB changes the behaviour.** While USB is connected, CircuitPython only
  *pretends* to deep-sleep, to keep the serial console alive, and the battery
  charges. Battery numbers are only meaningful when it runs on battery alone.
- The code **doesn't reset the fuel gauge** on wake. The stock
  `adafruit_max1704x` constructor does, which would throw away what the gauge
  has learned about the battery every 15 minutes.
- A **power loss or brown-out** clears `alarm.sleep_memory`. The board then
  resets its awake-time average and re-sends the HA discovery configs. That's
  expected.
- If the board shows **"Power dipped" safe mode**, the supply sagged when
  Wi-Fi turned on. Use a better USB port or cable, or charge the battery.

## Files

| File | What |
|---|---|
| `code.py` | Main program; runs top to bottom on every wake |
| `networking.py` | Wi-Fi and MQTT helpers that read `settings.toml` |
| `settings.toml.example` | Settings template; copy to the board as `settings.toml` |
| `LICENSE` | MIT license |

## Credits

The script and this README were created with the help of
[Claude](https://claude.com/claude-code) (Anthropic's AI assistant, via
Claude Code), and tested on real hardware: a QT Py ESP32-S3 running
CircuitPython 11.0.0.

## License

[MIT](LICENSE). The Adafruit libraries you install separately have
their own licenses (also MIT).
