# nginx_manager.py - manage the nginx configuration on the target host.
# pull: server nginx.conf -> nginx_default.conf (a plain copy of the file).
# push: nginx_default.conf -> server as a whole-file replacement, but only after
# nginx -t validates the new config (on failure the old config is restored and no
# reload happens).
# Profiles: nginx_default.conf is the default; nginx_restricted.conf is the
# overload-mitigation profile and can be applied with --yaml. A profile file is
# nginx.conf text, not yaml: the directives it holds are written to the server
# verbatim, so each profile must be a complete nginx.conf. Edit a profile by hand,
# or start from a pull and change the lines you want.
# The manager applies changes directly when --host matches the current hostname;
# otherwise it applies them through ssh.
# Usage:
#   python3 nginx_manager.py pull            # server -> nginx_default.conf (+ service status)
#   python3 nginx_manager.py show            # print what the server currently has
#   python3 nginx_manager.py push            # nginx_default.conf -> server + reload
#   python3 nginx_manager.py push --restart  # server + restart instead of reload
#   python3 nginx_manager.py push --yaml nginx_restricted.conf
#   python3 nginx_manager.py set worker_connections=2048   # edit one key then push
#   python3 nginx_manager.py enable-log-format # add $request_time access-log format
import argparse
import os
import re
import socket
import subprocess
import sys

DEFAULT_HOST = "egs"
CONF_PATH = "/etc/nginx/nginx.conf"
DEFAULT_PROFILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nginx_default.conf")
DEFAULT_ACCESS_LOG = "/var/log/nginx/access.log"
LOG_FORMAT_NAME = "request_time"
LOG_FORMAT = "'$time_iso8601 \"$request\" $status $body_bytes_sent $request_time'"
BLOCK_OPEN = re.compile(r"^\s*([a-z_]+)\s*\{")
DIRECTIVE = re.compile(r"^\s*([a-z_]+(?:_[a-z0-9_]+)*)\s+([^;{}]+);")


def _local_host_names():
    names = {"localhost", "127.0.0.1", "localhost.localdomain", "::1"}
    values = [os.environ.get("HOSTNAME", ""), socket.gethostname()]
    if hasattr(os, "uname"):
        values.append(os.uname().nodename)
    for value in values:
        if value:
            names.add(value.lower())
    return names


def is_local(host):
    """True when the manager is running on the same host it would normally SSH to."""
    host = str(host).strip().lower()
    if os.environ.get("MANAGER_LOCAL") == "1":
        return True
    return host in _local_host_names()


def ssh(cmd, host):
    """Run a command on the host and return stdout."""
    if is_local(host):
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, check=True).stdout
    return subprocess.run(["ssh", host, cmd], capture_output=True, text=True, check=True).stdout


def run(cmd, host):
    """Run a command on the host, returning (returncode, stdout, stderr)."""
    if is_local(host):
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    else:
        p = subprocess.run(["ssh", host, cmd], capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def nginx_up(host):
    """True if an nginx master process is currently running."""
    return bool(ssh("pgrep -x nginx || true", host).strip())


def parse_conf(text):
    """Extract uncommented single-line directives grouped by their block context
    (main, events, http, ...). Nested/server directives are captured under the
    block they appear in. First occurrence of a name inside a block wins."""
    directives = {}
    context = "main"
    stack = []
    for line in text.splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        block = BLOCK_OPEN.match(line)
        if block:
            stack.append(context)
            context = block.group(1)
            directives.setdefault(context, {})
            continue
        if line.strip() == "}":
            context = stack.pop() if stack else "main"
            continue
        m = DIRECTIVE.match(line)
        if m and not m.group(1).startswith("include"):
            name, value = m.group(1), m.group(2).strip()
            directives.setdefault(context, {}).setdefault(name, value)
    return directives


def pull(host, path, yaml_path):
    """Copy the server's nginx.conf verbatim into the local profile file."""
    text = ssh(f"cat {path}", host)
    with open(yaml_path, "w") as f:
        f.write(text)
    print(f"pulled {path} from {host} into {yaml_path} ({len(text)} bytes)")
    print(f"nginx is {'UP' if nginx_up(host) else 'DOWN'}")
    return text


def _block_open_line(lines, block):
    """Return the first line index where a top-level nginx block such as
    events/http opens, or -1 if it is not present."""
    pattern = re.compile(r"^\s*" + block + r"\s*\{")
    for i, line in enumerate(lines):
        if pattern.match(line):
            return i
    return -1


def _referenced_zone(value, is_req):
    """Extract the zone name referenced by limit_req or limit_conn."""
    if is_req:
        m = re.search(r"zone=([A-Za-z0-9_]+)", value)
        return m.group(1) if m else None
    parts = value.split()
    return parts[0] if parts else None


def _limit_zone_line(lines, zone_directive, zone_name):
    """Find a line defining a named limit zone, or -1 if it is not present."""
    pattern = re.compile(rf"\bzone={zone_name}:")
    for i, line in enumerate(lines):
        m = DIRECTIVE.match(line)
        if m and m.group(1) == zone_directive and pattern.search(m.group(2)):
            return i
    return -1


def _default_zone_value(zone_directive, zone_name):
    if zone_directive == "limit_req_zone":
        return f"$binary_remote_addr zone={zone_name}:16m rate=20r/s"
    return f"$binary_remote_addr zone={zone_name}:16m"


def apply_directives(text, directives, zones=None):
    """Replace existing directives and insert missing directives into the
    correct main/events/http context. Zone directives are inserted before the
    normal limit directives so nginx accepts limit_req/limit_conn."""
    remaining = dict(directives)
    if zones:
        for name, value in zones.items():
            remaining[name] = str(value)

    out, applied = [], {}
    for line in text.splitlines():
        stripped = line.strip()
        m = DIRECTIVE.match(line) if stripped and not stripped.startswith("#") else None
        if m and m.group(1) in remaining:
            name = m.group(1)
            indent = line[:len(line) - len(line.lstrip())]
            value = str(remaining.pop(name))
            out.append(f"{indent}{name} {value};")
            applied[name] = value
        else:
            out.append(line)

    missing = []
    first_block = next((i for i, line in enumerate(out) if BLOCK_OPEN.match(line)), -1)

    main_pending = []
    for name, value in list(remaining.items()):
        if context_for(name) == "main":
            value = str(value)
            main_pending.append(f"{name} {value};")
            applied[name] = value
            remaining.pop(name, None)

    if main_pending:
        if first_block == -1:
            out.extend(main_pending)
        else:
            out = out[:first_block] + main_pending + out[first_block:]

    inserts = {}
    for name, value in remaining.items():
        if name in applied:
            continue
        value = str(value)
        ctx = context_for(name)
        block_name = "events" if ctx == "events" else "http"
        idx = _block_open_line(out, block_name)
        if idx < 0:
            missing.append(name)
            continue

        if name in {"limit_req", "limit_conn"}:
            zone_directive = "limit_req_zone" if name == "limit_req" else "limit_conn_zone"
            zone_name = _referenced_zone(value, name == "limit_req")
            if zone_name:
                zone_idx = _limit_zone_line(out, zone_directive, zone_name)
                if zone_idx >= 0:
                    idx = zone_idx
                else:
                    explicit_zone = str(remaining.get(zone_directive, ""))
                    if not re.search(rf"zone={zone_name}:", explicit_zone):
                        indent_block = out[idx][:len(out[idx]) - len(out[idx].lstrip())] + "    "
                        zone_value = _default_zone_value(zone_directive, zone_name)
                        inserts.setdefault(idx, []).append((0, f"{indent_block}{zone_directive} {zone_value};"))
                        applied[zone_directive] = zone_value

        indent = out[idx][:len(out[idx]) - len(out[idx].lstrip())] + "    "
        priority = 0 if name.endswith("_zone") else 1
        inserts.setdefault(idx, []).append((priority, f"{indent}{name} {value};"))
        applied[name] = value

    result = []
    for i, line in enumerate(out):
        result.append(line)
        if i in inserts:
            for _, inserted_line in sorted(inserts[i], key=lambda item: item[0]):
                result.append(inserted_line)

    return "\n".join(result) + "\n", applied, missing


def context_for(name):
    """Which nginx block a directive belongs to when it is not yet present in
    the config (mirrors the legacy NginxManager)."""
    if name in {"user", "worker_processes", "worker_cpu_affinity", "pid", "error_log"}:
        return "main"
    if name in {"worker_connections"}:
        return "events"
    return "http"


def _write_and_apply(host, path, new_text, applied, missing, flat=None, changed=None,
                     restart=False):
    """Write nginx.conf (with backup), validate it, then reload or restart."""
    if missing:
        print(f"\033[31mWARNING: directives could not be added to {path}: {', '.join(missing)}\033[0m", file=sys.stderr)

    # A fixed name in /tmp fails when another user already created it: Ubuntu 26.04
    # sets fs.protected_regular=2, which blocks opening a foreign file in a
    # world-writable sticky directory. The uid and pid make the name unique.
    tmp = f"/tmp/nginx.conf.new.{os.getuid()}.{os.getpid()}"
    if is_local(host):
        with open(tmp, "w") as f:
            f.write(new_text)
    else:
        local = f"/tmp/nginx.conf.new.local.{os.getuid()}.{os.getpid()}"
        with open(local, "w") as f:
            f.write(new_text)
        subprocess.run(["scp", "-q", local, f"{host}:{tmp}"], check=True)
    ssh(f"sudo cp {path} {path}.bak && sudo cp {tmp} {path}", host)
    code, out, err = run("sudo nginx -t", host)
    if code != 0:
        ssh(f"sudo cp {path}.bak {path}", host)
        print(f"\033[31mERROR: nginx config test failed, config restored to previous values:\n{(err or out).strip()}\033[0m", file=sys.stderr)
        sys.exit(1)

    print((out or "").strip() or "config test passed")
    if changed:
        print(f"applied {len(applied)} directive(s), including {len(changed)} changed/added value(s):")
        for k, v in changed.items():
            print(f"  {k}: {flat.get(k, '<missing>')} -> {v}")

    action = "restart" if restart else "reload"
    code, out, err = run(f"sudo service nginx {action}", host)
    if code != 0 or not nginx_up(host):
        print(f"\033[31mERROR: nginx {action} failed: {(err or out).strip()}\033[0m", file=sys.stderr)
        sys.exit(1)
    print(f"nginx {'restarted' if restart else 'reloaded'}")


def set_directives(yaml_path, changes):
    """Edit key=value pairs in the local profile file.

    The value of an existing directive line is replaced in place. A directive that
    is not in the file is reported rather than guessed at, since the file is a
    whole nginx.conf and the block a directive belongs to matters.
    """
    with open(yaml_path) as f:
        lines = f.read().splitlines()

    done, missing = [], []
    for name, value in changes.items():
        pattern = re.compile(rf"^(\s*){name}\s+([^;{{]*);")
        for i, line in enumerate(lines):
            m = pattern.match(line)
            if m:
                lines[i] = f"{m.group(1)}{name} {value};"
                done.append(f"{name}={value}")
                break
        else:
            missing.append(name)

    with open(yaml_path, "w") as f:
        f.write("\n".join(lines) + "\n")

    if done:
        print(f"edited {yaml_path}: " + ", ".join(done))
    if missing:
        print(f"not in {yaml_path}: {', '.join(missing)} (add them by hand where "
            "they belong, then push)")


def push(host, path, yaml_path, restart=False):
    """Replace nginx.conf with the local profile file (with a backup), validate
    with nginx -t, then reload or restart only if the test passes."""
    with open(yaml_path) as f:
        new_text = f.read()
    current_text = ssh(f"cat {path}", host)
    if new_text.rstrip() == current_text.rstrip():
        print("nothing to apply: server config already matches the profile")
        return
    _write_and_apply(host, path, new_text, {}, [], restart=restart)


def enable_log_format(host, path):
    """Enable nginx access-log formatting with $request_time in the http block."""
    current_text = ssh(f"cat {path}", host)
    current = parse_conf(current_text)
    flat = {k: v for vals in current.values() for k, v in vals.items()}
    access_log = flat.get("access_log", DEFAULT_ACCESS_LOG).split()[0]

    directives = {
        "log_format": f"{LOG_FORMAT_NAME} {LOG_FORMAT}",
        "access_log": f"{access_log} {LOG_FORMAT_NAME}",
    }
    changed = {k: v for k, v in directives.items() if flat.get(k) != v}
    if not changed:
        print("nginx access-log request_time format is already enabled")
        return

    new_text, applied, missing = apply_directives(current_text, directives)
    _write_and_apply(host, path, new_text, applied, missing, flat, changed)


def main():
    ap = argparse.ArgumentParser(description="Manage the nginx configuration.")
    ap.add_argument("action", choices=["pull", "push", "show", "set", "enable-log-format"])
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--path", default=CONF_PATH)
    ap.add_argument("--yaml", default=DEFAULT_PROFILE)
    ap.add_argument("--restart", action="store_true",
                    help="restart nginx for push instead of reloading")
    ap.add_argument("kv", nargs="*", help="key=value pairs for 'set' (e.g. worker_connections=2048)")
    a = ap.parse_args()

    if a.action == "show":
        directives = parse_conf(ssh(f"cat {a.path}", a.host))
        print(f"nginx is {'UP' if nginx_up(a.host) else 'DOWN'}")
        for ctx, vals in directives.items():
            print(f"[{ctx}]")
            for k, v in vals.items():
                print(f"  {k:28} = {v}")
    elif a.action == "pull":
        pull(a.host, a.path, a.yaml)
    elif a.action == "push":
        push(a.host, a.path, a.yaml, restart=a.restart)
    elif a.action == "enable-log-format":
        enable_log_format(a.host, a.path)
    else:  # set
        if not a.kv:
            sys.exit("set requires key=value pairs")
        changes = {k: str(v) for k, v in (p.split("=", 1) for p in a.kv)}
        set_directives(a.yaml, changes)
        push(a.host, a.path, a.yaml)


if __name__ == "__main__":
    main()
