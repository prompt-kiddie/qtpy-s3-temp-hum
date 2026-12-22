"""Common networking helpers (Wi-Fi, NTP, MQTT) for CircuitPython boards with
the native `wifi` module (ESP32-S2/S3/C3/C6 and friends).

All configuration comes from settings.toml. Wi-Fi uses WIFI_SSID /
WIFI_PASSWORD instead of CIRCUITPY_WIFI_SSID / CIRCUITPY_WIFI_PASSWORD on
purpose, so the board does not connect by itself at startup.
"""

import os
import time

import rtc
import socketpool
import wifi

_pool = None
_mqtt = None


def get_setting(key, default=None):
    """Read a typed value (str, int, float, bool) from settings.toml.

    Returns default if the key is missing, empty, or cannot be read.
    """
    try:
        from supervisor import get_setting as _get  # CircuitPython 10+
        value = _get(key)
    except ImportError:
        value = os.getenv(key)                      # older: str/int only
    except Exception as e:
        print("settings.toml: cannot read %s (%s), using %r" % (key, e, default))
        return default
    if value is None or value == "":
        return default
    return value


def get_pool():
    """Return a shared SocketPool for the Wi-Fi radio (created once)."""
    global _pool
    if _pool is None:
        _pool = socketpool.SocketPool(wifi.radio)
    return _pool


def connect(ssid=None, password=None, retries=3, timeout=10):
    """Join a Wi-Fi network and return the IPv4 address as a string.

    ssid/password default to WIFI_SSID / WIFI_PASSWORD from settings.toml.
    Raises RuntimeError if no SSID is set, or the last connection error if
    every attempt fails.
    """
    if ssid is None:
        ssid = os.getenv("WIFI_SSID")
    if password is None:
        password = os.getenv("WIFI_PASSWORD")
    if not ssid:
        raise RuntimeError("WIFI_SSID is not set in settings.toml")

    if wifi.radio.connected and wifi.radio.ap_info is not None \
            and wifi.radio.ap_info.ssid == ssid:
        return str(wifi.radio.ipv4_address)

    wifi.radio.enabled = True
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            print("Wi-Fi: connecting to %r (attempt %d/%d)" % (ssid, attempt, retries))
            wifi.radio.connect(ssid, password, timeout=timeout)
            ip = str(wifi.radio.ipv4_address)
            print("Wi-Fi: connected, IP", ip)
            return ip
        except (ConnectionError, OSError) as e:
            last_error = e
            print("Wi-Fi: attempt %d failed: %s" % (attempt, e))
            time.sleep(2)
    raise last_error


def disconnect(power_off=False):
    """Leave the current network. With power_off=True, also turn the radio off."""
    if wifi.radio.connected:
        wifi.radio.stop_station()
        print("Wi-Fi: disconnected")
    if power_off:
        wifi.radio.enabled = False
        print("Wi-Fi: radio off")


def is_connected():
    return wifi.radio.connected


def sync_time(server=None, tz_offset=0, retries=3, timeout=10):
    """Set the board's RTC from NTP. Needs an active Wi-Fi connection.

    server defaults to NTP_SERVER from settings.toml, or pool.ntp.org.
    tz_offset is in hours; the default 0 keeps the RTC on UTC.
    Returns the new time as a struct_time, or raises the last error if
    every attempt fails.
    """
    import adafruit_ntp  # imported here so boards that never sync don't need it

    if server is None:
        server = os.getenv("NTP_SERVER") or "pool.ntp.org"

    last_error = None
    for attempt in range(1, retries + 1):
        try:
            print("NTP: querying %s (attempt %d/%d)" % (server, attempt, retries))
            ntp = adafruit_ntp.NTP(get_pool(), server=server,
                                   tz_offset=tz_offset, socket_timeout=timeout)
            rtc.RTC().datetime = ntp.datetime
            now = time.localtime()
            print("NTP: clock set to %04d-%02d-%02d %02d:%02d:%02d" % now[:6])
            return now
        except (OSError, RuntimeError) as e:
            last_error = e
            print("NTP: attempt %d failed: %s" % (attempt, e))
            time.sleep(2)
    raise last_error


# ---------------------------------------------------------------- MQTT
# Settings: MQTT_BROKER (empty = MQTT off), MQTT_PORT, MQTT_USERNAME,
# MQTT_PASSWORD (empty = no auth), MQTT_CLIENT_ID, MQTT_TOPIC_PREFIX,
# MQTT_RETAIN, MQTT_KEEP_ALIVE.
#
# The client only talks when publishing; it never calls loop() or ping().
# The broker drops a client that is silent for 1.5 x keep-alive, so
# MQTT_KEEP_ALIVE must stay well above the publish interval, or publishes
# fail with [Errno 104] ECONNRESET (they then reconnect and retry once).


def mqtt_enabled():
    """True if MQTT_BROKER is set in settings.toml."""
    return get_setting("MQTT_BROKER") is not None


def mqtt_connect():
    """Connect to the MQTT broker over plain TCP. Needs Wi-Fi.

    Returns the client, or None if MQTT is off or the connection failed.
    Reuses the existing connection if there is one.
    """
    global _mqtt
    from adafruit_minimqtt.adafruit_minimqtt import MQTT

    if _mqtt is not None:
        if _mqtt.is_connected():
            return _mqtt
        _mqtt = None
    broker = get_setting("MQTT_BROKER")
    if broker is None:
        print("MQTT: MQTT_BROKER not set, publishing off")
        return None
    port = get_setting("MQTT_PORT", 1883)
    try:
        client = MQTT(
            broker=broker,
            port=port,
            socket_pool=get_pool(),
            is_ssl=False,
            client_id=get_setting("MQTT_CLIENT_ID", "circuitpython"),
            username=get_setting("MQTT_USERNAME"),
            password=get_setting("MQTT_PASSWORD"),
            keep_alive=get_setting("MQTT_KEEP_ALIVE", 600),
            connect_retries=1,  # fail fast; the caller tries again later
        )
        client.connect()
    except Exception as e:
        print("MQTT: connect to %s:%d failed: %s" % (broker, port, e))
        return None
    _mqtt = client
    print("MQTT: connected to %s:%d" % (broker, port))
    return _mqtt


def mqtt_publish(topic_suffix, value, retain=None):
    """Publish str(value) to <MQTT_TOPIC_PREFIX>/<topic_suffix>.

    retain defaults to MQTT_RETAIN. Connects if needed; if the publish
    fails, reconnects and tries once more. Never raises: returns True on
    success, False otherwise.
    """
    if retain is None:
        retain = get_setting("MQTT_RETAIN", False)
    prefix = get_setting("MQTT_TOPIC_PREFIX", "circuitpython").rstrip("/")
    return mqtt_publish_topic(prefix + "/" + topic_suffix, value, retain)


def mqtt_publish_topic(topic, value, retain=False):
    """Publish str(value) to the full topic given (no MQTT_TOPIC_PREFIX).

    Same retry behaviour as mqtt_publish. Never raises: returns True on
    success, False otherwise.
    """
    global _mqtt
    for attempt in (1, 2):
        if mqtt_connect() is None:
            return False
        try:
            _mqtt.publish(topic, str(value), retain=retain)
            return True
        except Exception as e:
            print("MQTT: publish %s failed (try %d): %s" % (topic, attempt, e))
            mqtt_disconnect()
    return False


def mqtt_disconnect():
    """Close the broker connection, if any. Never raises."""
    global _mqtt
    if _mqtt is not None:
        try:
            _mqtt.disconnect()
        except Exception:
            pass
        _mqtt = None
