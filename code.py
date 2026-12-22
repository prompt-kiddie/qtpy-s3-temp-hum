"""QT Py ESP32-S3 outdoor conditions -> MQTT, with deep sleep between readings.

Each wake: read the SHT41 (temperature/humidity) and MAX17048 (battery),
join Wi-Fi, publish to MQTT, then deep-sleep for MQTT_INTERVAL seconds.
code.py runs again from the top on every wake.

Topics (under MQTT_TOPIC_PREFIX):
  temperature_f, temperature_c, humidity
  battery/percent, battery/voltage, battery/charge_rate (%/h, from the gauge)
  battery/remaining_mah, battery/readings_remaining, battery/days_remaining

settings.toml keys used here (besides the Wi-Fi/MQTT ones in networking.py):
  MQTT_INTERVAL  seconds from one reading to the next (default 900)
  BATTERY_MAH    battery capacity; update it when you swap the cell
  AWAKE_MA       average current while awake with Wi-Fi on (default 100)
  SLEEP_MA       average current in deep sleep (default 0.1)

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
_MAGIC = 0xA7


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
