"""Background collection of NetBox Windows Agent inventories.

A range scan only reaches clients that are switched on at that moment. The
collector repeats the scan (e.g. every 10 minutes from a Windows scheduled task
on a server) and keeps every client that ever answered in a per-profile
inventory file, so clients can be reviewed and exported later even while they
are offline.

Inventory file (``<config>/agent-inventory/<profile>.json``)::

    {"profile": "...", "updated": ts, "runs": [{...}],
     "clients": {"<id>": {<client row>, "first_seen": ts, "last_seen": ts, "new_found": bool}}}

``new_found`` stays set until the client was exported or transferred to NetBox.

Command line (no GUI): ``NetBoxSynchronizer.exe --collect --profile NAME [--interval MINUTES]``.
"""

import argparse
import json
import logging
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from netbox_sync.core import agent_client
from netbox_sync.core.clients import ClientScanError, expand_targets, new_row, scan_clients
from netbox_sync.core.config import config_dir, log_dir

TASK_FOLDER = "\\"
MAX_RUNS = 50
DEFAULT_INTERVAL = 10
LOCK_STALE_SECONDS = 3600

log = logging.getLogger("netbox_sync.collector")


# --------------------------------------------------------------------------
# Inventory file
# --------------------------------------------------------------------------

def _safe(name):
    return "".join(char if char.isalnum() or char in "-_" else "_" for char in name) or "profil"


def inventory_path(profile_name, base=None):
    return Path(base or config_dir()) / "agent-inventory" / f"{_safe(profile_name)}.json"


def empty_inventory(profile_name=""):
    return {"profile": profile_name, "updated": None, "runs": [], "clients": {}}


def load_inventory(path):
    path = Path(path)
    if not path.exists():
        return empty_inventory()
    try:
        with path.open("r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError) as error:
        log.warning("Agent-Inventar %s nicht lesbar: %s", path, error)
        return empty_inventory()
    if not isinstance(data, dict) or not isinstance(data.get("clients"), dict):
        return empty_inventory()
    data.setdefault("runs", [])
    return data


def save_inventory(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    with temp_path.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=1, ensure_ascii=False)
    temp_path.replace(path)


def merge(inventory, scanned, now=None):
    """Add successfully read rows to the inventory. Returns the names of clients seen for the first time."""
    now = now or time.time()
    clients = inventory["clients"]
    found = []
    for row in scanned:
        if row.get("status") != "ok":
            continue
        previous = clients.get(row["id"])
        item = dict(row)
        if previous is None:
            item.update(first_seen=now, new_found=True)
            found.append(item["name"])
        else:
            item.update(first_seen=previous.get("first_seen") or now, new_found=bool(previous.get("new_found")))
        item["last_seen"] = now
        clients[row["id"]] = item
    inventory["updated"] = now
    return found


def rows(inventory):
    """Inventory clients as table rows, sorted by name."""
    return sorted((dict(item) for item in inventory["clients"].values()),
                  key=lambda item: item["name"].casefold())


def mark_done(path, ids):
    """Clear ``new_found`` after the clients were exported or transferred."""
    ids = set(ids)
    data = load_inventory(path)
    changed = False
    for key in ids & set(data["clients"]):
        if data["clients"][key].get("new_found"):
            data["clients"][key]["new_found"] = False
            changed = True
    if changed:
        save_inventory(path, data)
    return changed


def remove(path, ids):
    data = load_inventory(path)
    for key in ids:
        data["clients"].pop(key, None)
    save_inventory(path, data)


# --------------------------------------------------------------------------
# Collection
# --------------------------------------------------------------------------

class CollectError(RuntimeError):
    pass


def collect(profile, parallel=32, path=None, log_fn=None, cancelled=lambda: False, query=None, now=None):
    """Scan the agent targets of a profile once and merge the result into its inventory file.

    Returns the run summary dict.
    """
    log_fn = log_fn or (lambda text, *_args: log.info("%s", text))
    options = profile.get("clients") or {}
    key = profile.get("agent_key", "")
    if not key:
        raise CollectError(f"Profil „{profile['name']}“ hat keinen Agent-Schlüssel.")
    try:
        hosts = expand_targets(options.get("agent_targets", ""))
    except ClientScanError as error:
        raise CollectError(str(error)) from error
    if not hosts:
        raise CollectError(f"Profil „{profile['name']}“ hat keine Agent-Ziele (IP-Bereiche).")
    port = int(options.get("agent_port") or agent_client.DEFAULT_PORT)
    started = now or time.time()
    results = scan_clients([new_row(host) for host in hosts], parallel=parallel, log=log_fn, cancelled=cancelled,
                           query=query or (lambda host: agent_client.query(host, key, port)), port=port,
                           service="Agent")
    path = path or inventory_path(profile["name"])
    data = load_inventory(path)
    data["profile"] = profile["name"]
    found = merge(data, results, started)
    errors = [f"{row['host']}: {row['message']}" for row in results if row["status"] == "error"]
    summary = {
        "time": started,
        "duration": round(time.time() - started, 1),
        "targets": len(hosts),
        "ok": sum(1 for row in results if row["status"] == "ok"),
        "errors": len(errors),
        "new": found,
        "total": len(data["clients"]),
    }
    data["runs"] = (data.get("runs") or [])[-(MAX_RUNS - 1):] + [summary]
    save_inventory(path, data)
    log_fn(f"Agent-Sammlung: {summary['ok']} Client(s) erreicht, {len(found)} neu, {summary['total']} im Inventar"
           + (f", {len(errors)} Fehler" if errors else ""))
    for name in found:
        log_fn(f"Neuer Client gefunden: {name}")
    for text in errors[:20]:
        log_fn(f"Fehler: {text}", "warning")
    return summary


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def _setup_logging():
    root = logging.getLogger("netbox_sync")
    root.setLevel(logging.INFO)
    root.propagate = False
    formatter = logging.Formatter("%(asctime)s %(levelname)-8s %(message)s")
    try:
        folder = log_dir()
        folder.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(folder / "agent-collector.log", maxBytes=2_000_000, backupCount=3,
                                      encoding="utf-8")
        handler.setFormatter(formatter)
        root.addHandler(handler)
    except OSError:
        pass
    if sys.stderr is not None:  # windowed PyInstaller builds have no console
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(formatter)
        root.addHandler(stream)


def _log(text, level="info"):
    log.log(logging.WARNING if level in ("warning", "error") else logging.INFO, "%s", text)


class _RunLock:
    """Skip a run while another collector for the same profile is still busy."""

    def __init__(self, path):
        self.path = Path(str(path) + ".lock")
        self.owned = False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and time.time() - self.path.stat().st_mtime > LOCK_STALE_SECONDS:
            self.path.unlink(missing_ok=True)
        try:
            self.path.open("x").close()
            self.owned = True
        except FileExistsError:
            pass
        return self.owned

    def __exit__(self, *_exc):
        if self.owned:
            self.path.unlink(missing_ok=True)
        return False


def run_cli(argv):
    parser = argparse.ArgumentParser(prog="NetBoxSynchronizer --collect",
                                     description="NetBox-Agent-Inventar im Hintergrund sammeln")
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--profile", required=True, help="Kundenprofil")
    parser.add_argument("--interval", type=int, default=0,
                        help="Minuten zwischen zwei Durchläufen; 0 = einmal sammeln und beenden (Aufgabenplanung)")
    parser.add_argument("--parallel", type=int, default=32)
    args = parser.parse_args(argv)
    _setup_logging()

    from netbox_sync.core.config import ProfileStore

    while True:
        try:
            profiles, _active, _settings = ProfileStore().load()
            profile = profiles.get(args.profile)
            if profile is None:
                raise CollectError(f"Profil „{args.profile}“ nicht gefunden "
                                   f"(vorhanden: {', '.join(sorted(profiles)) or 'keine'}).")
            path = inventory_path(profile["name"])
            with _RunLock(path) as owned:
                if owned:
                    collect(profile, max(1, args.parallel), path, _log)
                else:
                    log.info("Vorheriger Durchlauf läuft noch – übersprungen.")
            code = 0
        except CollectError as error:
            log.error("%s", error)
            code = 2
        except Exception:  # noqa: BLE001 - keep the service loop alive
            log.exception("Agent-Sammlung fehlgeschlagen")
            code = 1
        if args.interval <= 0:
            return code
        time.sleep(args.interval * 60)


# --------------------------------------------------------------------------
# Windows scheduled task (Task Scheduler COM API, no helper process)
# --------------------------------------------------------------------------

def task_name(profile_name):
    return f"NetBox Synchronizer – Agent-Sammlung ({_safe(profile_name)})"


def launch_command():
    """``(program, arguments prefix)`` that starts this application."""
    if getattr(sys, "frozen", False):
        return sys.executable, ""
    main_script = Path(__file__).resolve().parents[2] / "main.py"
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return str(pythonw if pythonw.exists() else sys.executable), f'"{main_script}" '


def _scheduler():
    import win32com.client

    service = win32com.client.Dispatch("Schedule.Service")
    service.Connect()
    return service, service.GetFolder(TASK_FOLDER)


def task_status(profile_name):
    """``None`` when no task exists, otherwise a dict with state, interval and last/next run."""
    if sys.platform != "win32":
        return None
    try:
        _service, folder = _scheduler()
        task = folder.GetTask(task_name(profile_name))
    except Exception:  # noqa: BLE001 - task missing (pywintypes.com_error)
        return None
    interval = ""
    try:
        interval = task.Definition.Triggers.Item(1).Repetition.Interval
    except Exception:  # noqa: BLE001
        pass
    minutes = 0
    if interval.startswith("PT"):
        value = interval[2:]
        hours = int(value.split("H")[0]) if "H" in value else 0
        rest = value.split("H")[-1]
        minutes = hours * 60 + (int(rest.rstrip("M")) if rest.endswith("M") else 0)
    return {"enabled": bool(task.Enabled), "state": int(task.State), "interval": minutes,
            "user": task.Definition.Principal.UserId or "", "last_result": int(task.LastTaskResult)}


def install_task(profile_name, interval_minutes, username, password):
    """Create or replace the scheduled task; runs whether the user is signed in or not."""
    service, folder = _scheduler()
    definition = service.NewTask(0)
    definition.RegistrationInfo.Description = (
        f"Sammelt alle {interval_minutes} Minuten das Inventar der NetBox Windows Agents für das Profil "
        f"„{profile_name}“. Ergebnis: Windows-Clients → Gesammelte Clients im NetBox Synchronizer.")
    settings = definition.Settings
    settings.Enabled = True
    settings.StartWhenAvailable = True
    settings.DisallowStartIfOnBatteries = False
    settings.StopIfGoingOnBatteries = False
    settings.MultipleInstances = 2          # TASK_INSTANCES_IGNORE_NEW
    settings.ExecutionTimeLimit = "PT1H"
    trigger = definition.Triggers.Create(1)  # TASK_TRIGGER_TIME
    trigger.StartBoundary = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + 60))
    trigger.Repetition.Interval = f"PT{int(interval_minutes)}M"
    trigger.Enabled = True
    action = definition.Actions.Create(0)    # TASK_ACTION_EXEC
    program, prefix = launch_command()
    action.Path = program
    action.Arguments = f'{prefix}--collect --profile "{profile_name}"'
    action.WorkingDirectory = str(Path(program).parent)
    definition.Principal.RunLevel = 0        # least privilege
    folder.RegisterTaskDefinition(task_name(profile_name), definition, 6,  # TASK_CREATE_OR_UPDATE
                                  username, password, 1)                   # TASK_LOGON_PASSWORD


def remove_task(profile_name):
    _service, folder = _scheduler()
    folder.DeleteTask(task_name(profile_name), 0)


def run_task_now(profile_name):
    _service, folder = _scheduler()
    folder.GetTask(task_name(profile_name)).Run(None)
