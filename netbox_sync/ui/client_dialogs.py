"""Dialogs for transferring scanned Windows clients to NetBox."""

import csv
import json
import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QPlainTextEdit,
    QScrollArea,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from netbox_sync.core.client_sync import clean_manufacturer
from netbox_sync.core.clients import ClientScanError, match_tenant, os_label, os_version_label, parse_tenant_rules

from netbox_sync.ui.dialogs import _Dialog, _mark_invalid
from netbox_sync.ui.icons import icon
from netbox_sync.ui.theme import theme
from netbox_sync.ui.models import Column, FilterProxy, RowTableModel
from netbox_sync.ui.widgets import (
    Badge,
    Banner,
    SearchableComboBox,
    SearchField,
    Table,
    button,
    checkbox,
    error,
    form_dialog_buttons,
    label,
)

ROLE_HINTS = ("client", "arbeitsplatz", "workstation", "pc", "notebook")


class ClientSoftwareDialog(_Dialog):
    """Installed software of one client (from the NetBox Windows Agent), searchable and exportable."""

    def __init__(self, parent, row):
        software = row.get("software") or []
        super().__init__(parent, f"Software – {row['name']}",
                         f"{len(software)} Programme laut NetBox-Agent (maschinenweit installierte Software)"
                         + (f" · erfasst {row['scanned_text']}" if row.get("scanned_text") else ""), width=760)
        self.resize(900, 640)
        self.row = row
        self.search = SearchField("Programm, Version, Hersteller …")
        self.root.addWidget(self.search)
        columns = [Column("name", "Programm", 420), Column("version", "Version", 150),
                   Column("publisher", "Hersteller", 260)]
        self.model = RowTableModel(columns, row_id=lambda item: (item["name"], item["version"]))
        self.model.set_rows(software)
        self.proxy = FilterProxy(self.model)
        self.search.textChanged.connect(self.proxy.set_text)
        table = Table()
        table.setModel(self.proxy)
        table.sortByColumn(0, Qt.AscendingOrder)
        for index, column in enumerate(columns):
            table.setColumnWidth(index, column.width)
        self.root.addWidget(table, 1)
        buttons = QHBoxLayout()
        buttons.addWidget(button("Als CSV speichern …", "download", on_click=self.save_csv))
        buttons.addWidget(button("Kopieren", "copy", on_click=self.copy))
        buttons.addStretch(1)
        buttons.addWidget(button("Schließen", variant="primary", on_click=self.accept))
        self.root.addLayout(buttons)

    def _lines(self):
        return [(item["name"], item["version"], item["publisher"]) for item in self.row.get("software") or []]

    def copy(self):
        QGuiApplication.clipboard().setText("\n".join("\t".join(line) for line in self._lines()))

    def save_csv(self):
        path, _filter = QFileDialog.getSaveFileName(self, "Software speichern", f"{self.row['name']}-software.csv",
                                                    "CSV (*.csv)")
        if not path:
            return
        try:
            # utf-8-sig and semicolons so that Excel opens it directly
            with open(path, "w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream, delimiter=";")
                writer.writerow(("Programm", "Version", "Hersteller"))
                writer.writerows(self._lines())
        except OSError as problem:
            error(self, "Speichern fehlgeschlagen", str(problem))


def _when(timestamp):
    return time.strftime("%d.%m.%Y %H:%M", time.localtime(timestamp)) if timestamp else ""


def _size(value, unit=1e9, suffix="GB"):
    return f"{value / unit:,.0f} {suffix}".replace(",", ".") if value else ""


def _table(columns, rows):
    model = RowTableModel(columns, row_id=lambda item: id(item))
    model.set_rows(rows)
    proxy = FilterProxy(model)
    view = Table()
    view.setModel(proxy)
    for index, column in enumerate(columns):
        view.setColumnWidth(index, column.width)
    view._model, view._proxy = model, proxy  # keep Python references alive
    return view


class ClientDetailDialog(_Dialog):
    """Everything known about one scanned or collected client."""

    STATUS = {"ok": "OK", "offline": "Nicht erreichbar", "error": "Fehler", "pending": "Nur AD"}

    def __init__(self, parent, row, netbox_state=""):
        source = (f"NetBox-Agent {row.get('agent_version', '')}".strip() if row.get("source") == "agent"
                  else ("WinRM" if row.get("source") else ""))
        subtitle = " · ".join(part for part in (
            row.get("host") if row.get("host") != row["name"] else "",
            self.STATUS.get(row.get("status"), ""),
            source,
            f"erfasst {_when(row.get('scanned_at'))}" if row.get("scanned_at") else "",
            "neu gefunden" if row.get("new_found") else "",
        ) if part)
        super().__init__(parent, row["name"], subtitle, width=760)
        self.resize(940, 680)
        self.row = row
        if row.get("message"):
            self.root.addWidget(Banner(row["message"], "warning" if row.get("status") == "offline" else "error"))
        tabs = QTabWidget()
        tabs.addTab(self._overview(netbox_state), "Übersicht")
        interfaces = row.get("interfaces") or []
        tabs.addTab(self._network(interfaces), f"Netzwerk ({len(interfaces)})")
        tabs.addTab(self._hardware(), "Datenträger & RAM")
        software = row.get("software") or []
        tabs.addTab(self._software(software), f"Software ({len(software)})")
        self.root.addWidget(tabs, 1)
        buttons = QHBoxLayout()
        buttons.addWidget(button("Übersicht kopieren", "copy", on_click=self.copy_text,
                                 tooltip="Alle Angaben der Übersicht als Text in die Zwischenablage"))
        buttons.addWidget(button("Rohdaten kopieren", "copy", variant="ghost", on_click=self.copy_json,
                                 tooltip="Alle erfassten Daten als JSON"))
        buttons.addStretch(1)
        buttons.addWidget(button("Schließen", variant="primary", on_click=self.accept))
        self.root.addLayout(buttons)

    # ------------------------------------------------------------------

    def _sections(self, netbox_state):
        row, ad = self.row, self.row.get("ad") or {}
        cpu = f"{row['cpu']} ({row['cores']} Kerne)" if row.get("cpu") and row.get("cores") else row.get("cpu")
        return [
            ("Gerät", [
                ("Name", row["name"]),
                ("Adresse", row.get("host")),
                ("Domäne", row.get("domain")),
                ("Angemeldeter Benutzer", row.get("user")),
                ("Mandant", row.get("tenant")),
                ("NetBox", netbox_state),
            ]),
            ("Hardware", [
                ("Hersteller", clean_manufacturer(row.get("manufacturer"))),
                ("Modell", row.get("model")),
                ("Maschinentyp", row.get("machine_type")),
                ("Seriennummer", row.get("serial")),
                ("Bauform", row.get("chassis")),
                ("BIOS", row.get("bios_version")),
                ("UUID", row.get("uuid")),
                ("Prozessor", cpu),
                ("Arbeitsspeicher", _size(row.get("memory"), 1024 ** 3)),
            ]),
            ("Betriebssystem", [
                ("System", os_label(row)),
                ("Version", os_version_label(row)),
                ("Architektur", row.get("os_architecture")),
                ("Installiert", (row.get("installed") or "").replace("T", " ")),
                ("Letzter Start", (row.get("last_boot") or "").replace("T", " ")),
            ]),
            ("Erfassung", [
                ("Quelle", "NetBox-Agent" if row.get("source") == "agent" else ("WinRM" if row.get("source") else "")),
                ("Agent-Version", row.get("agent_version")),
                ("Abgefragt", _when(row.get("scanned_at"))),
                ("Erstmals gesehen", _when(row.get("first_seen"))),
                ("Zuletzt gesehen", _when(row.get("last_seen"))),
            ]),
            ("Active Directory", [
                ("Kontoname", ad.get("name")),
                ("DNS-Name", ad.get("dns")),
                ("Pfad", ad.get("dn")),
                ("Beschreibung", ad.get("description")),
                ("Letzte Anmeldung", _when(ad.get("last_logon"))),
                ("Deaktiviert", "ja" if ad.get("disabled") else ""),
            ]),
        ]

    def _overview(self, netbox_state):
        content = QWidget()
        grid = QGridLayout(content)
        grid.setContentsMargins(4, 8, 12, 8)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        self.text_lines = []
        line = 0
        for title, fields in self._sections(netbox_state):
            fields = [(caption, str(value)) for caption, value in fields if value]
            if not fields:
                continue
            heading = label(title, object_name="CardTitle")
            heading.setContentsMargins(0, 10 if line else 0, 0, 2)
            grid.addWidget(heading, line, 0, 1, 2)
            line += 1
            self.text_lines.append(f"[{title}]")
            for caption, value in fields:
                grid.addWidget(label(caption, muted=True), line, 0, Qt.AlignTop)
                grid.addWidget(label(value, wrap=True, selectable=True), line, 1)
                self.text_lines.append(f"{caption}: {value}")
                line += 1
        grid.setRowStretch(line, 1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setWidget(content)
        return scroll

    def _network(self, interfaces):
        return _table([
            Column("name", "Name", 170),
            Column("description", "Adapter", 220),
            Column("mac", "MAC-Adresse", 140),
            Column("ips", "IP-Adressen", 200, value=lambda item: ", ".join(item.get("ips") or [])),
            Column("gateway", "Gateway", 120, value=lambda item: ", ".join(item.get("gateway") or [])),
            Column("dhcp", "DHCP", 60, value=lambda item: "ja" if item.get("dhcp") else "nein"),
            Column("kind", "Art", 70, value=lambda item: "WLAN" if item.get("wireless") else "LAN"),
            Column("speed", "Geschw.", 90, value=lambda item: f"{item['speed_mbps']} Mbit/s"
                   if item.get("speed_mbps") else "", sort=lambda item: item.get("speed_mbps") or 0),
        ], interfaces)

    def _hardware(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(label("Datenträger", object_name="CardTitle"))
        layout.addWidget(_table([
            Column("model", "Modell", 360),
            Column("size", "Größe", 110, value=lambda item: _size(item.get("size")),
                   sort=lambda item: item.get("size") or 0),
            Column("serial", "Seriennummer", 240),
        ], self.row.get("disks") or []), 1)
        layout.addWidget(label("Speichermodule", object_name="CardTitle"))
        layout.addWidget(_table([
            Column("bank", "Steckplatz", 160),
            Column("manufacturer", "Hersteller", 160),
            Column("part_number", "Teilenummer", 220),
            Column("capacity", "Größe", 100, value=lambda item: _size(item.get("capacity"), 1024 ** 3),
                   sort=lambda item: item.get("capacity") or 0),
        ], self.row.get("memory_modules") or []), 1)
        return widget

    def _software(self, software):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)
        bar = QHBoxLayout()
        search = SearchField("Programm, Version, Hersteller …")
        bar.addWidget(search, 1)
        export = button("Als CSV speichern …", "download",
                        on_click=lambda: ClientSoftwareDialog(self, self.row).save_csv())
        export.setEnabled(bool(software))
        bar.addWidget(export)
        layout.addLayout(bar)
        view = _table([Column("name", "Programm", 420), Column("version", "Version", 150),
                       Column("publisher", "Hersteller", 260)], software)
        view.sortByColumn(0, Qt.AscendingOrder)
        search.textChanged.connect(view._proxy.set_text)
        layout.addWidget(view, 1)
        if not software:
            layout.addWidget(label("Die Softwareliste liefert nur der NetBox-Agent.", muted=True))
        return widget

    def copy_text(self):
        QGuiApplication.clipboard().setText("\n".join(self.text_lines))

    def copy_json(self):
        QGuiApplication.clipboard().setText(json.dumps(self.row, indent=2, ensure_ascii=False, default=str))


class TenantRulesDialog(_Dialog):
    """Edit the tenant rules (IP networks, ranges and name patterns → NetBox tenant)."""

    EXAMPLE = ("# Muster = Mandant   (die erste passende Zeile gilt)\n"
               "10.10.0.0/16 = Kunde Nord\n"
               "192.168.20.10-99 = Kunde Süd\n"
               "HH-* = Standort Hamburg\n"
               "*-NB?? = Außendienst\n")

    def __init__(self, parent, text, clients=()):
        super().__init__(parent, "Mandanten-Zuordnung",
                         "Ordnet Clients beim Übertragen nach NetBox (und im Export) einem Mandanten zu. Eine Regel "
                         "pro Zeile: links IP-Netz, IP-Bereich oder Namensschema, rechts der Mandant, wie er in "
                         "NetBox heißt.", width=720)
        self.resize(820, 640)
        self.clients = list(clients)
        self.text = text
        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText(self.EXAMPLE)
        self.editor.setPlainText(text)
        self.editor.setMinimumHeight(170)
        self.root.addWidget(self.editor, 1)
        self.root.addWidget(label(
            "IP-Regeln prüfen die Zieladresse und alle IP-Adressen des Clients (10.0.0.0/24, 10.0.0.5, "
            "10.0.0.10-50). Namensschemata gelten für den Computernamen ohne Groß-/Kleinschreibung: * = beliebig "
            "viele Zeichen, ? = genau ein Zeichen, [0-9] = eine Ziffer. Clients ohne passende Regel erhalten den "
            "Standard-Mandanten aus dem Übertragungsdialog. # leitet einen Kommentar ein.", muted=True, wrap=True))
        self.status = label("", wrap=True)
        self.root.addWidget(self.status)
        self.preview = _table([
            Column("name", "Client", 180),
            Column("host", "Adresse", 140),
            Column("match", "Mandant", 200, color=lambda item: "accent" if item["match"] else "text_faint",
                   value=lambda item: item["match"] or "– Standard-Mandant –"),
        ], [])
        self.preview.sortByColumn(2, Qt.AscendingOrder)
        self.preview.setVisible(bool(self.clients))
        self.root.addWidget(self.preview, 2)
        self.root.addWidget(self.error_banner)
        buttons, _ok = form_dialog_buttons(self, "Übernehmen")
        self.root.addWidget(buttons)
        self.editor.textChanged.connect(self._check)
        self._check()

    def _check(self):
        try:
            rules = parse_tenant_rules(self.editor.toPlainText())
        except ClientScanError as problem:
            self.status.setText(f"⚠ {problem}")
            self.status.setProperty("muted", False)
            return None
        self.error_banner.hide()
        rows = [{"name": row["name"], "host": row.get("host", ""), "match": match_tenant(row, rules)}
                for row in self.clients]
        self.preview._model.set_rows(rows)
        if not self.clients:
            self.status.setText(f"{len(rules)} Regel(n). Die Vorschau erscheint, sobald Clients abgefragt oder "
                                "geladen sind.")
        else:
            hits = sum(1 for row in rows if row["match"])
            self.status.setText(f"{len(rules)} Regel(n) · {hits} von {len(rows)} geladenen Clients zugeordnet")
        return rules

    def accept(self):
        if self._check() is None:
            self.show_error(self.status.text().lstrip("⚠ "))
            return
        self.text = self.editor.toPlainText().strip()
        super().accept()


class ClientTargetDialog(_Dialog):
    """Choose site, role and tenant for the new devices.

    Clients with a tenant rule get one site per tenant; site and default tenant are only
    asked for when there are clients without a rule.
    """

    def __init__(self, parent, engine, options, count, assigned=None):
        assigned = assigned or {}
        super().__init__(parent, "Nach NetBox übertragen",
                         f"{count} Client(s) werden als Geräte angelegt bzw. aktualisiert. Hersteller, Gerätetypen "
                         "und Plattformen werden bei Bedarf automatisch erstellt.", width=560)
        self.result = None
        self.needs_default = len(assigned) < count
        form = QFormLayout()
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(10)
        self.site = SearchableComboBox("Standort wählen …")
        self.site.set_items(engine.sites, options.get("netbox_site"))
        self.tenant = SearchableComboBox("Mandant wählen …")
        self.tenant.set_items(list(engine.tenants), options.get("netbox_tenant"))
        if self.needs_default:
            form.addRow("Standort (übrige) *" if assigned else "Standort *", self.site)
            form.addRow("Standard-Mandant *" if assigned else "Mandant *", self.tenant)
        self.role = SearchableComboBox("Rolle wählen oder neuen Namen eingeben …")
        self.role.set_items(engine.roles)
        remembered = options.get("netbox_role") or "Client"
        if self.role.findText(remembered) >= 0:
            self.role.setCurrentIndex(self.role.findText(remembered))
        else:
            match = next((name for name, _id in engine.roles if name.casefold() in ROLE_HINTS), None)
            if match:
                self.role.setCurrentIndex(self.role.findText(match))
            else:
                self.role.setEditText(remembered)
        form.addRow("Geräterolle *", self.role)
        self.root.addLayout(form)
        self.tenant_sites = {}
        if assigned:
            names = sorted(set(assigned.values()), key=str.casefold)
            known = {name.casefold() for name, _id in engine.tenants}
            missing = [name for name in names if name.casefold() not in known]
            self.root.addWidget(Banner(
                f"{len(assigned)} von {count} Client(s) erhalten ihren Mandanten über die Mandanten-Zuordnung "
                f"({', '.join(names)})" + ("; der Standard-Mandant gilt für die übrigen." if self.needs_default else ".")
                + (f" In NetBox fehlt: {', '.join(missing)} – diese Clients werden übersprungen." if missing else ""),
                "warning" if missing else "info"))
            self._add_tenant_sites(engine, options.get("tenant_sites") or {}, assigned, known)
        self.interfaces = checkbox("Netzwerkkarten, MAC- und IP-Adressen übernehmen",
                                   options.get("sync_interfaces", True),
                                   tooltip="Legt fehlende Schnittstellen an und ordnet IP-Adressen zu (globale "
                                           "Tabelle, ohne VRF). Bereits anderweitig zugeordnete IPs bleiben "
                                           "unverändert.")
        self.update_existing = checkbox("Vorhandene Geräte aktualisieren (Modell, Plattform, Seriennummer)",
                                        options.get("update_existing", True))
        self.software = checkbox("Installierte Software in netbox-slm pflegen (nur Agent-Clients)",
                                 options.get("sync_software", False),
                                 tooltip="Legt für die vom NetBox Windows Agent gemeldete Software fehlende "
                                         "Hersteller, Softwareprodukte, Versionen und Installationen im Plugin "
                                         "netbox-slm an und entfernt automatisch angelegte Installationen, die "
                                         "nicht mehr gemeldet werden. Von Hand erfasste Installationen bleiben "
                                         "unverändert. Die Client-Software-Übersicht von netbox-utilities zeigt "
                                         "diese Daten an.")
        self.root.addWidget(self.interfaces)
        self.root.addWidget(self.update_existing)
        self.root.addWidget(self.software)
        self.root.addWidget(label("Zuordnung über den Gerätenamen (ohne Groß-/Kleinschreibung). Standort und Rolle "
                                  "vorhandener Geräte bleiben unverändert.", muted=True, wrap=True))
        self.root.addWidget(self.error_banner)
        buttons, _ok = form_dialog_buttons(self, "Änderungen berechnen")
        self.root.addWidget(buttons)

    def showEvent(self, event):
        # Wrapped labels make Qt underestimate the height, which would squeeze the fields.
        super().showEvent(event)
        self.root.invalidate()
        self.resize(self.width(), max(self.height(), self.root.totalHeightForWidth(self.width())))

    def _add_tenant_sites(self, engine, remembered, assigned, known):
        """One site field per tenant that the rules assign."""
        counts, titles = {}, {}
        for name in assigned.values():
            key = name.casefold()
            if key in known:
                counts[key] = counts.get(key, 0) + 1
                titles.setdefault(key, name)
        if not counts:
            return
        panel = QWidget()
        form = QFormLayout(panel)
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(10)
        for key in sorted(counts):
            field = SearchableComboBox("Standort wählen …")
            field.set_items(engine.sites, engine.suggest_site(titles[key], remembered.get(key)))
            form.addRow(f"{titles[key]} ({counts[key]}) *", field)
            self.tenant_sites[key] = field
        self.root.addWidget(label("Standort je Mandant", muted=True))
        if len(counts) > 6:
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setFrameShape(QFrame.NoFrame)
            area.setMinimumHeight(240)
            area.setWidget(panel)
            panel = area
        self.root.addWidget(panel)

    def accept(self):
        site = self.site.valid_data() if self.needs_default else None
        tenant_sites = {key: field.valid_data() for key, field in self.tenant_sites.items()}
        for key, field in self.tenant_sites.items():
            _mark_invalid(field, tenant_sites[key] is None)
        role_text = self.role.currentText().strip()
        role = self.role.valid_data()
        _mark_invalid(self.site, site is None)
        tenant = self.tenant.valid_data() if self.needs_default else None
        _mark_invalid(self.role, not role_text)
        _mark_invalid(self.tenant, tenant is None)
        if None in tenant_sites.values():
            self.show_error("Bitte für jeden Mandanten einen vorhandenen Standort auswählen.")
            return
        if site is None and self.needs_default:
            self.show_error("Bitte einen vorhandenen Standort auswählen.")
            return
        if not role_text:
            self.show_error("Bitte eine Geräterolle auswählen oder einen Namen für eine neue Rolle eingeben.")
            return
        if tenant is None and self.needs_default:
            self.show_error("Bitte einen Mandanten auswählen – alle Objekte in NetBox brauchen einen Mandanten.")
            return
        self.result = {
            "site_id": site, "role_id": role, "role_name": role_text,
            "tenant_id": tenant, "tenant_sites": tenant_sites,
            "interfaces": self.interfaces.isChecked(), "update_existing": self.update_existing.isChecked(),
            "software": self.software.isChecked(),
        }
        super().accept()


class ClientPreviewDialog(_Dialog):
    def __init__(self, parent, report, new_role=None):
        super().__init__(parent, "Änderungen prüfen",
                         "Diese Änderungen werden in NetBox vorgenommen. Es wurde noch nichts geschrieben.",
                         width=760)
        self.resize(860, 620)
        summary = QHBoxLayout()
        summary.setSpacing(8)
        items = [
            (f"{report['devices_created']} Geräte neu", "info"),
            (f"{report['devices_updated']} geändert", "info"),
            (f"{report['devices_unchanged']} unverändert", "neutral"),
            (f"{report['interfaces_created']} Schnittstellen", "info"),
            (f"{report['ips_created']} IP-Adressen", "info"),
        ]
        assets = report.get("assets_created", 0) + report.get("assets_updated", 0)
        if assets:
            items.append((f"{assets} Assets", "info"))
        software = report.get("software_installed", 0) + report.get("software_removed", 0)
        if software:
            items.append((f"{software} Software-Installationen", "info"))
        if report["errors"]:
            items.append((f"{len(report['errors'])} Probleme", "error"))
        for text, kind in items:
            summary.addWidget(Badge(text, kind))
        summary.addStretch(1)
        self.root.addLayout(summary)

        tree = QTreeWidget()
        tree.setHeaderHidden(True)
        tree.setUniformRowHeights(True)
        tree.setAlternatingRowColors(True)
        general = list(report["changes"])
        if new_role:
            general.insert(0, f"Geräterolle anlegen: {new_role}")
        if general or report["errors"]:
            top = QTreeWidgetItem([f"Allgemein — {len(general)} Objekt(e)"])
            top.setIcon(0, icon("database", theme.color("accent")))
            for error in report["errors"]:
                child = QTreeWidgetItem([error])
                child.setIcon(0, icon("warning", theme.color("danger")))
                top.addChild(child)
            for change in general:
                top.addChild(QTreeWidgetItem([change]))
            tree.addTopLevelItem(top)
            top.setExpanded(True)
        total = len(general)
        for name, changes in report["items"]:
            real = [change for change in changes if not change.startswith("Vorhanden –")]
            total += len(real)
            top = QTreeWidgetItem([f"{name} — {len(real)} Änderung(en)" if real else f"{name} — unverändert"])
            top.setIcon(0, icon("monitor", theme.color("accent" if real else "text_faint")))
            for change in changes:
                top.addChild(QTreeWidgetItem([change]))
            tree.addTopLevelItem(top)
        self.root.addWidget(tree, 1)
        if total == 0:
            self.root.addWidget(Banner("NetBox ist bereits auf dem aktuellen Stand – es gibt nichts zu übertragen.",
                                       "success"))
        buttons, ok = form_dialog_buttons(self, f"{total} Änderung(en) übernehmen")
        ok.setEnabled(total > 0)
        self.root.addWidget(buttons)
