# php_manager.py - manage the PHP-FPM pool config on the target host.
# Pulls the current www.conf values into php_default.yaml, or applies a yaml
# back to the server (validated with php-fpm -t) and reloads php-fpm gracefully.
# A reload keeps the running worker pool, so pm.max_children changes are ignored:
# push --restart does a full stop/start instead.
# Profiles: php_default.yaml is the default; php_restricted.yaml is the
# overload-mitigation profile and can be applied with --yaml.
# The manager applies changes directly when --host matches the current hostname;
# otherwise it applies them through ssh.
# Usage:
#   python3 php_manager.py pull              # server -> php_default.yaml (+ service status)
#   python3 php_manager.py show              # print current server values
#   python3 php_manager.py reload            # reload running php-fpm config
#   python3 php_manager.py push              # php_default.yaml -> server + reload
#   python3 php_manager.py push --restart    # stop/start php-fpm instead of reload
#   python3 php_manager.py push --yaml php_restricted.yaml
#   python3 php_manager.py set pm.max_children=20   # edit one key then push
#   python3 php_manager.py set pm.max_children=20   # edit one key then push
import argparse
import os
import socket
import subprocess
import sys
import time
import yaml

DEFAULT_HOST = "egs"
POOL_PATH = "/etc/php/8.5/fpm/pool.d/www.conf"
YAML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "php_default.yaml")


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


def parse_pool(text):
    """Extract 'key = value' pairs from a www.conf-style file (comments skipped)."""
    cfg = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(";") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        cfg[key.strip()] = val.strip()
    return cfg


def apply_values(text, values):
    """Rewrite existing 'key = value' lines with new values, preserving comments
    and everything else; append keys not present in the file."""
    out = []
    remaining = dict(values)
    for line in text.splitlines():
        stripped = line.strip()
        if "=" in stripped and not stripped.startswith(";"):
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                out.append(f"{key} = {remaining.pop(key)}")
                continue
        out.append(line)
    for key, val in remaining.items():
        out.append(f"{key} = {val}")
    return "\n".join(out) + "\n"


def php_ver(host):
    """Installed php-fpm version, e.g. '8.5'."""
    return ssh("ls /etc/php", host).split()[-1]


def php_up(host):
    """True if the php-fpm service reports itself as running."""
    return "is running" in ssh(f"service php{php_ver(host)}-fpm status 2>/dev/null || true", host)


def reload_php(host):
    """Reload php-fpm gracefully. First try SIGUSR1 on the live master process."""
    ver = php_ver(host)

    for pidfile in (f"/run/php/php{ver}-fpm.pid", f"/var/run/php/php{ver}-fpm.pid"):
        pid = ssh(f"cat {pidfile} 2>/dev/null || true", host).strip()
        if pid:
            pid = pid.splitlines()[0]
            master = ssh(f"ps -f -p {pid} 2>/dev/null | grep 'php-fpm: master process' || true", host)
            if master:
                code, out, err = run(f"sudo kill -USR1 {pid}", host)
                if code == 0:
                    time.sleep(1)
                    return php_up(host)

    code, out, err = run(f"sudo service php{ver}-fpm reload", host)
    if code == 0:
        time.sleep(1)
        return php_up(host)
    return False


def restart_php(host):
    """Stop/start php-fpm. Used by push when --restart is given: a reload would
    keep the existing worker pool, so worker-count changes would not apply."""
    ver = php_ver(host)
    ssh(f"sudo service php{ver}-fpm stop", host)
    for _ in range(5):
        if not php_up(host):
            break
        time.sleep(1)
    ssh(f"sudo service php{ver}-fpm start", host)
    for _ in range(5):
        if php_up(host):
            print(f"php-fpm restarted ({ssh('php -v', host).splitlines()[0]})")
            return True
        time.sleep(1)
    print(f"\033[31mERROR: php-fpm is not running after stop/start; check /var/log/php{ver}-fpm.log\033[0m", file=sys.stderr)
    return False


def pull(host, path, yaml_path):
    cfg = parse_pool(ssh(f"cat {path}", host))
    with open(yaml_path, "w") as f:
        yaml.dump({"host": host, "pool_path": path, "values": cfg}, f, default_flow_style=False, sort_keys=False)
    print(f"pulled {len(cfg)} values from {host}:{path} into {yaml_path}")
    print(f"php-fpm is {'UP' if php_up(host) else 'DOWN'}")
    return cfg


def push(host, path, yaml_path, restart=False):
    """Apply the yaml values to the server's pool config (with a backup) and
    reload php-fpm. Use restart=True for a full stop/start restart."""
    with open(yaml_path) as f:
        data = yaml.safe_load(f)
    values = data["values"]
    current_text = ssh(f"cat {path}", host)
    current = parse_pool(current_text)
    changed = {k: v for k, v in values.items() if current.get(k) != v}
    if not changed:
        print("nothing to apply: server config already matches the yaml")
        return
    new_text = apply_values(current_text, values)
    # Unique name: Ubuntu 26.04 sets fs.protected_regular=2, so a fixed /tmp name
    # fails when another user created it earlier.
    tmp = f"/tmp/www.conf.new.{os.getuid()}.{os.getpid()}"
    if is_local(host):
        with open(tmp, "w") as f:
            f.write(new_text)
    else:
        local = f"/tmp/www.conf.new.local.{os.getuid()}.{os.getpid()}"
        with open(local, "w") as f:
            f.write(new_text)
        subprocess.run(["scp", "-q", local, f"{host}:{tmp}"], check=True)
    php_ver = ssh("ls /etc/php", host).split()[-1]
    ssh(f"sudo cp {path} {path}.bak && sudo cp {tmp} {path}", host)
    # Validate the new config before touching the running service; on failure
    # restore the backup and abort rather than restarting on a bad config.
    code, out, err = run(f"sudo php-fpm{php_ver} -t", host)
    if code != 0:
        ssh(f"sudo cp {path}.bak {path}", host)
        print(f"\033[31mERROR: php-fpm config test failed, config restored to previous values:\n{err.strip() or out.strip()}\033[0m", file=sys.stderr)
        sys.exit(1)

    print(out.strip() or "config test passed")
    print(f"applied {len(changed)} change(s):")
    for k, v in changed.items():
        print(f"  {k}: {current.get(k)} -> {v}")

    if restart:
        # A graceful reload keeps the running worker pool, so pm.max_children
        # changes do not take effect; --restart does a full stop/start instead.
        if not restart_php(host):
            ssh(f"sudo cp {path}.bak {path}", host)
            print("\033[31mERROR: php-fpm restart failed; config restored to previous values\033[0m", file=sys.stderr)
            sys.exit(1)
        return

    if reload_php(host):
        print("php-fpm reloaded")
        return

    ssh(f"sudo cp {path}.bak {path}", host)
    print("\033[31mERROR: php-fpm reload failed; config restored to previous values\033[0m", file=sys.stderr)
    sys.exit(1)


def main():
    ap = argparse.ArgumentParser(description="Manage the PHP-FPM pool config.")
    ap.add_argument("action", choices=["pull", "push", "show", "set", "reload"])
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--path", default=POOL_PATH)
    ap.add_argument("--yaml", default=YAML_PATH)
    ap.add_argument("--restart", action="store_true",
                    help="use stop/start restart for push instead of graceful reload")
    ap.add_argument("kv", nargs="*", help="key=value pairs for 'set' (e.g. pm.max_children=20)")
    a = ap.parse_args()

    if a.action == "show":
        cfg = parse_pool(ssh(f"cat {a.path}", a.host))
        print(f"php-fpm is {'UP' if php_up(a.host) else 'DOWN'}")
        for k in ("pm.max_children", "pm.start_servers", "pm.min_spare_servers", "pm.max_spare_servers"):
            print(f"{k:22} = {cfg.get(k)}")
    elif a.action == "pull":
        cfg = pull(a.host, a.path, a.yaml)
        print(yaml.dump({"values": cfg}, default_flow_style=False, sort_keys=False))
    elif a.action == "reload":
        if reload_php(a.host):
            print("php-fpm reloaded")
        else:
            print("\033[31mERROR: php-fpm reload failed\033[0m", file=sys.stderr)
            sys.exit(1)
    elif a.action == "push":
        push(a.host, a.path, a.yaml, restart=a.restart)
    else:  # set
        if not a.kv:
            sys.exit("set requires key=value pairs")
        data = yaml.safe_load(open(a.yaml)) if os.path.exists(a.yaml) else None
        if data is None:
            data = {"host": a.host, "pool_path": a.path}
        data.setdefault("values", {}).update({k: str(v) for k, v in (p.split("=", 1) for p in a.kv)})
        yaml.dump(data, open(a.yaml, "w"), default_flow_style=False, sort_keys=False)
        push(a.host, a.path, a.yaml)


if __name__ == "__main__":
    main()
