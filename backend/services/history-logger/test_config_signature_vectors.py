"""Подпись покрывает весь NodeConfig, а не только node_id|version|ts."""

from __future__ import annotations

import json

from commands.config_signature import config_signing_bytes, sign_config_payload, signed_config_wire_bytes


def test_tampered_channel_changes_signature() -> None:
    secret = "node-secret-32-bytes-padding!!!!"
    config = {
        "node_id": "nd-ph-1",
        "version": 3,
        "channels": [{"name": "pump_acid", "max_duration_ms": 60000}],
        "ts": 1737355500,
    }
    signature = sign_config_payload(secret=secret, config=config)
    tampered = dict(config)
    tampered["channels"] = [{"name": "pump_base", "max_duration_ms": 60000}]
    assert sign_config_payload(secret=secret, config=tampered) != signature


def test_wire_bytes_keep_signature_last_and_match_signed_body() -> None:
    secret = "node-secret-32-bytes-padding!!!!"
    config = {"node_id": "nd-ph-1", "version": 3, "ts": 10, "channels": []}
    config["sig"] = sign_config_payload(secret=secret, config=config)
    wire = signed_config_wire_bytes(config).decode()
    body = config_signing_bytes(config).decode()
    assert wire == body[:-1] + ',"sig":"' + config["sig"] + '"}'
    assert json.loads(wire)["channels"] == []
