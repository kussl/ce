# aliases.py - create/destroy/check LAN IP aliases on the k6 client (macOS or Linux).
# Interface is auto-detected (override with --iface). Static mode creates an
# independent alias pool without probing, for example:
#   sudo python3 aliases.py --start 192.168.16.4 --count 250 --prefix 20
# Static pool on a different subnet, written to the list file used by the run scripts:
#   sudo python3 aliases.py --create --start 192.168.20.4 --count 500 --prefix 20 --list-file alias_list.txt
# Legacy mode probes a subnet and aliases --share of the free hosts.
# --destroy ignores the list file: it reads the addresses actually configured on the
# interface, removes every one except the interface's own address, and reports how many
# were removed:
#   sudo python3 aliases.py --destroy
# Requires root: --create and --destroy stop with a clear message when run without sudo,
# and a bind that fails prints the reason instead of only a count.
import argparse
import ipaddress
import os
import platform
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor


def is_mac():
    return platform.system() == "Darwin"


def is_root():
    return hasattr(os, "geteuid") and os.geteuid() == 0


def run(cmd, quiet=True):
    r = subprocess.run(cmd, text=True, capture_output=True)
    if r.returncode != 0 and not quiet:
        print(f"error: {' '.join(cmd)}: {r.stderr.strip()}", file=sys.stderr)
    return r

def short_list(items, limit=20):
    """Comma-join items, or summarise them when there are too many to print."""
    if len(items) <= limit:
        return ", ".join(items)
    return ", ".join(items[:limit]) + f" ... ({len(items)} in total)"


def prefix_to_netmask(prefix):
    return str(ipaddress.IPv4Address((0xffffffff << (32 - prefix)) & 0xffffffff))

def netmask_to_prefix(mask):
    return ipaddress.IPv4Network(mask).prefixlen

def static_pool(start, count, end=None):
    start_int = int(start)
    if end is None:
        end_int = start_int + count - 1
    else:
        end_int = int(end)
    if end_int < start_int:
        raise ValueError("end address must be >= start address")
    return [ipaddress.IPv4Address(i) for i in range(start_int, end_int + 1)]


def own_addresses(iface):
    ips = set()
    if is_mac():
        out = run(["ifconfig", iface]).stdout
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("inet "):
                try:
                    ips.add(ipaddress.IPv4Address(line.split()[1]))
                except ValueError:
                    pass
    else:
        out = run(["ip", "-4", "addr", "show", "dev", iface]).stdout
        for tok in out.split():
            if "/" in tok:
                try:
                    ips.add(ipaddress.IPv4Address(tok.split("/")[0]))
                except ValueError:
                    pass
    return ips


def current_aliases(iface):
    """Addresses configured on iface that are aliases, as [(addr, prefix), ...].

    The interface's own address is never returned: on macOS it is the first inet line,
    on Linux the address that is not flagged "secondary". This is what --destroy works
    from, so a stale or missing list file cannot make it remove the wrong addresses.
    """
    if is_mac():
        primary = None
        aliases = []
        for line in run(["ifconfig", iface]).stdout.splitlines():
            line = line.strip()
            if not line.startswith("inet "):
                continue
            try:
                addr = ipaddress.IPv4Address(line.split()[1])
            except ValueError:
                continue
            if primary is None:
                primary = addr
            else:
                aliases.append((addr, None))
        return aliases

    found = []
    for line in run(["ip", "-4", "addr", "show", "dev", iface]).stdout.splitlines():
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", line)
        if m:
            found.append((ipaddress.IPv4Address(m.group(1)), int(m.group(2)), "secondary" in line))
    if not found:
        return []
    primary = next((addr for addr, _, secondary in found if not secondary), found[0][0])
    return [(addr, prefix) for addr, prefix, secondary in found if addr != primary]


def neighbors(iface):
    ips = set()
    out = run(["arp", "-a"] if is_mac() else ["ip", "neigh", "show", "dev", iface]).stdout
    for line in out.splitlines():
        for tok in line.split():
            try:
                ips.add(ipaddress.IPv4Address(tok))
            except ValueError:
                pass
    return ips


def probe(addr, timeout):
    r = subprocess.run(["ping", "-c", "1", "-W", str(timeout), str(addr)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return addr if r.returncode == 0 else None


def add(addr, iface, prefix, quiet=True):
    if is_mac():
        return run(["ifconfig", iface, "alias", str(addr), "netmask", prefix_to_netmask(prefix)], quiet=quiet)
    else:
        return run(["ip", "addr", "add", f"{addr}/{prefix}", "dev", iface], quiet=quiet)


def remove(addr, iface, prefix=None, quiet=True):
    """Delete addr from iface. macOS needs no netmask; Linux needs the exact prefix the
    address was added with, so an unknown prefix is tried as /24 then /20."""
    if is_mac():
        return run(["ifconfig", iface, "-alias", str(addr)], quiet=quiet)
    result = None
    for p in dict.fromkeys([prefix] if prefix else [24, 20]):
        result = run(["ip", "addr", "del", f"{addr}/{p}", "dev", iface], quiet=quiet)
        if result.returncode == 0:
            return result
    return result


def bind_all(addrs, iface, prefix, verbose):
    """Add every address in addrs. Returns (bound, failed_addresses, first_error).

    The first error text is kept so a run that binds nothing says why, instead of
    only reporting a count of failures.
    """
    bound, failed, first_error = [], [], ""
    for addr in addrs:
        r = add(addr, iface, prefix, quiet=not verbose)
        if r.returncode == 0:
            bound.append(addr)
        else:
            failed.append(str(addr))
            if not first_error:
                first_error = r.stderr.strip()
    return bound, failed, first_error


def iface_exists(iface):
    if is_mac():
        return run(["ifconfig", iface]).returncode == 0
    return run(["ip", "-4", "addr", "show", "dev", iface]).returncode == 0


def available_ifaces():
    if is_mac():
        out = run(["ifconfig"]).stdout
        return sorted({l.split(":")[0] for l in out.splitlines() if l and not l.startswith(" ")})
    names = set()
    for line in run(["ip", "-4", "addr", "show"]).stdout.splitlines():
        m = re.match(r"\d+: (\S+):", line)
        if m and m.group(1) != "lo":
            names.add(m.group(1))
    return sorted(names)


def detect_iface():
    """Pick the active interface: macOS route get, Linux default-route dev."""
    if is_mac():
        out = run(["route", "get", "8.8.8.8"]).stdout
        m = re.search(r"interface: (\S+)", out)
        if m:
            return m.group(1)
    else:
        out = run(["ip", "route", "get", "8.8.8.8"]).stdout
        m = re.search(r"dev (\S+)", out)
        if m:
            return m.group(1)
    names = available_ifaces()
    return names[0] if names else None


def check(iface, list_file):
    """Report which aliases from list_file are currently active on iface."""
    try:
        expected = [ipaddress.IPv4Address(l.strip()) for l in open(list_file) if l.strip()]
    except FileNotFoundError:
        print(f"{list_file} not found; no alias list to check")
        return
    present = own_addresses(iface)
    active = [a for a in expected if a in present]
    missing = [a for a in expected if a not in present]
    print(f"aliases on {iface}: {len(active)} active / {len(expected)} listed")
    if missing:
        print(f"missing {len(missing)}: {', '.join(map(str, missing[:20]))}"
              + (" ..." if len(missing) > 20 else ""))


def main():
    ap = argparse.ArgumentParser(description="Create/destroy/check LAN IP aliases.")
    ap.add_argument("--iface", help="network interface; auto-detected when omitted")
    ap.add_argument("--subnet", default="192.168.0.0/24")
    ap.add_argument("--netmask", default="255.255.240.0", help="alias netmask, e.g. 255.255.240.0")
    ap.add_argument("--prefix", type=int, help="alias prefix, e.g. 20")
    ap.add_argument("--share", type=float, default=0.8)
    ap.add_argument("--timeout", type=float, default=0.5)
    ap.add_argument("--list-file", default="alias_list.txt")
    ap.add_argument("--create", action="store_true")
    ap.add_argument("--destroy", action="store_true",
                    help="remove every alias currently on the interface (its own address is left alone)")
    ap.add_argument("--check", action="store_true", help="report how many listed aliases are active")
    ap.add_argument("--from-list", action="store_true", help="with --create, add aliases directly from --list-file")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verbose", action="store_true", help="show ifconfig/ip errors")

    ap.add_argument("--start", help="first static alias IP, e.g. 192.168.16.4")
    ap.add_argument("--end", help="last static alias IP, inclusive")
    ap.add_argument("--count", type=int, default=250, help="number of static alias IPs when --end is omitted")

    a = ap.parse_args()
    if not (a.create or a.destroy or a.check):
        ap.error("choose --create, --destroy or --check")
    if (a.create or a.destroy) and not a.dry_run and not is_root():
        ap.error("adding or removing aliases needs root: rerun with sudo")

    iface = a.iface or detect_iface()
    if iface is None or not iface_exists(iface):
        avail = ", ".join(available_ifaces()) or "none found"
        ap.error(f"interface {iface!r} does not exist; available: {avail}")
    if not a.iface:
        print(f"auto-detected interface: {iface}")

    if a.check:
        check(iface, a.list_file)
        return

    if a.destroy:
        aliases = current_aliases(iface)
        if not aliases:
            print(f"no aliases on {iface}; nothing to destroy")
            return
        if a.dry_run:
            print(f"dry run: {len(aliases)} alias(es) on {iface} would be destroyed")
            print(f"  {short_list([str(addr) for addr, _ in aliases])}")
            return
        removed = 0
        failed = []
        for addr, prefix in aliases:
            if remove(addr, iface, prefix, quiet=not a.verbose).returncode == 0:
                removed += 1
            else:
                failed.append(str(addr))
        print(f"destroyed {removed} of {len(aliases)} aliases on {iface}"
              + (f" ({len(failed)} failed)" if failed else ""))
        if failed:
            print(f"  still present: {short_list(failed)}")
        return

    if a.create and a.from_list:
        try:
            addrs = [ipaddress.IPv4Address(l.strip()) for l in open(a.list_file) if l.strip()]
        except FileNotFoundError:
            ap.error(f"{a.list_file} not found; nothing to create")
        prefix = a.prefix if a.prefix is not None else netmask_to_prefix(a.netmask)
        own = own_addresses(iface)
        overlaps = [x for x in addrs if x in own]
        if overlaps:
            print(f"warning: list overlaps {len(overlaps)} existing address(es) on {iface}", file=sys.stderr)
        if a.dry_run:
            print(f"dry run: {len(addrs)} aliases from {a.list_file} would be added on {iface}")
            return
        bound, failed, first_error = bind_all(addrs, iface, prefix, a.verbose)
        print(f"created {len(bound)} of {len(addrs)} aliases from {a.list_file} on {iface}"
              + (f" ({len(failed)} failed to bind)" if failed else ""))
        if first_error:
            print(f"  first bind error: {first_error}")
        return

    if a.start or a.end:
        if not a.start:
            ap.error("--start is required for static alias pools")
        start = ipaddress.IPv4Address(a.start)
        end = ipaddress.IPv4Address(a.end) if a.end else None
        prefix = a.prefix if a.prefix is not None else netmask_to_prefix(a.netmask)
        net = ipaddress.IPv4Network(f"{start}/{prefix}", strict=False)
        chosen = static_pool(start, a.count, end)
        last = chosen[-1]
        if last not in net:
            ap.error(f"static pool {start}-{last} is outside {net}")
        own = own_addresses(iface)
        overlaps = [x for x in chosen if x in own]
        if overlaps:
            print(f"warning: pool overlaps {len(overlaps)} existing address(es) on {iface}", file=sys.stderr)
        if a.dry_run:
            print(f"dry run: static pool {start}-{last} ({len(chosen)} addresses) on {iface}, "
                  f"netmask {prefix_to_netmask(prefix)}")
            return
        bound, failed, first_error = bind_all(chosen, iface, prefix, a.verbose)
        print(f"static alias pool: {start}-{last} ({len(chosen)} addresses), netmask {prefix_to_netmask(prefix)}"
              + (f" -> {len(bound)} bound, {len(failed)} failed to bind" if failed else f" -> {len(bound)} bound"))
        if first_error:
            print(f"  first bind error: {first_error}")
        if bound:
            with open(a.list_file, "w") as f:
                f.write("\n".join(map(str, bound)) + "\n")
            print(f"alias list written to {a.list_file}")
        else:
            print(f"nothing bound; {a.list_file} left unchanged")
        return

    own = own_addresses(iface)
    taken = neighbors(iface)
    net = ipaddress.IPv4Network(a.subnet, strict=False)
    prefix = a.prefix if a.prefix is not None else net.prefixlen
    candidates = [h for h in net.hosts() if h not in own]
    with ThreadPoolExecutor(max_workers=64) as ex:
        taken |= {x for x in ex.map(lambda h: probe(h, a.timeout), candidates) if x}
    free = [h for h in candidates if h not in taken]
    chosen = free[:int(len(free) * a.share)]
    print(f"candidates {len(candidates)} | taken {len(taken)} | free {len(free)} | chosen {len(chosen)}")
    if a.dry_run:
        print(f"dry run: {len(chosen)} of {len(free)} free hosts in {net} would be aliased on {iface}")
        return
    bound, failed, first_error = bind_all(chosen, iface, prefix, a.verbose)
    print(f"aliased {len(bound)} of {len(chosen)} chosen hosts on {iface}"
          + (f" ({len(failed)} failed to bind)" if failed else ""))
    if first_error:
        print(f"  first bind error: {first_error}")
    if bound:
        with open(a.list_file, "w") as f:
            f.write("\n".join(map(str, bound)) + "\n")
        print(f"alias list written to {a.list_file}")
    else:
        print(f"nothing bound; {a.list_file} left unchanged")


if __name__ == "__main__":
    main()
