# Traffic container

Linux only. The image is built for linux/amd64 and linux/arm64, and it has to share
the traffic machine's real LAN NIC through `--network host` so the 500 source aliases
are addresses the server can answer. macOS is not supported, because a container there
sits behind the OrbStack VM's NAT and replies to an alias address have no route back.

One image that holds the traffic tools (k6, `traffic/tg.py`, the k6 profiles,
`aliases/aliases.py`, the alias lists) plus the monitor files needed to deploy
`monitor.py` and `manager/` to the machine under test. `orch.py` and `runstack.sh`
are not in it, the container is the client side only.

## Build

The Dockerfile is arch-aware, so both builds work from this Mac.

```bash
docker buildx build --platform linux/amd64 -f docker/Dockerfile -t eg-traffic:amd64 .
docker buildx build --platform linux/arm64 -f docker/Dockerfile -t eg-traffic:arm64 .
```

On this Mac OrbStack's `docker` CLI has no buildx plugin and is not on PATH, so the
commands that worked are
`/Applications/OrbStack.app/Contents/MacOS/xbin/docker-buildx build ...` (the plain
`docker build` ignores `--platform` and builds for the host arch).

To move the image to another machine:

```bash
docker save -o eg-traffic-amd64.tar eg-traffic:amd64   # scp it, then docker load
```

## Run

`--network host` and the two caps are what let `aliases.py --create` add the 200-500
source IPs on the machine's own NIC. Without them k6 can only use the addresses the
container already has.

```bash
docker run -it --rm \
  --network host --cap-add=NET_ADMIN --cap-add=NET_RAW \
  -v ~/.ssh:/ssh:ro \
  -v ./results:/app/results \
  eg-traffic:amd64 bash
```

Inside the container:

```bash
./setup.sh --egs egs                                   # ssh check + deploy monitor
./setup.sh --egs egs --verify-aliases                  # also sends one connection
python3 aliases/aliases.py --iface eth0 --create --list-file aliases/alias_list.txt
python3 traffic/tg.py --profile flash --aliases traffic/aliases.txt --summarize results/flash.json
python3 traffic/tg.py --profile browse --env DURATION=3m
```

`--verify-aliases` binds the first address in `aliases/alias_list.txt` and opens one TCP
connection to `--base-url`. If it times out while a plain connection succeeds, the NIC
is not on the server's LAN and per-IP `limit_req` cannot be exercised. Pass `--summarize`
or `--csv` with a path under the mounted `results/` folder, otherwise the output stays in
`traffic/runs` inside the container and is lost when it exits.

`--network host` is the supported mode. A macvlan network attached to the LAN NIC is the
alternative for hosts that should not expose their own NIC to the container, and it is
not set up here.
