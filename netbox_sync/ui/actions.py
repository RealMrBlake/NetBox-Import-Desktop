"""Long-running operations started from the UI. Everything here runs in background tasks."""

import threading
from pathlib import Path
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QFileDialog

from netbox_sync.core import agent_client, agent_collector, backups, exchange, lancom, netbox
from netbox_sync.core.client_sync import ClientSyncEngine
from netbox_sync.core.clients import (
    ClientScanError,
    effective_tenant,
    expand_targets,
    new_row,
    parse_tenant_rules,
    query_ad,
    scan_clients,
)
from netbox_sync.core.config import known_hosts_path
from netbox_sync.core.netbox import NetBoxError, related_id, related_name
from netbox_sync.core.switches import (
    PLATFORMS,
    cable_targets,
    describe_snapshot,
    discover_switch,
    plan_switch_sync,
    suggest_platform,
    sync_snapshot_to_netbox,
)
from netbox_sync.core.virtualization import load_source
from netbox_sync.core.vm_sync import VMSyncEngine
from netbox_sync.ui import widgets
from netbox_sync.ui.client_dialogs import ClientPreviewDialog, ClientTargetDialog
from netbox_sync.ui.dialogs import SwitchMappingDialog, SyncPreviewDialog
from netbox_sync.ui.tasks import area_log, logger


def _device_row(device):
    primary = getattr(device, "primary_ip", None) or getattr(device, "primary_ip4", None)
    address = ""
    if primary is not None:
        address = str(getattr(primary, "address", None) or (primary.get("address") if isinstance(primary, dict) else ""))
    device_type = getattr(device, "device_type", None)
    model = related_name(device, "device_type") or getattr(device_type, "model", "") or ""
    manufacturer = related_name(device_type, "manufacturer") if device_type is not None else ""
    platform = related_name(device, "platform")
    site = related_name(device, "site")
    tenant = related_name(device, "tenant")
    role = related_name(device, "role") or related_name(device, "device_role")
    name = str(device.name)
    chassis = getattr(device, "virtual_chassis", None)
    return {
        "id": device.id,
        "chassis": related_id(device, "virtual_chassis"),
        "chassis_master": related_id(chassis, "master") if chassis is not None else None,
        "vc_position": getattr(device, "vc_position", None),
        "stack_of": "",
        "name": name,
        "site": site,
        "tenant": tenant,
        "role": role,
        "model": model,
        "manufacturer": manufacturer,
        "host": address.split("/")[0] if address else "",
        "platform": suggest_platform(platform, manufacturer, model),
        "label": " · ".join(part for part in (name, site, tenant) if part),
    }


def _merge_stacks(rows):
    """Stack members are read through one SSH session: point them at the chassis master and its address."""
    chassis = {}
    for row in rows:
        if row["chassis"]:
            chassis.setdefault(row["chassis"], []).append(row)
    for members in chassis.values():
        master = next((row for row in members if row["id"] == row["chassis_master"]), None)
        master = master or min(members, key=lambda row: (not row["host"], row["vc_position"] or 0, row["name"]))
        host = master["host"] or next((row["host"] for row in members if row["host"]), "")
        master["host"] = host
        for row in members:
            if row is not master:
                row.update(host=host, stack_of=master["name"], stack_master=master["id"])
    return rows


class Actions:
    def __init__(self, window):
        self.window = window
        self.state = window.state
        self.tasks = window.tasks

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _netbox_params(self):
        profile = self.state.profile or {}
        return profile.get("netbox_url", ""), profile.get("netbox_token", ""), profile.get("netbox_ignore_ssl", False)

    def _connector(self):
        """Return a function for worker threads that yields a connected API object."""
        existing = self.state.nb
        url, token, ignore_ssl = self._netbox_params()

        def get(ctx):
            if existing is not None:
                return existing
            ctx.log(f"Verbinde zu NetBox ({url}) …")
            nb = netbox.connect(url, token, ignore_ssl)
            area_log("netbox")(f"Verbunden mit NetBox {nb.netbox_version}", "success")
            return nb
        return get

    def _netbox_failed(self, error, title="NetBox-Verbindung fehlgeschlagen"):
        if isinstance(error, NetBoxError):
            self.state.set_netbox(status="error", message=str(error))
        widgets.error(self.window, title, str(error), getattr(error, "traceback_text", None)
                      if not isinstance(error, NetBoxError) else None)

    def require_netbox_config(self):
        if self.state.netbox_configured():
            return True
        if widgets.confirm(self.window, "NetBox ist noch nicht eingerichtet",
                           "Bitte zuerst URL und API-Token der NetBox-Instanz hinterlegen.",
                           ok_text="Verbindungen öffnen"):
            self.window.navigate("connections")
        return False

    # ------------------------------------------------------------------
    # NetBox
    # ------------------------------------------------------------------

    def test_netbox(self, on_done=None):
        url, token, ignore_ssl = self._netbox_params()

        def work(ctx):
            ctx.log(f"Teste Verbindung zu {url} …")
            return netbox.connect(url, token, ignore_ssl)

        def success(nb):
            self.state.set_netbox(nb, "ok", f"Verbunden · NetBox {nb.netbox_version}")
            logger("netbox").log(25, "Verbindung zu NetBox %s erfolgreich", nb.netbox_version)
            self.window.toast(f"Verbindung zu NetBox {nb.netbox_version} erfolgreich")
            if on_done:
                on_done(True)

        def failed(error):
            self.state.set_netbox(status="error", message=str(error))
            logger("netbox").error("%s", error)
            if on_done:
                on_done(False)

        self.tasks.run(work, title="NetBox-Verbindungstest", area="netbox", on_success=success, on_error=failed)

    def load_targets(self, on_done=None):
        """Connect and load clusters, tenants and VRFs (needed by the IPAM tools)."""
        if not self.require_netbox_config():
            return
        connect = self._connector()

        def work(ctx):
            nb = connect(ctx)
            engine = VMSyncEngine(nb, log=area_log("vm"))
            engine.load_targets()
            return nb, engine

        def success(result):
            nb, engine = result
            self.state.set_netbox(nb, "ok", f"Verbunden · NetBox {nb.netbox_version}", engine)
            if on_done:
                on_done()

        self.tasks.run(work, title="NetBox-Daten laden", area="netbox", on_success=success,
                       on_error=self._netbox_failed)

    # ------------------------------------------------------------------
    # Virtual machines
    # ------------------------------------------------------------------

    def load_vms(self):
        offline = self.state.offline
        if not offline and not self.require_netbox_config():
            return
        sources = [dict(source) for source in self.state.sources if source.get("enabled", True)]
        if not sources:
            if widgets.confirm(self.window, "Keine aktive Quelle",
                               "Es ist noch keine aktive VMware- oder Proxmox-Quelle hinterlegt.",
                               ok_text="Quelle hinzufügen"):
                self.window.navigate("connections")
                self.window.pages["connections"].add_source()
            return
        connect = None if offline else self._connector()

        def work(ctx):
            nb = engine = None
            if connect is not None:
                nb = connect(ctx)
                engine = VMSyncEngine(nb, log=area_log("vm"))
                engine.load_targets()
                ctx.check_cancelled()
            vms, failures = [], []
            ctx.progress(0, len(sources), "Lese Quellen …")
            with ThreadPoolExecutor(max_workers=min(4, len(sources))) as pool:
                futures = {pool.submit(load_source, source, ctx.log): source for source in sources}
                for done, future in enumerate(as_completed(futures), start=1):
                    source = futures[future]
                    try:
                        loaded = future.result()
                        for index, vm in enumerate(loaded):
                            vm["id"] = f"{source['id']}:{index}:{vm['name']}"
                            vm["source_id"] = source["id"]
                        vms.extend(loaded)
                        ctx.log(f"{source['name']}: {len(loaded)} System(e) geladen", "success")
                    except Exception as error:  # noqa: BLE001
                        failures.append(f"{source['name']}: {error}")
                        ctx.log(f"{source['name']}: {error}", "error")
                    ctx.progress(done, len(sources), source["name"])
            vms.sort(key=lambda item: item["name"].casefold())
            return nb, engine, vms, failures

        def success(result):
            nb, engine, vms, failures = result
            if nb is not None:
                self.state.set_netbox(nb, "ok", f"Verbunden · NetBox {nb.netbox_version}", engine)
            self.state.vms = vms
            self.state.vms_loaded_at = time.time()
            self.state.vms_changed.emit()
            if failures and not vms:
                widgets.error(self.window, "Keine VMs geladen", "Keine Quelle konnte gelesen werden.",
                              "\n".join(failures))
            elif failures:
                widgets.message(self.window, "Teilweise geladen",
                                f"{len(vms)} System(e) geladen, {len(failures)} Quelle(n) nicht erreichbar.",
                                "warning", "\n".join(failures))
            else:
                self.window.toast(f"{len(vms)} System(e) aus {len(sources)} Quelle(n) geladen")

        self.tasks.run(work, title="VMs laden", area="vm", on_success=success, on_error=self._netbox_failed)

    # ------------------------------------------------------------------
    # Offline exchange files
    # ------------------------------------------------------------------

    def _default_export_name(self, kind):
        profile = (self.state.profile or {}).get("name", "export")
        safe = "".join(char if char.isalnum() or char in "-_" else "_" for char in profile)
        return f"{safe}-{kind}-{time.strftime('%Y%m%d-%H%M')}{exchange.FILE_SUFFIX}"

    def export_file(self, vms=(), switches=(), clients=()):
        """Write VMs, clients and/or ``(switch, snapshot)`` pairs to a JSON exchange file."""
        kind = "vms" if vms else ("clients" if clients else "switche")
        path, _filter = QFileDialog.getSaveFileName(
            self.window, "Für NetBox exportieren", self._default_export_name(kind),
            f"NetBox-Synchronizer-Export (*{exchange.FILE_SUFFIX});;JSON (*.json)")
        if not path:
            return
        if clients:
            rules = self.tenant_rules()
            clients = [dict(row, tenant=effective_tenant(row, rules) or "") for row in clients]
        data = exchange.build_export(vms, switches, (self.state.profile or {}).get("name", ""), clients)
        try:
            exchange.write_export(path, data)
        except OSError as error:
            widgets.error(self.window, "Export fehlgeschlagen", str(error))
            return
        parts = [f"{len(data['vms'])} VM(s)"] if data["vms"] else []
        parts += [f"{len(data['switches'])} Switch(e)"] if data["switches"] else []
        parts += [f"{len(data['clients'])} Client(s)"] if data["clients"] else []
        logger({"vms": "vm", "clients": "client"}.get(kind, "switch")).log(25, "Exportiert: %s → %s", ", ".join(parts), path)
        self.window.toast(f"{' und '.join(parts)} exportiert")
        if clients:
            self.mark_collected_done(clients)

    def _open_export(self):
        path, _filter = QFileDialog.getOpenFileName(
            self.window, "Exportdatei laden", "",
            f"NetBox-Synchronizer-Export (*{exchange.FILE_SUFFIX} *.json);;Alle Dateien (*)")
        if not path:
            return None
        try:
            return exchange.read_export(path)
        except (OSError, exchange.ExchangeError) as error:
            widgets.error(self.window, "Datei kann nicht geladen werden", str(error))
            return None

    def _after_file_import(self):
        """In online mode connect to NetBox so the loaded data can be imported right away."""
        if not self.state.offline and self.state.engine is None and self.state.netbox_configured():
            self.load_targets(on_done=self.state.vms_changed.emit)

    def import_vms_file(self):
        data = self._open_export()
        if data is None:
            return
        if not data["vms"]:
            widgets.message(self.window, "Keine VMs enthalten", "Die Datei enthält keine virtuellen Maschinen.", "info")
            return
        self.state.vms = sorted(exchange.prepare_vms(data["vms"]), key=lambda item: item["name"].casefold())
        self.state.vms_loaded_at = time.time()
        self.state.vms_changed.emit()
        origin = f" (Profil „{data['profile']}“, {data.get('created', '')[:10]})" if data.get("profile") else ""
        logger("vm").log(25, "%d VM(s) aus Datei geladen%s", len(self.state.vms), origin)
        self.window.toast(f"{len(self.state.vms)} VM(s) aus Datei geladen")
        self._after_file_import()

    def import_clients_file(self):
        data = self._open_export()
        if data is None:
            return
        if not data["clients"]:
            widgets.message(self.window, "Keine Clients enthalten", "Die Datei enthält keine Windows-Clients.", "info")
            return
        self.state.clients = sorted(data["clients"], key=lambda item: item["name"].casefold())
        self.state.clients_loaded_at = time.time()
        self.state.clients_collected = False
        self.state.clients_changed.emit()
        logger("client").log(25, "%d Client(s) aus Datei geladen", len(self.state.clients))
        self.window.toast(f"{len(self.state.clients)} Client(s) aus Datei geladen")
        if not self.state.offline and self.state.netbox_configured():
            self.load_client_devices()

    def import_switches_file(self):
        if self.state.profile is None:
            return
        data = self._open_export()
        if data is None:
            return
        if not data["switches"]:
            widgets.message(self.window, "Keine Switche enthalten", "Die Datei enthält keine Switch-Daten.", "info")
            return
        snapshots, added = exchange.merge_switches(self.state.switches, data["switches"], lambda: uuid.uuid4().hex)
        for switch_id, snapshot in snapshots.items():
            snapshot = lancom.reparse(snapshot)
            self.state.switch_snapshots[switch_id] = snapshot
            self.state.switch_status[switch_id] = ("ok", "aus Datei · " + describe_snapshot(snapshot))
        if added:
            self.state.touch()
        self.state.switches_changed.emit()
        text = f"{len(snapshots)} Switch(e) aus Datei geladen" + (f", {added} neu im Profil" if added else "")
        logger("switch").log(25, "%s", text)
        self.window.toast(text)

    def import_switch_backups(self):
        """One-off import of D-Link/Linksys configuration backups instead of SSH."""
        if self.state.profile is None:
            return
        paths, _filter = QFileDialog.getOpenFileNames(self.window, "Switch-Backup importieren", "",
                                                      backups.FILE_FILTER)
        if not paths:
            return
        devices = {row["name"].casefold(): row for row in self.state.netbox_devices or []}
        items, failures = [], []
        for path in paths:
            name = Path(path).name
            try:
                switch, snapshot = backups.parse_backup(Path(path).read_bytes(), name)
            except (OSError, backups.BackupError) as error:
                failures.append(f"{name}: {error}")
                continue
            switch["name"] = switch["name"] or Path(path).stem
            device = devices.get(switch["name"].casefold())
            items.append({"switch": {"name": device["name"] if device else switch["name"],
                                     "device_id": device["id"] if device else None,
                                     "platform": switch["platform"], "host": switch["host"], "port": 22},
                          "snapshot": snapshot, "file": name})
        if items:
            snapshots, added = exchange.merge_switches(self.state.switches, items, lambda: uuid.uuid4().hex)
            by_id = {switch["id"]: switch for switch in self.state.switches}
            for switch_id, snapshot in snapshots.items():
                self.state.switch_snapshots[switch_id] = snapshot
                self.state.switch_status[switch_id] = ("ok", "aus Backup · " + describe_snapshot(snapshot))
                stored = by_id.get(switch_id)
                if stored and stored.get("platform", "auto") == "auto":
                    stored["platform"] = snapshot["platform"]
                    self.state.touch()
            if added:
                self.state.touch()
            self.state.switches_changed.emit()
            names = ", ".join(item["switch"]["name"] for item in items)
            logger("switch").log(25, "Backup importiert: %s", names)
            self.window.toast(f"{len(items)} Switch-Backup(s) geladen" + (f", {added} neu im Profil" if added else "")
                              + " – jetzt „Nach NetBox übertragen“ wählen")
        if failures:
            widgets.message(self.window, "Nicht alle Backups gelesen",
                            f"{len(items)} von {len(paths)} Datei(en) importiert.", "warning", "\n".join(failures))

    # ------------------------------------------------------------------
    # Switches
    # ------------------------------------------------------------------

    def load_devices(self, on_done=None):
        if not self.require_netbox_config():
            return
        connect = self._connector()

        def work(ctx):
            nb = connect(ctx)
            ctx.log("Lade NetBox-Geräte …")
            devices = list(nb.dcim.devices.all())
            rows = _merge_stacks([_device_row(device) for device in devices if getattr(device, "name", None)])
            skipped = len(devices) - len(rows)
            ctx.log(f"{len(rows)} Geräte geladen" + (f" ({skipped} ohne Namen übersprungen)" if skipped else ""),
                    "success")
            return nb, sorted(rows, key=lambda row: row["name"].casefold())

        def success(result):
            nb, rows = result
            self.state.set_netbox(nb, "ok", f"Verbunden · NetBox {nb.netbox_version}")
            self.state.netbox_devices = rows
            if on_done:
                on_done(rows)

        self.tasks.run(work, title="NetBox-Geräte laden", area="switch", on_success=success,
                       on_error=self._netbox_failed)

    def discover_switches(self, switches):
        switches = [dict(switch) for switch in switches if switch.get("enabled", True)
                    and switch.get("platform") not in backups.BACKUP_PLATFORMS]
        if not switches:
            widgets.message(self.window, "Keine aktiven Switche", "Die ausgewählten Switche sind deaktiviert.", "info")
            return
        enable_lldp = bool(self.state.settings.get("enable_lldp"))
        parallel = max(1, int(self.state.settings.get("parallel_ssh", 4)))
        known_hosts = known_hosts_path()

        def work(ctx):
            snapshots, failures, transcripts = {}, {}, {}
            ctx.progress(0, len(switches), "Verbinde …")
            with ThreadPoolExecutor(max_workers=min(parallel, len(switches))) as pool:
                futures = {}
                for switch in switches:
                    ctx.log(f"{switch['name']}: lese {switch['host']} aus …")
                    futures[pool.submit(discover_switch, switch, enable_lldp, known_hosts, ctx.log)] = switch
                for done, future in enumerate(as_completed(futures), start=1):
                    switch = futures[future]
                    try:
                        snapshot = future.result()
                        snapshots[switch["id"]] = snapshot
                        ctx.log(f"{switch['name']}: {describe_snapshot(snapshot)}", "success")
                        if snapshot.get("lldp_enabled_automatically"):
                            ctx.log(f"{switch['name']}: LLDP war deaktiviert und wurde aktiviert", "warning")
                        elif snapshot.get("lldp_disabled"):
                            ctx.log(f"{switch['name']}: LLDP ist global deaktiviert – es werden keine Nachbarn "
                                    "erkannt. Bei Bedarf in den Einstellungen „LLDP aktivieren“ erlauben.", "warning")
                        if not snapshot["interfaces"]:
                            ctx.log(f"{switch['name']}: keine Schnittstellen erkannt – bitte SSH-Rohdaten prüfen",
                                    "warning")
                    except Exception as error:  # noqa: BLE001
                        problem = str(error)
                        if "getaddrinfo" in problem:
                            problem = (f"Host „{switch['host']}“ ist nicht auflösbar (keine Primär-IP in NetBox?). "
                                       "Stack-Mitglieder werden über den Stack-Master ausgelesen und können aus "
                                       "dem Profil entfernt werden.")
                        failures[switch["id"]] = problem
                        if getattr(error, "transcript", ""):
                            transcripts[switch["id"]] = error.transcript
                        ctx.log(f"{switch['name']}: {problem}", "error")
                    ctx.progress(done, len(switches), switch["name"])
                    if ctx.cancelled:
                        for pending in futures:
                            pending.cancel()
            return snapshots, failures, transcripts

        def success(result):
            snapshots, failures, transcripts = result
            for switch_id in snapshots:
                self.state.switch_failed_raw.pop(switch_id, None)
            for switch_id in failures:
                self.state.switch_failed_raw.pop(switch_id, None)
            self.state.switch_failed_raw.update(transcripts)
            by_id = {switch["id"]: switch for switch in self.state.switches}
            platform_updates = 0
            for switch_id, snapshot in snapshots.items():
                self.state.switch_snapshots[switch_id] = snapshot
                self.state.switch_status[switch_id] = ("ok", describe_snapshot(snapshot))
                stored = by_id.get(switch_id)
                if stored and stored.get("platform", "auto") == "auto" and snapshot.get("platform") in PLATFORMS:
                    stored["platform"] = snapshot["platform"]
                    platform_updates += 1
            for switch_id, problem in failures.items():
                self.state.switch_status[switch_id] = ("error", problem)
            if platform_updates:
                self.state.touch()
            self.state.switches_changed.emit()
            if failures:
                names = {switch["id"]: switch["name"] for switch in switches}
                widgets.message(self.window, "Nicht alle Switche ausgelesen",
                                f"{len(snapshots)} von {len(switches)} Switch(en) erfolgreich ausgelesen.", "warning",
                                "\n".join(f"{names.get(key, key)}: {value}" for key, value in failures.items()))
            else:
                self.window.toast(f"{len(snapshots)} Switch(e) ausgelesen")

        self.tasks.run(work, title="Switche auslesen", area="switch", on_success=success)

    def sync_switches(self, switch_ids, create_cables):
        if not self.require_netbox_config():
            return
        by_id = {switch["id"]: switch for switch in self.state.switches}
        backup = self.state.settings.get("backup_config")
        update_cables = create_cables and bool(self.state.settings.get("update_cables"))
        # VLAN and network decisions are shared by all switches of the profile.
        vlan_map = self.state.profile.setdefault("vlan_map", {})
        network_map = self.state.profile.setdefault("network_map", {})
        items = [(dict(by_id[switch_id], vlan_map=dict(vlan_map), network_map=dict(network_map)),
                  self.state.switch_snapshots[switch_id])
                 for switch_id in switch_ids if switch_id in by_id and switch_id in self.state.switch_snapshots]
        if not items:
            widgets.message(self.window, "Keine Daten", "Bitte die Switche zuerst auslesen.", "info")
            return
        connect = self._connector()
        log = area_log("switch")

        def plan(ctx):
            nb = connect(ctx)
            plans = []
            for index, (switch, snapshot) in enumerate(items):
                ctx.progress(index, len(items), switch["name"])
                ctx.log(f"{switch['name']}: ordne Schnittstellen und Nachbarn zu …")
                plans.append((switch, plan_switch_sync(nb, switch, snapshot)))
            return nb, plans

        def review(result):
            nb, plans = result
            self.state.set_netbox(nb, "ok", f"Verbunden · NetBox {nb.netbox_version}")
            reviewable = [(switch, item) for switch, item in plans if not item["error"]]
            needs_review = any(
                any(entry["method"] not in ("name", "new") or (entry["method"] == "new" and entry["physical"])
                    for entry in item["interfaces"]) or (create_cables and item["neighbors"])
                or any(not member["device_id"] for member in item.get("stack", []))
                or any(not network["stored"] and not network["existing"] for network in item["networks"])
                or any(not vlan["stored"] and vlan["method"] in ("new", "ambiguous") for vlan in item["vlans"])
                for _switch, item in reviewable)

            def ask():
                # Started after the planning task has finished, so the next
                # task is not rejected as "still busy".
                if needs_review:
                    dialog = SwitchMappingDialog(self.window, reviewable, create_cables,
                                                 interface_loader=lambda device_id: cable_targets(nb, device_id))
                    if not dialog.exec():
                        return
                    stored = {switch["id"]: switch for switch in self.state.switches}
                    vlan_map.clear()
                    vlan_map.update(dialog.vlan_map)
                    network_map.clear()
                    network_map.update(dialog.network_map)
                    for switch, _snapshot in items:
                        choices = dialog.result.get(switch["id"])
                        if choices:
                            switch.update(choices)
                            if switch["id"] in stored:
                                stored[switch["id"]].update(choices)
                        switch.update(vlan_map=dict(vlan_map), network_map=dict(network_map))
                        for legacy in ("network_vrfs", "create_prefixes", "create_vlans"):
                            switch.pop(legacy, None)
                            stored.get(switch["id"], {}).pop(legacy, None)
                    self.state.touch()
                    self.state.switches_changed.emit()  # ignored VLANs vanish from the VLAN column
                self.tasks.run(lambda ctx: preview(ctx, nb), title="Änderungen berechnen", area="switch",
                               on_success=show_preview, on_error=self._netbox_failed)
            QTimer.singleShot(0, ask)

        def preview(ctx, nb):
            reports = []
            for index, (switch, snapshot) in enumerate(items):
                ctx.progress(index, len(items), switch["name"])
                ctx.log(f"{switch['name']}: berechne Änderungen …")
                reports.append((switch, sync_snapshot_to_netbox(nb, switch, snapshot, create_cables, dry_run=True,
                                                                 backup_config=backup, update_cables=update_cables)))
            return nb, reports

        def show_preview(result):
            nb, reports = result

            def ask():
                # Opened after the preview task has fully finished, so the
                # follow-up task is not rejected as "still busy".
                dialog = SyncPreviewDialog(self.window, reports, create_cables)
                if not dialog.exec():
                    return
                peers = [f"{switch['name']}: {change}" for switch, report in reports
                         for change in report["changes"] if change.startswith(("Gegenstelle ", "Kabel-VLANs "))]
                sync_peers = not peers or widgets.confirm(
                    self.window, "Gegenstellen anpassen?",
                    f"{len(peers)} Kabel bzw. per Kabel verbundene Schnittstelle(n) anderer Geräte haben andere VLANs als "
                    "der Switch-Port. Sollen sie angeglichen werden (fehlende ergänzen, am Switch weggefallene "
                    "entfernen)? Ohne Anpassung wird nur der Switch synchronisiert.",
                    ok_text="Angleichen", cancel_text="Nur Switch", details="\n".join(peers))
                self._apply_switch_sync(nb, items, create_cables, log, update_cables, sync_peers)
            QTimer.singleShot(0, ask)

        self.tasks.run(plan, title="Zuordnung ermitteln", area="switch", on_success=review,
                       on_error=self._netbox_failed)

    def _apply_switch_sync(self, nb, items, create_cables, log, update_cables=False, sync_peers=True):
        def work(ctx):
            reports = []
            for index, (switch, snapshot) in enumerate(items):
                ctx.check_cancelled()
                ctx.progress(index, len(items), switch["name"])
                ctx.log(f"{switch['name']}: übertrage nach NetBox …")
                report = sync_snapshot_to_netbox(nb, switch, snapshot, create_cables, dry_run=False,
                                                 backup_config=self.state.settings.get("backup_config"),
                                                 update_cables=update_cables, sync_peer_vlans=sync_peers)
                for error in report["errors"]:
                    ctx.log(f"{switch['name']}: {error}", "error")
                for note in report.get("notes", []):
                    ctx.log(f"{switch['name']}: {note}", "warning")
                reports.append((switch, report))
            return reports

        def success(reports):
            totals = {}
            for _switch, report in reports:
                for key, value in report.items():
                    if isinstance(value, int):
                        totals[key] = totals.get(key, 0) + value
            text = (f"{totals.get('interfaces_created', 0)} Interfaces angelegt, "
                    f"{totals.get('interfaces_updated', 0)} geändert, "
                    f"{totals.get('ips_created', 0) + totals.get('ips_updated', 0)} IP-Adressen, "
                    f"{totals.get('cables_created', 0)} Kabel")
            log(f"Switch-Synchronisierung: {text}", "success")
            errors = [f"{switch['name']}: {error}" for switch, report in reports for error in report["errors"]]
            if errors:
                widgets.message(self.window, "Mit Problemen abgeschlossen", text + ".", "warning", "\n".join(errors))
            else:
                self.window.toast(f"NetBox aktualisiert: {text}")

        self.tasks.run(work, title="Switche synchronisieren", area="switch", on_success=success)

    # ------------------------------------------------------------------
    # Windows clients
    # ------------------------------------------------------------------

    def tenant_rules(self):
        """Parsed tenant rules of the profile; invalid text counts as no rules (the editor validates)."""
        try:
            return parse_tenant_rules(self.state.client_options.get("tenant_rules", ""))
        except ClientScanError:
            return []

    def _client_credential(self):
        if self.state.client_options.get("use_current_user"):
            return None
        return self.state.client_credential

    def load_client_devices(self):
        """Fetch the NetBox device names so the client table can mark new clients."""
        connect = self._connector()

        def work(ctx):
            nb = connect(ctx)
            engine = ClientSyncEngine(nb, area_log("client"))
            engine.load_existing()
            return nb, engine

        def success(result):
            nb, engine = result
            self.state.set_netbox(nb, "ok", f"Verbunden · NetBox {nb.netbox_version}")
            self.state.client_engine = engine
            self.state.clients_changed.emit()

        self.tasks.run(work, title="NetBox-Geräte laden", area="client", on_success=success,
                       on_error=self._netbox_failed)

    def scan_clients(self, rows=None):
        """Scan all targets from AD or the host list, or only the given result rows."""
        options = dict(self.state.client_options)
        credential = self._client_credential()
        parallel = max(1, int(self.state.settings.get("parallel_wmi", 8)))
        mode = options.get("mode", "ad")
        hosts = []
        agent = mode == "agent"
        agent_key = (self.state.profile or {}).get("agent_key", "")
        agent_port = int(options.get("agent_port") or agent_client.DEFAULT_PORT)
        if agent and not agent_key:
            widgets.message(self.window, "Agent-Schlüssel fehlt",
                            "Bitte zuerst einen Agent-Schlüssel erzeugen und mit der Agent-Konfiguration verteilen.",
                            "info")
            return
        if agent:
            parallel = max(parallel, 32)
        if rows is None and mode in ("hosts", "agent"):
            try:
                hosts = expand_targets(options.get("agent_targets" if agent else "hosts", ""))
            except ClientScanError as error:
                widgets.error(self.window, "Ungültige Eingabe", str(error))
                return
            if not hosts:
                widgets.message(self.window, "Keine Ziele", "Bitte Hostnamen, IP-Adressen oder Bereiche eintragen.",
                                "info")
                return
        connect = self._connector() if not self.state.offline and self.state.netbox_configured() else None
        targets_given = [dict(row) for row in rows] if rows is not None else None

        def work(ctx):
            nb = engine = None
            if connect is not None:
                try:
                    nb = connect(ctx)
                    engine = ClientSyncEngine(nb, ctx.log)
                    engine.load_existing()
                except Exception as error:  # noqa: BLE001 - the scan itself does not need NetBox
                    ctx.log(f"NetBox nicht erreichbar, Abgleich übersprungen: {error}", "warning")
                    nb = engine = None
            if targets_given is not None:
                targets = targets_given
            elif mode == "ad":
                targets = query_ad(options, credential, ctx.log, lambda: ctx.cancelled)
            else:
                targets = [new_row(host) for host in hosts]
            ctx.check_cancelled()
            lock = threading.Lock()
            done = [0]

            def on_result(row):
                with lock:
                    done[0] += 1
                    ctx.progress(done[0], len(targets), row["name"])

            ctx.progress(0, len(targets), "")
            extra = ({"query": lambda host: agent_client.query(host, agent_key, agent_port), "port": agent_port,
                      "service": "Agent"} if agent else {})
            results = scan_clients(targets, credential, bool(options.get("use_ssl")), parallel, log=ctx.log,
                                   on_result=on_result, cancelled=lambda: ctx.cancelled, **extra)
            ctx.check_cancelled()
            by_host = {row["host"]: row for row in results}
            scanned = [by_host.get(row["host"], row) for row in targets]
            if agent and targets_given is None:
                # A range scan: only hosts where an agent answered (or rejected us) are of interest.
                scanned = [row for row in scanned if row["status"] != "offline"]
            return nb, engine, scanned

        def success(result):
            nb, engine, scanned = result
            if nb is not None:
                self.state.set_netbox(nb, "ok", f"Verbunden · NetBox {nb.netbox_version}")
                self.state.client_engine = engine
            rows_now = scanned
            if targets_given is not None:
                by_host = {row["host"]: row for row in scanned}
                rows_now = [by_host.get(row["host"], row) for row in self.state.clients]
            unique = {}
            for row in rows_now:
                current = unique.get(row["id"])
                if current is None or (current["status"] != "ok" and row["status"] == "ok"):
                    unique[row["id"]] = row
            self.state.clients = sorted(unique.values(), key=lambda item: item["name"].casefold())
            self.state.clients_loaded_at = time.time()
            self.state.clients_collected = False
            self.state.clients_changed.emit()
            counts = {status: sum(1 for row in scanned if row["status"] == status)
                      for status in ("ok", "offline", "error")}
            text = (f"{counts['ok']} Client(s) ausgelesen, {counts['offline']} nicht erreichbar, "
                    f"{counts['error']} mit Fehler")
            logger("client").log(25 if counts["ok"] else 30, "%s", text)
            denied = sum(1 for row in scanned if row["status"] == "error" and "Zugriff verweigert" in row["message"])
            if denied and not counts["ok"]:
                widgets.message(self.window, "Zugriff verweigert",
                                "Kein Client hat die Abfrage erlaubt. Das verwendete Konto braucht lokale "
                                "Administratorrechte auf den Clients – bitte mit einem Domänen-Admin anmelden.",
                                "warning")
            else:
                self.window.toast(text, "success" if counts["ok"] else "warning")

        def failed(error):
            widgets.error(self.window, "Abfrage fehlgeschlagen", str(error),
                          getattr(error, "traceback_text", None) if not isinstance(error, ClientScanError) else None)

        self.tasks.run(work, title="Windows-Clients abfragen", area="client", on_success=success, on_error=failed)

    def sync_clients(self, rows):
        if not self.require_netbox_config():
            return
        rows = [dict(row) for row in rows if row.get("status") == "ok"]
        if not rows:
            widgets.message(self.window, "Keine abgefragten Clients",
                            "Nur erfolgreich abgefragte Clients (Status „OK“) können übertragen werden.", "info")
            return
        connect = self._connector()

        def load(ctx):
            nb = connect(ctx)
            engine = ClientSyncEngine(nb, area_log("client"))
            engine.load_targets()
            return nb, engine

        def loaded(result):
            nb, engine = result
            self.state.set_netbox(nb, "ok", f"Verbunden · NetBox {nb.netbox_version}")

            def ask():
                if not engine.sites:
                    widgets.message(self.window, "Kein Standort vorhanden",
                                    "In NetBox ist noch kein Standort (Site) angelegt. Geräte brauchen einen Standort.",
                                    "warning")
                    return
                assigned = {row["id"]: tenant for row in rows
                            if (tenant := effective_tenant(row, self.tenant_rules()))}
                dialog = ClientTargetDialog(self.window, engine, self.state.client_options, len(rows), assigned)
                if not dialog.exec():
                    return
                choice = dialog.result
                options = self.state.client_options
                self.state.update_client_options(
                    netbox_site=choice["site_id"] or options.get("netbox_site"), netbox_role=choice["role_name"],
                    netbox_tenant=choice["tenant_id"] or options.get("netbox_tenant"),
                    tenant_sites={**(options.get("tenant_sites") or {}), **choice["tenant_sites"]},
                    sync_interfaces=choice["interfaces"], update_existing=choice["update_existing"],
                    sync_software=choice["software"])
                choice["tenant_names"] = assigned
                self._preview_clients(engine, rows, choice)
            QTimer.singleShot(0, ask)

        self.tasks.run(load, title="NetBox-Daten laden", area="client", on_success=loaded,
                       on_error=self._netbox_failed)

    @staticmethod
    def _run_client_sync(engine, rows, choice, ctx, dry_run, role_id=None):
        return engine.sync(rows, choice["site_id"], role_id or choice["role_id"], choice["tenant_id"],
                           choice["interfaces"], choice["update_existing"], dry_run=dry_run,
                           progress=ctx.progress, cancelled=lambda: ctx.cancelled, software=choice.get("software", False),
                           tenant_names=choice.get("tenant_names"), tenant_sites=choice.get("tenant_sites"))

    def _preview_clients(self, engine, rows, choice):
        def show(report):
            def ask():
                new_role = None if choice["role_id"] else choice["role_name"]
                if ClientPreviewDialog(self.window, report, new_role).exec():
                    self._apply_clients(engine, rows, choice)
            QTimer.singleShot(0, ask)

        self.tasks.run(lambda ctx: self._run_client_sync(engine, rows, choice, ctx, True),
                       title="Änderungen berechnen", area="client", on_success=show, on_error=self._netbox_failed)

    def _apply_clients(self, engine, rows, choice):
        def work(ctx):
            role_id = choice["role_id"] or engine.create_role(choice["role_name"])
            report = self._run_client_sync(engine, rows, choice, ctx, False, role_id)
            engine.load_existing()
            return report

        def success(report):
            self.state.client_engine = engine
            done = set(report["done"])  # failed and skipped clients stay selected and "new found"
            self.mark_collected_done([row for row in rows if row["id"] in done])
            self.state.clients_changed.emit()
            text = (f"{report['devices_created']} Geräte angelegt, {report['devices_updated']} aktualisiert, "
                    f"{report['interfaces_created']} Schnittstellen, {report['ips_created']} IP-Adressen"
                    + (f", {report['assets_created']} Assets angelegt, {report['assets_updated']} aktualisiert"
                       if report.get("assets_created") or report.get("assets_updated") else "")
                    + (f", {report['software_installed']} Software-Installationen angelegt, "
                       f"{report['software_removed']} entfernt"
                       if report.get("software_installed") or report.get("software_removed") else ""))
            area_log("client")(f"Client-Übertragung: {text}", "success")
            if report["errors"]:
                widgets.message(self.window, "Mit Problemen abgeschlossen", text + ".", "warning",
                                "\n".join(report["errors"]))
            else:
                self.window.toast(f"NetBox aktualisiert: {text}")

        self.tasks.run(work, title="Clients übertragen", area="client", on_success=success,
                       on_error=self._netbox_failed)

    # ------------------------------------------------------------------
    # Background agent collection
    # ------------------------------------------------------------------

    def collected_path(self):
        return agent_collector.inventory_path((self.state.profile or {}).get("name", ""))

    def show_collected(self, quiet=False):
        """Load the inventory collected in the background into the client table."""
        if self.state.profile is None:
            return
        data = agent_collector.load_inventory(self.collected_path())
        if not data["clients"]:
            if not quiet:
                widgets.message(self.window, "Noch nichts gesammelt",
                                "Für dieses Profil wurden noch keine Clients im Hintergrund gesammelt. „Jetzt "
                                "sammeln“ oder die Hintergrund-Sammlung einrichten.", "info")
            return
        self.state.clients = agent_collector.rows(data)
        self.state.clients_loaded_at = data.get("updated") or time.time()
        self.state.clients_collected = True
        self.state.clients_changed.emit()
        new = sum(1 for row in self.state.clients if row.get("new_found"))
        if not quiet:
            self.window.toast(f"{len(self.state.clients)} gesammelte Client(s) geladen, {new} neu gefunden")
        if not quiet and not self.state.offline and self.state.netbox_configured()                 and self.state.client_engine is None:
            self.load_client_devices()

    def collect_now(self):
        profile = self.state.profile
        if profile is None:
            return
        profile = dict(profile, clients=dict(self.state.client_options))
        parallel = max(32, int(self.state.settings.get("parallel_wmi", 8)))
        path = self.collected_path()

        def work(ctx):
            return agent_collector.collect(profile, parallel, path, ctx.log, lambda: ctx.cancelled)

        def success(summary):
            self.show_collected(quiet=True)
            self.window.toast(f"{summary['ok']} Client(s) erreicht, {len(summary['new'])} neu, "
                              f"{summary['total']} im Inventar", "success")

        def failed(error):
            widgets.error(self.window, "Sammeln fehlgeschlagen", str(error),
                          None if isinstance(error, agent_collector.CollectError)
                          else getattr(error, "traceback_text", None))

        self.tasks.run(work, title="Agent-Inventar sammeln", area="client", on_success=success, on_error=failed)

    def mark_collected_done(self, rows):
        """Exported or transferred clients are no longer selected nor "new found"."""
        self.state.clients_done.emit([row["id"] for row in rows])
        ids = {row["id"] for row in rows if row.get("new_found")}
        if not ids or self.state.profile is None:
            return
        try:
            agent_collector.mark_done(self.collected_path(), ids)
        except OSError as error:
            logger("client").warning("Agent-Inventar nicht aktualisiert: %s", error)
        for row in self.state.clients:
            if row["id"] in ids:
                row["new_found"] = False

    def remove_collected(self, rows):
        ids = [row["id"] for row in rows]
        agent_collector.remove(self.collected_path(), ids)
        self.state.clients = [row for row in self.state.clients if row["id"] not in set(ids)]
        self.state.clients_changed.emit()
