import json

import pytest

from netbox_sync.core.profile_transfer import (
    ProfileTransferError,
    build_profile_export,
    profile_from_export,
    read_profile_export,
    write_profile_export,
)


def _profile():
    return {
        "name": "Kunde A", "netbox_url": "https://netbox.example", "netbox_token": "token-123",
        "agent_key": "agent-key", "netbox_ignore_ssl": True,
        "sources": [{"id": "s1", "type": "proxmox", "name": "PVE", "token_secret": "geheim", "_runtime": 1}],
        "switches": [{"id": "w1", "name": "sw1", "host": "10.0.0.1", "password": "pw"}],
        "snmp_credentials": [{"version": "2c", "community": "public"}],
        "cluster_map": {"s1:c": "PVE-Prod"}, "clients": {"targets": "10.0.0.0/24"},
    }


def test_export_with_password_roundtrip(tmp_path):
    path = tmp_path / "a.nbprofile"
    write_profile_export(path, build_profile_export(_profile(), "sehr-geheim"))
    raw = path.read_text(encoding="utf-8")
    for secret in ("token-123", "agent-key", "geheim\"", "\"pw\"", "public", "_runtime"):
        assert secret not in raw
    data = read_profile_export(path)
    with pytest.raises(ProfileTransferError):
        profile_from_export(data, password="falsch")
    profile = profile_from_export(data, "Kunde B", "sehr-geheim")
    assert profile["name"] == "Kunde B"
    assert profile["netbox_token"] == "token-123" and profile["agent_key"] == "agent-key"
    assert profile["sources"][0]["token_secret"] == "geheim"
    assert profile["switches"][0]["password"] == "pw"
    assert profile["snmp_credentials"][0]["community"] == "public"
    assert profile["cluster_map"] == {"s1:c": "PVE-Prod"}
    assert profile["clients"]["targets"] == "10.0.0.0/24"


def test_export_without_secrets(tmp_path):
    data = build_profile_export(_profile())
    assert data["secrets"] is None
    profile = profile_from_export(data)
    assert profile["name"] == "Kunde A" and profile["netbox_token"] == ""
    assert "password" not in profile["switches"][0]


def test_rejects_foreign_file(tmp_path):
    path = tmp_path / "x.json"
    path.write_text(json.dumps({"vms": []}), encoding="utf-8")
    with pytest.raises(ProfileTransferError):
        read_profile_export(path)
