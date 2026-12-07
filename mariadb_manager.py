# mariadb_manager.py - manage the MariaDB server config on the target host.
# Pulls the current [mysqld] values into mariadb_manager.yaml, or applies the
# yaml back to the server and restarts mariadb (the restart itself is the
# config test: on startup failure the backup is restored).
# Usage:
#   python3 mariadb_manager.py pull                       # server -> mariadb_manager.yaml (+ status)
#   python3 mariadb_manager.py show                       # print current server values
#   python3 mariadb_manager.py size                       # per-database data+index size
#   python3 mariadb_manager.py push                       # mariadb_manager.yaml -> server + restart
#   python3 mariadb_manager.py set innodb_buffer_pool_size=268435456   # edit a key then push
import argparse
import os
import subprocess
import sys
import time
import yaml

DEFAULT_HOST = "egs"
CONF_PATH = "/etc/mysql/mariadb.conf.d/50-server.cnf"
YAML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mariadb_manager.yaml")


def ssh(cmd, host):
    """Run a command on the host and return stdout."""
    return subprocess.run(["ssh", host, cmd], capture_output=True, text=True, check=True).stdout


def run(cmd, host):
    """Run a command on the host, returning (returncode, stdout, stderr)."""
    p = subprocess.run(["ssh", host, cmd], capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


SERVER_SECTIONS = ("mysqld", "mariadbd")  # 11.8+ uses [mariadbd]; older use [mysqld]


def parse_conf(text, sections=SERVER_SECTIONS):
    """Extract 'key = value' pairs from the server sections (comments skipped)."""
    cfg = {}
    current = None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("["):
            current = line.strip("[]").strip()
            continue
        if current in sections and "=" in line:
            key, val = line.split("=", 1)
            cfg[key.strip()] = val.strip()
    return cfg


def apply_values(text, values):
    """Rewrite existing 'key = value' lines inside the server section with new
    values, preserving comments and other sections; keys not present in the
    file are appended at the end of the first server section found."""
    out = []
    remaining = dict(values)
    in_section = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            if in_section and remaining:
                for key, val in remaining.items():
                    out.append(f"{key} = {val}")
                remaining = {}
            in_section = stripped.strip("[]").strip() in SERVER_SECTIONS
            out.append(line)
            continue
        if in_section and "=" in stripped and not stripped.startswith("#") and not stripped.startswith(";"):
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                out.append(f"{key} = {remaining.pop(key)}")
                continue
        out.append(line)
    if remaining:
        for key, val in remaining.items():
            out.append(f"{key} = {val}")
    return "\n".join(out) + "\n"


def mariadb_up(host):
    """True if the mariadb server process is running."""
    return bool(ssh("pgrep -x mariadbd || pgrep -x mysqld || true", host).strip())


def pull(host, path, yaml_path):
    cfg = parse_conf(ssh(f"cat {path}", host))
    with open(yaml_path, "w") as f:
        yaml.dump({"host": host, "conf_path": path, "values": cfg}, f, default_flow_style=False, sort_keys=False)
    print(f"pulled {len(cfg)} values from {host}:{path} into {yaml_path}")
    print(f"mariadb is {'UP' if mariadb_up(host) else 'DOWN'}")
    return cfg


def push(host, path, yaml_path):
    """Apply the yaml values to the server's [mysqld] config (with a backup)
    and restart mariadb. Restart only happens when something changed."""
    with open(yaml_path) as f:
        data = yaml.safe_load(f)
    values = data["values"]
    current_text = ssh(f"cat {path}", host)
    current = parse_conf(current_text)
    changed = {k: v for k, v in values.items() if current.get(k) != v}
    if not changed:
        print("nothing to apply: server config already matches the yaml")
        return
    new_text = apply_values(current_text, values)
    # Unique name: Ubuntu 26.04 sets fs.protected_regular=2, so a fixed /tmp name
    # fails when another user created it earlier.
    tmp = f"/tmp/mariadb.conf.new.{os.getuid()}.{os.getpid()}"
    local = f"/tmp/mariadb.conf.new.local.{os.getuid()}.{os.getpid()}"
    with open(local, "w") as f:
        f.write(new_text)
    subprocess.run(["scp", "-q", local, f"{host}:{tmp}"], check=True)
    ssh(f"sudo cp {path} {path}.bak && sudo cp {tmp} {path}", host)
    # MariaDB has no --validate-config; the only reliable test is an actual
    # restart. If the server fails to come up, restore the backup and abort.
    ssh("sudo service mariadb stop", host)
    for _ in range(5):
        if not mariadb_up(host):
            break
        time.sleep(1)
    ssh("sudo service mariadb start", host)
    started = False
    for _ in range(10):
        if mariadb_up(host):
            started = True
            break
        time.sleep(1)
    if not started:
        err = ssh("sudo tail -20 /var/log/mysql/error.log", host)
        ssh(f"sudo cp {path}.bak {path}", host)
        ssh("sudo service mariadb stop; sudo service mariadb start", host)
        for _ in range(10):
            if mariadb_up(host):
                break
            time.sleep(1)
        print(f"\033[31mERROR: mariadb failed to start with the new config, "
              f"config restored to previous values:\n{err.strip()}\033[0m", file=sys.stderr)
        sys.exit(1)
    print(f"applied {len(changed)} change(s):")
    for k, v in changed.items():
        print(f"  {k}: {current.get(k)} -> {v}")
    # NOTE: same pattern as php: stop+start is more reliable than restart here.
    print("mariadb restarted")


def db_size(host):
    """Report the on-disk data+index size of every database."""
    sql = ("SELECT table_schema AS db, ROUND(SUM(data_length+index_length)/1024/1024,2) AS size_mb "
           "FROM information_schema.tables GROUP BY table_schema;")
    return ssh(f'sudo mysql -e "{sql}"', host)


def main():
    ap = argparse.ArgumentParser(description="Manage the MariaDB server config.")
    ap.add_argument("action", choices=["pull", "push", "show", "size", "set"])
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--path", default=CONF_PATH)
    ap.add_argument("--yaml", default=YAML_PATH)
    ap.add_argument("kv", nargs="*", help="key=value pairs for 'set' (e.g. innodb_buffer_pool_size=268435456)")
    a = ap.parse_args()

    if a.action == "show":
        cfg = parse_conf(ssh(f"cat {a.path}", a.host))
        print(f"mariadb is {'UP' if mariadb_up(a.host) else 'DOWN'}")
        for k in ("innodb_buffer_pool_size", "innodb_buffer_pool_instances",
                  "max_connections", "key_buffer_size", "query_cache_size"):
            print(f"{k:24} = {cfg.get(k)}")
    elif a.action == "pull":
        cfg = pull(a.host, a.path, a.yaml)
        print(yaml.dump({"values": cfg}, default_flow_style=False, sort_keys=False))
    elif a.action == "size":
        print(db_size(a.host).strip())
    elif a.action == "push":
        push(a.host, a.path, a.yaml)
    else:  # set
        if not a.kv:
            sys.exit("set requires key=value pairs")
        data = yaml.safe_load(open(a.yaml)) if os.path.exists(a.yaml) else None
        if data is None:
            data = {"host": a.host, "conf_path": a.path}
        data.setdefault("values", {}).update({k: str(v) for k, v in (p.split("=", 1) for p in a.kv)})
        yaml.dump(data, open(a.yaml, "w"), default_flow_style=False, sort_keys=False)
        push(a.host, a.path, a.yaml)


if __name__ == "__main__":
    main()
