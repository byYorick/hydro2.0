"""No network or service credentials needed."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import session_probe as probe


@pytest.mark.parametrize("case", ["missing", "no_ca", "tls_failure"])
def test_never_falls_back_to_plaintext_or_bridge_account(case):
    with patch.object(probe.mqtt, "Client") as factory, \
            patch.object(probe.ssl, "create_default_context", side_effect=OSError):
        assert not probe.probe_session("mqtt", "" if case == "no_ca" else "ca.crt",
                                       "" if case == "missing" else "dummy")
        factory.return_value.connect.assert_not_called()


@pytest.mark.parametrize("case", ["ok", "denied", "suback_denied", "retained", "wrong_topic",
                                  "wrong_marker", "no_puback", "disconnected", "timeout"])
def test_probe_requires_fresh_loopback_and_puback(case):
    with patch.object(probe.mqtt, "Client") as factory, \
            patch.object(probe.ssl, "create_default_context") as tls:
        client = factory.return_value
        client.connect.return_value = 0
        client.subscribe.return_value = (0, 1)
        client.publish.return_value.rc = 0
        client.publish.return_value.is_published.return_value = case != "no_puback"

        def exchange(timeout):
            client.on_connect(client, None, None, SimpleNamespace(is_failure=case == "denied"), None)
            if case == "denied":
                return 0
            client.on_subscribe(client, None, 1,
                                [SimpleNamespace(value=128 if case == "suback_denied" else 1)], None)
            if case == "suback_denied":
                return 0
            topic, marker = client.publish.call_args.args
            assert topic == "monitoring/mqtt/probe"
            assert client.publish.call_args.kwargs == {"qos": 1, "retain": False}
            client.on_message(client, None, SimpleNamespace(
                topic=topic if case != "wrong_topic" else "monitoring/other",
                payload=marker if case != "wrong_marker" else b"old",
                retain=case == "retained",
            ))
            return 1 if case == "disconnected" else 0

        client.loop.side_effect = exchange
        with patch.object(probe.time, "monotonic", side_effect=[0, 1, 6 if case != "ok" else 2]):
            assert probe.probe_session("mqtt", "ca.crt", "dummy") is (case == "ok")
        tls.assert_called_once_with(cafile="ca.crt")
        client.tls_set_context.assert_called_once_with(tls.return_value)
        client.username_pw_set.assert_called_once_with("mqtt_probe", "dummy")
        client.connect.assert_called_once_with("mqtt", 8883)
        client.disconnect.assert_called_once()
        if case in {"denied", "suback_denied"}:
            client.publish.assert_not_called()
