"""Production-only loopback on a dedicated, unprivileged MQTT identity."""
import asyncio
import logging
import os
import secrets
import ssl
import time

import paho.mqtt.client as mqtt
from prometheus_client import Gauge

TOPIC = "monitoring/mqtt/probe"
INTERVAL_SEC = 10
TIMEOUT_SEC = 5
SUCCESS = Gauge("mqtt_probe_success", "Last authenticated MQTT loopback succeeded")
LAST_RUN = Gauge("mqtt_probe_last_run_timestamp_seconds", "Completion of last MQTT probe")
logger = logging.getLogger(__name__)


def probe_session(host: str, ca_file: str, password: str) -> bool:
    """One fresh TLS session. Require SUBACK, our non-retained echo and PUBACK."""
    if not password or not ca_file:
        return False

    deadline = time.monotonic() + TIMEOUT_SEC
    marker = secrets.token_hex(16).encode("ascii")
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="probe-" + secrets.token_hex(8),
        clean_session=True,
        protocol=mqtt.MQTTv311,
        reconnect_on_failure=False,
    )
    client.connect_timeout = TIMEOUT_SEC
    client.username_pw_set("mqtt_probe", password)
    publication = None
    echoed = False
    failed = False

    def on_connect(client, userdata, flags, reason, properties):
        nonlocal failed
        failed = reason.is_failure or client.subscribe(TOPIC, qos=1)[0] != mqtt.MQTT_ERR_SUCCESS

    def on_subscribe(client, userdata, mid, reasons, properties):
        nonlocal failed, publication
        if len(reasons) != 1 or reasons[0].value != 1:
            failed = True
            return
        publication = client.publish(TOPIC, marker, qos=1, retain=False)
        failed = publication.rc != mqtt.MQTT_ERR_SUCCESS

    def on_message(client, userdata, message):
        nonlocal echoed
        if publication is not None and message.topic == TOPIC and not message.retain:
            echoed |= message.payload == marker

    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_message = on_message
    try:
        # Never fall back to plaintext or the regular bridge credentials.
        client.tls_set_context(ssl.create_default_context(cafile=ca_file))
        if client.connect(host, 8883) != mqtt.MQTT_ERR_SUCCESS:
            return False
        while not failed:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or client.loop(timeout=min(remaining, 0.5)) != mqtt.MQTT_ERR_SUCCESS:
                return False
            if echoed and publication.is_published():
                return time.monotonic() <= deadline
        return False
    except OSError:
        return False
    finally:
        client.disconnect()


async def monitor_sessions():
    """Never start a second concurrent probe, even if DNS stalls."""
    previous = None
    while True:
        try:
            ok = await asyncio.to_thread(
                probe_session, os.getenv("MQTT_HOST", "mqtt"),
                os.getenv("MQTT_CA_FILE", "/etc/mqtt/certs/ca.crt"),
                os.getenv("MQTT_PROBE_PASS", ""),
            )
        except Exception as exc:
            logger.error("MQTT probe failed (%s)", type(exc).__name__)
            ok = False
        SUCCESS.set(int(ok))
        LAST_RUN.set_to_current_time()
        if ok != previous:
            logger.log(logging.INFO if ok else logging.WARNING,
                       "MQTT TLS session probe %s", "healthy" if ok else "failed")
            previous = ok
        await asyncio.sleep(INTERVAL_SEC)
