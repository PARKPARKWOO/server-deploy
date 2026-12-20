#!/usr/bin/env python3
"""Reconcile one two-node Swarm application stack. Read-only unless --apply."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

APPS = ("eureka", "mirror-view-backend", "forest", "storage")
PIN = "node.role == worker"
RESCUE = "node.role == manager"
DOWN = 45
READY = 300
MAX_GAP = 50
SETTLE = 45
TIMEOUT = 480
RETRY = 900
MIN_FREE = 1280
STATE = Path("/run/swarm-app-placement")
BUSY = {"updating", "rollback_started", "rollback_paused", "paused"}
KEYS = {name: "app_home_" + name.replace("-", "_") for name in APPS}


def selector(name):
    return "node.labels." + KEYS[name] + " == eligible"


def check(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def reset_sample(history):
    for key in ("phase", "since", "seen", "healthy", "task", "healthy_since", "blocked"):
        history.pop(key, None)


def secondary_action(view, action, name):
    if view["free"] < MIN_FREE:
        return ("low-memory", name)
    return (action, name)


def recovery_target(apps, history, now):
    """Leave a stalled service eligible on both nodes. Do not bypass discovery."""
    blocked = history.setdefault("blocked", {})
    for name in APPS:
        app = apps[name]
        if not app["backup"]:
            blocked.pop(name, None)
            continue
        if app["on_manager"] or (app["on_worker"] and app["healthy"]):
            blocked.pop(name, None)
            return name
        waiting = blocked.setdefault(name, {"since": now})
        if now - waiting["since"] < TIMEOUT:
            return name
        if now >= waiting.get("warn_at", 0):
            print("waiting for a healthy task", name, file=sys.stderr)
            waiting["warn_at"] = now + RETRY
        if name == "eureka":
            return name
    return None


def decision(view, history, now):
    """At most one mutation per observation. Physical labels survive a restart."""
    phase = view["phase"]
    apps = view["apps"]
    if phase not in ("ready", "down"):
        reset_sample(history)
        return None
    if (history.get("phase") != phase or
            not 0 <= now - history.get("seen", -1000) <= MAX_GAP):
        reset_sample(history)
        history.update(phase=phase, since=now)
    history["seen"] = now
    elapsed = now - history["since"]
    pinned = [name for name in APPS if apps[name]["pinned"]]
    rescued = [name for name in APPS if apps[name].get("rescue")]
    if phase == "down":
        if elapsed < DOWN:
            return None
        # A may have failed between committing a move and releasing its pin.
        for name in rescued:
            if not apps[name]["backup"]:
                return secondary_action(view, "enable", name)
        for name in pinned:
            if not apps[name]["backup"]:
                return secondary_action(view, "enable", name)
            return secondary_action(view, "unpin", name)
        for name in APPS:
            if not apps[name]["backup"]:
                return secondary_action(view, "enable", name)
        return None

    if elapsed < READY:
        return None
    check(len(pinned + rescued) <= 1, "more than one handoff in progress")
    if rescued:
        name = rescued[0]
        app = apps[name]
        if not app["backup"]:
            return secondary_action(view, "enable", name)
        if app["on_manager"] and app["status"] not in BUSY:
            history["retry_at"] = now + RETRY
            return ("release", name)
        return None
    active = history.get("moving")
    if active and active not in pinned:
        # Deployment or automatic rollback removed the temporary pin.
        if apps[active]["backup"] and not apps[active]["on_worker"]:
            history["retry_at"] = now + RETRY
        history.pop("moving", None)
    name = pinned[0] if pinned else recovery_target(apps, history, now)
    if not name:
        if not any(app["backup"] for app in apps.values()):
            history.pop("retry_at", None)
        history.pop("task", None)
        return None
    app = apps[name]
    if app["pinned"] and not app["backup"]:
        # Final cleanup after the secondary label was removed.
        if app["on_worker"] and app["status"] not in BUSY and app["healthy"]:
            return ("unpin", name)
        return secondary_action(view, "enable", name)
    if app["pinned"]:
        if history.get("moving") != name:
            history.update(moving=name, started=now)
        if now - history.get("started", now) >= TIMEOUT and not app["healthy"]:
            if app["status"] in ("rollback_started", "rollback_paused"):
                return None
            if view["free"] < MIN_FREE:
                return ("low-memory", name)
            history["retry_at"] = now + RETRY
            return ("rescue", name)
    if now < history.get("retry_at", 0) or any(
            app["status"] in BUSY for app in apps.values()):
        history.pop("task", None)
        return None
    if not view["dependencies"]:
        history.pop("task", None)
        return None
    # Never remove eligibility under a running manager task.
    if not app["on_worker"]:
        history.pop("task", None)
        if not app["pinned"] and app["on_manager"]:
            history.update(moving=name, started=now)
            return ("pin", name)
        return None
    if not app["healthy"]:
        history.pop("task", None)
        return None
    if history.get("task") != app["task"] or history.get("healthy") != name:
        history.update(healthy=name, task=app["task"], healthy_since=now)
        return None
    if now - history["healthy_since"] < SETTLE:
        return None
    return ("disable", name)


def docker(*args, timeout=12):
    proc = subprocess.run(["docker", *args], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    check(proc.returncode == 0, "Docker command failed: " + " ".join(args[:2]))
    return proc.stdout.decode().strip()


def objects(command, fmt, *names):
    raw = docker(*command, "--format", fmt, *names)
    return [json.loads(line) for line in raw.splitlines()]


def cluster():
    local = docker("info", "--format", "{{.Swarm.NodeID}}")
    nodes = docker("node", "ls", "-q").splitlines()
    check(len(nodes) == 2, "expected exactly two nodes")
    fmt = ('[{{json .ID}},{{json .Spec.Role}},{{json .Spec.Availability}},'
           '{{json .Status.State}},{{json .Spec.Labels}},{{if .ManagerStatus}}{{json .ManagerStatus}}{{else}}null{{end}}]')
    rows = objects(["node", "inspect"], fmt, *nodes)
    b, = [r for r in rows if r[0] == local and r[1] == "manager"]
    a, = [r for r in rows if r[1] == "worker"]
    check(b[5] and b[5]["Leader"] and b[3] == "ready", "expected local leader")
    for label in KEYS.values():
        check((a[4] or {}).get(label) == "eligible", "primary eligibility missing")
        check((b[4] or {}).get(label) in (None, "eligible"), "secondary label conflict")
    phase = a[3] if a[2] == b[2] == "active" else "maintenance"
    return a[0], local, b[4] or {}, phase


def services():
    entries = set(docker("service", "ls", "--format", "{{.Name}}").splitlines())
    prefixes = {s[:-7] for s in entries if re.fullmatch(r"[\w.-]+_eureka", s)}
    matches = [ns for ns in prefixes if all(
        ns + "_" + name in entries for name in (*APPS, "gateway"))]
    check(len(matches) == 1, "expected one matching application stack")
    prefix = matches[0] + "_"
    fmt = ('[{{json .Spec.Name}},{{json .Version.Index}},'
           '{{json .Spec.TaskTemplate.Placement.Constraints}},'
           '{{json .Spec.Mode.Replicated.Replicas}},'
           '{{if .UpdateStatus}}{{json .UpdateStatus.State}}{{else}}"idle"{{end}},'
           '{{if .Spec.TaskTemplate.ContainerSpec.Mounts}}{{json .Spec.TaskTemplate.ContainerSpec.Mounts}}{{else}}null{{end}},{{json .ID}}]')
    rows = objects(["service", "inspect"], fmt, *(prefix + n for n in APPS))
    table = {}
    for full, version, rules, replicas, status, mounts, service_id in rows:
        name = full.removeprefix(prefix)
        check(name in APPS and not mounts and replicas == 1, "out-of-scope service")
        check(sorted(rules or []) in ([selector(name)], sorted([selector(name), PIN]),
                                      sorted([selector(name), RESCUE])),
              "unexpected placement constraints")
        table[name] = dict(full=full, version=version, pinned=PIN in rules,
                           status=status, service_id=service_id, rescue=RESCUE in rules)
    check(len(table) == len(APPS), "incomplete service set")
    return prefix, table


def tasks(name):
    ids = docker("service", "ps", "--filter", "desired-state=running",
                 "--no-trunc", "-q", name).splitlines()
    if not ids:
        return []
    fmt = ('[{{json .ID}},{{json .NodeID}},{{json .Status.State}},'
           '{{json .NetworksAttachments}}]')
    return objects(["inspect", "--type", "task"], fmt, *ids)


def assigned(rows, node):
    return len(rows) == 1 and rows[0][1:3] == [node, "running"]


def gateway_get(prefix, resource):
    ids = docker("ps", "-q", "--filter",
                 "label=com.docker.swarm.service.name=" + prefix + "gateway").splitlines()
    if len(ids) != 1:
        return None
    try:
        return json.loads(docker("exec", ids[0], "curl", "-q", "--noproxy", "*",
                                  "-fsS", "--max-time", "4", "-H", "Accept: application/json", resource))
    except (ValueError, RuntimeError, subprocess.TimeoutExpired):
        return None


def ready_on_worker(prefix, name, row):
    # Check the task address, not a VIP which might reach an older instance.
    addresses = {addr.split("/")[0] for net in row[3] or []
                 for addr in net.get("Addresses", [])}
    if name == "eureka":
        # The new registry can be empty for several heartbeat intervals.
        for address in sorted(addresses):
            if not re.fullmatch(r"[0-9.]+", address):
                continue
            result = gateway_get(prefix, "http://" + address + ":8761/eureka/apps")
            apps = (result or {}).get("applications", {}).get("application", [])
            # A missing database may prevent other apps from registering.
            # A live registration proves discovery without requiring all clients.
            if any(i["status"] == "UP" for a in apps for i in a["instance"]):
                return True
        return False
    registered = gateway_get(prefix, "http://eureka:8761/eureka/apps")
    if not registered:
        return False
    apps = registered.get("applications", {}).get("application", [])
    suffix = name.removesuffix("-backend")
    up = [i for a in apps if a["name"].lower().endswith("-" + suffix)
          for i in a["instance"] if i["status"] == "UP"]
    if len(up) != 1 or up[0].get("ipAddr") not in addresses:
        return False
    address = up[0]["ipAddr"]
    if not re.fullmatch(r"[0-9.]+", address):
        return False
    data = gateway_get(prefix, "http://" + address + ":8080/actuator/health")
    return bool(data and data.get("status") == "UP")


def dependencies(worker):
    entries = docker("service", "ls", "--format", "{{.Name}}").splitlines()
    for suffix in ("_mysql-master", "_mongodb"):
        names = [s for s in entries if s.endswith(suffix)]
        if len(names) != 1 or not assigned(tasks(names[0]), worker):
            return False
    return True


def observe(probe_all=False):
    worker, manager, labels, phase = cluster()
    prefix, apps = services()
    free = int(next(line.split()[1] for line in Path("/proc/meminfo").read_text()
                    .splitlines() if line.startswith("MemAvailable:"))) // 1024
    for name, app in apps.items():
        app["backup"] = KEYS[name] in labels
    needs_health = phase == "ready" and (probe_all or any(
        v["backup"] or v["pinned"] or v["rescue"] for v in apps.values()))
    if needs_health:
        for name, app in apps.items():
            rows = tasks(app["service_id"])
            on_worker = assigned(rows, worker)
            app.update(on_worker=on_worker, on_manager=assigned(rows, manager),
                       task=rows[0][0] if on_worker else None,
                       healthy=on_worker and (probe_all or app["backup"] or app["pinned"])
                       and ready_on_worker(prefix, name, rows[0]))
    return dict(worker=worker, manager=manager, phase=phase, apps=apps, free=free,
                dependencies=needs_health and dependencies(worker))


def execute(action, view):
    verb, name = action
    if verb == "low-memory":
        raise RuntimeError("secondary free memory below threshold")
    # Re-read immediately before touching the manager or the service.
    worker, manager, labels, phase = cluster()
    check((worker, manager, phase) == (view["worker"], view["manager"], view["phase"]),
          "cluster changed")
    _, current = services()
    app = current[name]
    check(all(current[k]["version"] == view["apps"][k]["version"]
              and (KEYS[k] in labels) == view["apps"][k]["backup"] for k in APPS),
          "deployment or label changed")
    if verb == "enable":
        docker("node", "update", "--label-add", KEYS[name] + "=eligible", manager)
    elif verb == "disable":
        row = tasks(app["service_id"])
        check(phase == "ready" and assigned(row, worker)
              and row[0][0] == view["apps"][name]["task"], "worker changed")
        docker("node", "update", "--label-rm", KEYS[name], manager)
    elif verb in ("pin", "unpin", "rescue", "release"):
        if verb == "pin":
            check(phase == "ready" and KEYS[name] in labels and
                  assigned(tasks(app["service_id"]), manager), "not on secondary")
        if verb in ("rescue", "release"):
            check(phase == "ready" and KEYS[name] in labels, "no recovery target")
        changes = {
            "pin": ["--constraint-add", PIN],
            "unpin": ["--constraint-rm", PIN],
            "rescue": ["--constraint-rm", PIN, "--constraint-add", RESCUE],
            "release": ["--constraint-rm", RESCUE],
        }
        docker("service", "update", "--detach=true", "--no-resolve-image",
               *changes[verb], app["service_id"], timeout=25)
    else:
        raise RuntimeError("unknown action")
    if verb in ("pin", "unpin", "rescue", "release"):
        changed = services()[1][name]
        check(changed["pinned"] == (verb == "pin") and
              changed["rescue"] == (verb == "rescue"), "pin not committed")
    else:
        check((KEYS[name] in cluster()[2]) == (verb == "enable"), "label not committed")
    print(verb, name)


def tick():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = STATE / "state.json"
        history = json.loads(path.read_text()) if path.exists() else {}
        try:
            view = observe()
            action = decision(view, history, time.monotonic())
            if action:
                execute(action, view)
        except Exception:
            reset_sample(history)
            raise
        finally:
            staging = path.with_suffix(".tmp")
            staging.write_text(json.dumps(history))
            os.replace(staging, path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        if args.apply:
            tick()
        else:
            data = observe(probe_all=True)
            print(data["phase"], "dependencies running", data["dependencies"])
            for key, info in data["apps"].items():
                print(key, {k: info.get(k) for k in
                            ("status", "pinned", "rescue", "backup", "on_worker", "healthy")})
    except Exception as exc:
        print(str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
              file=sys.stderr)
        sys.exit(1)
