"""Temperature/humidity/battery -> MQTT, with deep sleep between readings.

For Adafruit boards with native Wi-Fi and a STEMMA QT port (written on a
QT Py ESP32-S3). See README.md.

Each wake: read the SHT41 (temperature/humidity) and MAX17048 (battery),
join Wi-Fi, publish to MQTT, then deep-sleep for MQTT_INTERVAL seconds.
code.py runs again from the top on every wake.

Topics (under MQTT_TOPIC_PREFIX):
  temperature_f, temperature_c, humidity
  battery/percent, battery/voltage, battery/charge_rate (%/h, from the gauge)
  battery/remaining_mah, battery/readings_remaining, battery/days_remaining
plus Home Assistant MQTT discovery configs (see publish_discovery).

settings.toml keys used here (besides the Wi-Fi/MQTT ones in networking.py):
  MQTT_INTERVAL  seconds from one reading to the next (default 900)
  BATTERY_MAH    battery capacity; update it when you swap the cell
  AWAKE_MA       average current while awake with Wi-Fi on (default 100)
  SLEEP_MA       average current in deep sleep (default 0.1)
  HA_DISCOVERY   send Home Assistant discovery configs (default true)
  HA_DISCOVERY_PREFIX  HA's discovery prefix (default "homeassistant")
  HA_DEVICE_NAME device name shown in HA (default "Outdoor Conditions")

Libraries in /lib: adafruit_sht4x, adafruit_max1704x, adafruit_register,
adafruit_bus_device, adafruit_minimqtt, adafruit_connection_manager,
adafruit_ticks.
"""

import time

T0 = time.monotonic()  # start of this wake, taken as early as possible

import struct

import alarm
import board

import networking
from networking import get_setting

BOOT_SECONDS = 1.0  # boot time before code.py starts, not seen by T0

INTERVAL = get_setting("MQTT_INTERVAL", 900)
BATTERY_MAH = get_setting("BATTERY_MAH", 2700)
AWAKE_MA = get_setting("AWAKE_MA", 100.0)
SLEEP_MA = get_setting("SLEEP_MA", 0.1)

SHT4X_ADDR = 0x44
MAX1704X_ADDR = 0x36

# ------------------------------------------------- state across deep sleep
# alarm.sleep_memory survives deep sleep but not power loss or reset.
# Layout: magic (B), average awake seconds (f), wake count (I).
_MEM_FMT = "<BfI"
_MAGIC = 0xA8  # change it to reset the state (and re-send HA discovery)


def load_state():
    raw = bytes(alarm.sleep_memory[0:struct.calcsize(_MEM_FMT)])
    magic, avg_awake, count = struct.unpack(_MEM_FMT, raw)
    if magic != _MAGIC or not 0 < avg_awake < 600:
        return None, 0
    return avg_awake, count


def save_state(avg_awake, count):
    data = struct.pack(_MEM_FMT, _MAGIC, avg_awake, count)
    alarm.sleep_memory[0:len(data)] = data


# ------------------------------------------------------------------ sensors
def find_i2c():
    """Return {address: bus} for the sensors, checking STEMMA QT then SDA/SCL."""
    found = {}
    for name in ("STEMMA_I2C", "I2C"):
        try:
            bus = getattr(board, name)()
        except Exception:
            continue
        while not bus.try_lock():
            pass
        try:
            addrs = bus.scan()
        finally:
            bus.unlock()
        for addr in (SHT4X_ADDR, MAX1704X_ADDR):
            if addr in addrs and addr not in found:
                found[addr] = bus
    return found


def read_sht41(bus):
    import adafruit_sht4x

    sht = adafruit_sht4x.SHT4x(bus)
    sht.mode = adafruit_sht4x.Mode.NOHEAT_HIGHPRECISION
    temp_c, humidity = sht.measurements
    return temp_c, humidity


def read_max17048(bus):
    """Return (percent, volts, charge_rate) without resetting the gauge.

    The library's constructor sends a power-on reset (0x5400), which throws
    away the fuel gauge's learned state of charge, so every 15-minute wake
    would restart its estimate from the cell voltage. This subclass skips that.
    """
    from adafruit_bus_device import i2c_device
    from adafruit_max1704x import MAX17048

    class GentleMAX17048(MAX17048):
        def __init__(self, i2c_bus, address=MAX1704X_ADDR):
            self.i2c_device = i2c_device.I2CDevice(i2c_bus, address)
            if self.chip_version & 0xFFF0 != 0x0010:
                raise RuntimeError("MAX1704x not found")

    gauge = GentleMAX17048(bus)
    percent = min(max(gauge.cell_percent, 0.0), 100.0)
    return percent, gauge.cell_voltage, gauge.charge_rate


def battery_estimate(percent, awake_s):
    """Return (remaining_mah, readings_left, days_left) for the current charge."""
    sleep_s = max(INTERVAL - awake_s, 0)
    mah_per_reading = (AWAKE_MA * awake_s + SLEEP_MA * sleep_s) / 3600
    remaining_mah = BATTERY_MAH * percent / 100
    readings = int(remaining_mah / mah_per_reading)
    days = round(readings * INTERVAL / 86400, 1)
    return remaining_mah, readings, days


# ------------------------------------------------ Home Assistant discovery
# One retained config message per sensor on
# <HA_DISCOVERY_PREFIX>/sensor/<node>/<object>/config. HA builds the device
# from these. Because they're retained, they only need to be re-sent now and
# then: on the first wake after power-up/reset and once a day after that, in
# case the broker lost them.
#
# (state topic suffix, name, unit, device_class, diagnostic, enabled, expires)
HA_SENSORS = (
    ("temperature_f", "Temperature", "°F", "temperature", False, True, True),
    ("temperature_c", "Temperature (C)", "°C", "temperature", False, False, True),
    ("humidity", "Humidity", "%", "humidity", False, True, True),
    ("battery/percent", "Battery", "%", "battery", True, True, False),
    ("battery/voltage", "Battery voltage", "V", "voltage", True, True, False),
    ("battery/charge_rate", "Battery charge rate", "%/h", None, True, True, False),
    ("battery/remaining_mah", "Battery remaining", "mAh", None, True, True, False),
    ("battery/readings_remaining", "Readings remaining", None, None, True, True, False),
    ("battery/days_remaining", "Days remaining", "d", "duration", False, True, False),
)
DISCOVERY_EVERY = max(86400 // INTERVAL, 1)  # wakes between re-sends (~daily)


def publish_discovery():
    """Send the HA discovery configs. Returns how many were published."""
    import json
    import os

    import microcontroller

    disc_prefix = get_setting("HA_DISCOVERY_PREFIX", "homeassistant").rstrip("/")
    state_prefix = get_setting("MQTT_TOPIC_PREFIX", "circuitpython").rstrip("/")
    allowed = "abcdefghijklmnopqrstuvwxyz0123456789_-"  # no str.isalnum here
    node = "".join(c if c in allowed else "_"
                   for c in get_setting("MQTT_CLIENT_ID", "circuitpython").lower())
    device = {
        "identifiers": [node + "_" + microcontroller.cpu.uid.hex()],
        "name": get_setting("HA_DEVICE_NAME", "Outdoor Conditions"),
        "manufacturer": "Adafruit",
        "model": board.board_id,
        "sw_version": "CircuitPython " + os.uname().release,
    }
    ok = 0
    for suffix, name, unit, dev_class, diag, enabled, expires in HA_SENSORS:
        obj = suffix.replace("/", "_")
        cfg = {
            "name": name,
            "unique_id": node + "_" + obj,
            "object_id": node + "_" + obj,
            "state_topic": state_prefix + "/" + suffix,
            "state_class": "measurement",
            "device": device,
        }
        if unit:
            cfg["unit_of_measurement"] = unit
        if dev_class:
            cfg["device_class"] = dev_class
        if diag:
            cfg["entity_category"] = "diagnostic"
        if not enabled:
            cfg["enabled_by_default"] = False
        if expires:  # unavailable after 3 missed readings
            cfg["expire_after"] = INTERVAL * 3 + 60
        topic = "%s/sensor/%s/%s/config" % (disc_prefix, node, obj)
        ok += networking.mqtt_publish_topic(topic, json.dumps(cfg), retain=True)
    print("HA discovery: published %d/%d configs" % (ok, len(HA_SENSORS)))
    return ok


# --------------------------------------------------------------------- main
def run():
    avg_awake, count = load_state()
    if avg_awake is None:
        avg_awake = 8.0  # first guess until real wakes have been measured
    print("Wake #%d, average awake %.1f s" % (count + 1, avg_awake))

    readings = {}
    sensors = find_i2c()

    if SHT4X_ADDR in sensors:
        try:
            temp_c, humidity = read_sht41(sensors[SHT4X_ADDR])
            readings["temperature_c"] = "%.1f" % temp_c
            readings["temperature_f"] = "%.1f" % (temp_c * 9 / 5 + 32)
            readings["humidity"] = "%.1f" % humidity
        except Exception as e:
            print("SHT41: read failed:", e)
    else:
        print("SHT41: not found at 0x44")

    if MAX1704X_ADDR in sensors:
        try:
            percent, volts, rate = read_max17048(sensors[MAX1704X_ADDR])
            remaining, left, days = battery_estimate(percent, avg_awake)
            readings["battery/percent"] = "%.1f" % percent
            readings["battery/voltage"] = "%.2f" % volts
            readings["battery/charge_rate"] = "%.1f" % rate
            readings["battery/remaining_mah"] = "%d" % remaining
            readings["battery/readings_remaining"] = "%d" % left
            readings["battery/days_remaining"] = "%.1f" % days
        except Exception as e:
            print("MAX17048: read failed:", e)
    else:
        print("MAX17048: not found at 0x36")

    for topic, value in readings.items():
        print("  %-28s %s" % (topic, value))

    if readings:
        try:
            networking.connect()
            if get_setting("HA_DISCOVERY", True) and count % DISCOVERY_EVERY == 0:
                try:
                    publish_discovery()
                except Exception as e:  # don't lose the readings over it
                    print("HA discovery failed:", e)
            ok = sum(networking.mqtt_publish(t, v) for t, v in readings.items())
            print("MQTT: published %d/%d" % (ok, len(readings)))
        except Exception as e:
            print("Network error:", e)
        finally:
            networking.mqtt_disconnect()

    # Fold this wake's length into the running average (used next time).
    awake = time.monotonic() - T0 + BOOT_SECONDS
    avg_awake = awake if count == 0 else avg_awake * 0.8 + awake * 0.2
    save_state(avg_awake, count + 1)
    print("Awake %.1f s this time" % awake)


try:
    run()
except Exception as e:  # never skip the sleep, or the battery drains
    print("Error:", e)

networking.disconnect(power_off=True)
wake_at = T0 + INTERVAL
if wake_at < time.monotonic() + 10:
    wake_at = time.monotonic() + 10
print("Sleeping until next reading (%d s cycle)" % INTERVAL)
time_alarm = alarm.time.TimeAlarm(monotonic_time=wake_at)
alarm.exit_and_deep_sleep_until_alarms(time_alarm)
