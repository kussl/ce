#!/usr/bin/env python3
"""
alias_check.py - prove that the server can answer a request from an alias address.

    python3 alias_check.py 192.168.16.4 http://192.168.0.186

Two connections are made, no request body is sent. The first is a plain TCP
handshake to the target, which shows the target is reachable at all. The second
binds to the alias address before connecting, so the reply has to route back to
that address. A timeout on the second and a success on the first means the
container's NIC is not on the target's LAN, which is what happens when the
container runs behind a NAT bridge rather than sharing a Linux host NIC.

Exit code: 0 when the alias connection completed, 1 otherwise.
"""
import socket
import sys
import urllib.parse


def main(argv):
    if len(argv) != 3:
        print("usage: alias_check.py <alias_ip> <base_url>", file=sys.stderr)
        return 1
    src, url = argv[1], urllib.parse.urlparse(argv[2])
    host = url.hostname
    port = url.port or (443 if url.scheme == "https" else 80)
    if not host:
        print(f"base_url {argv[2]!r} has no host", file=sys.stderr)
        return 1

    try:
        socket.create_connection((host, port), 5).close()
    except OSError as exc:
        print(f"{host}:{port} is not reachable at all: {exc}", file=sys.stderr)
        return 1

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(8)
    try:
        sock.bind((src, 0))
    except OSError as exc:
        print(f"{src} is not bound on this NIC: create the aliases first ({exc})",
              file=sys.stderr)
        return 1
    try:
        sock.connect((host, port))
    except OSError as exc:
        print(f"{src} is bound but {host} never answered: {exc}", file=sys.stderr)
        return 1
    finally:
        sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
