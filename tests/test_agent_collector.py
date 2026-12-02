"""Background agent collection: inventory keeps clients that are offline later."""

import pytest

from netbox_sync.core import agent_collector

PROFILE = {"name": "Kunde A", "agent_key": "k",
           "clients": {"agent_targets": "10.0.0.1-3", "agent_port": 8731}}


def _fake(online):
    def query(host):
        if host not in online:
            return {"host": host, "ok": False, "error": "wrong key"}
        return {"host": host, "ok": True, "source": "agent", "name": f"pc-{host.rsplit('.', 1)[1]}",
                "serial": host, "nics": []}
    return query


@pytest.fixture(autouse=True)
def _all_ports_open(monkeypatch):
    monkeypatch.setattr("netbox_sync.core.clients.port_open", lambda *_args, **_kw: True)


def test_collect_keeps_offline_clients_and_marks_new(tmp_path):
    path = tmp_path / "inv.json"
    first = agent_collector.collect(PROFILE, 4, path, query=_fake({"10.0.0.1", "10.0.0.2"}), now=1000)
    assert sorted(first["new"]) == ["PC-1", "PC-2"]
    assert first["errors"] == 1

    second = agent_collector.collect(PROFILE, 4, path, query=_fake({"10.0.0.3"}), now=2000)
    assert second["new"] == ["PC-3"]
    data = agent_collector.load_inventory(path)
    assert sorted(data["clients"]) == ["pc-1", "pc-2", "pc-3"]
    assert data["clients"]["pc-1"]["last_seen"] == 1000
    assert data["clients"]["pc-3"]["first_seen"] == 2000
    assert len(data["runs"]) == 2

    third = agent_collector.collect(PROFILE, 4, path, query=_fake({"10.0.0.1"}), now=3000)
    assert third["new"] == []
    data = agent_collector.load_inventory(path)
    assert data["clients"]["pc-1"]["first_seen"] == 1000
    assert data["clients"]["pc-1"]["last_seen"] == 3000
    assert all(row["status"] == "ok" for row in agent_collector.rows(data))


def test_mark_done_survives_next_collection(tmp_path):
    path = tmp_path / "inv.json"
    agent_collector.collect(PROFILE, 4, path, query=_fake({"10.0.0.1", "10.0.0.2"}), now=1000)
    assert agent_collector.mark_done(path, {"pc-1"})
    agent_collector.collect(PROFILE, 4, path, query=_fake({"10.0.0.1"}), now=2000)
    clients = agent_collector.load_inventory(path)["clients"]
    assert clients["pc-1"]["new_found"] is False
    assert clients["pc-2"]["new_found"] is True


def test_collect_needs_key_and_targets(tmp_path):
    with pytest.raises(agent_collector.CollectError):
        agent_collector.collect(dict(PROFILE, agent_key=""), path=tmp_path / "x.json")
    with pytest.raises(agent_collector.CollectError):
        agent_collector.collect(dict(PROFILE, clients={}), path=tmp_path / "x.json")


def test_run_lock_skips_second_instance(tmp_path):
    path = tmp_path / "inv.json"
    with agent_collector._RunLock(path) as first:
        with agent_collector._RunLock(path) as second:
            assert first and not second
    with agent_collector._RunLock(path) as again:
        assert again


def test_inventory_path_is_safe(tmp_path):
    assert agent_collector.inventory_path("Kunde/A:B", tmp_path).name == "Kunde_A_B.json"
