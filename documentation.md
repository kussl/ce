Small, self-contained tools that keep the experiment running: two scripts verify the environment (server and client), two deploy code to the machines that run it, and four shell scripts build, launch, snapshot and check the Docker containers. Every Python utility prints one `OK` / `WARN` / `FAIL` line per check, exits `0` only when every required check passed, and captures subprocess and network failures instead of raising them. The rest of the document is the experiment code itself: `monitor.py`, the measurement engine those tools deploy, `traffic/tg.py`, the k6 traffic generator it is paired with, `aliases/aliases.py`, which builds the source addresses `tg.py` sends traffic from, `orch.py` and `runstack.sh`, which put a run together, and `explorer/`, which replays the runs they produce and recommends the nginx limits that keep the benign crowd served.

| Script | What it does | Needs |
|---|---|---|
| `monitor.py` | Samples CPU, memory, sockets and nginx logs on the server | python3, psutil, `ss`, nginx logs |
| `setup_server.py` | Verifies the experiment server is ready | ssh to `egs` |
| `setup_client.py` | Verifies (and can provision) the k6 traffic machine | ssh, k6, python3 |
| `update_server.py` | rsyncs `monitor.py` + `manager/` to `~/eg` | ssh to `egs`, rsync |
| `update_client.py` | rsyncs `traffic/` to `sb` and `olds`, or pulls it back | ssh, rsync |
| `docker/server/build-server.sh` | Build, install and test the server image from source | docker, `docker/server/Dockerfile` |
| `egserver.sh` | Backs up, relaunches, restores or verifies the container | docker |
| `connect.sh` | Opens a shell inside the container | docker |
| `docker/Dockerfile` | The client image: k6, `traffic/`, `aliases/`, the monitor files | docker, Linux |
| `docker/setup.sh` | Make the client container ready to drive traffic | ssh to `egs` |
| `traffic/tg.py` | Operate k6: probe endpoints, run a profile, save a summary | k6, python3 |
| `aliases/aliases.py` | Add, remove and check source-IP aliases on the client | root, `ifconfig` or `ip` |
| `orch.py` | Run one experiment: push code, start the monitor, run k6, collect the run | ssh, python3, k6 on the clients |
| `runstack.sh` | Run the full stack of sets and reps with `orch.py` | ssh, `manager/`, `results/` |
| `explorer/explore.py` | Replay recorded runs and print the knob settings side by side | python3, numpy, scipy |
| `explorer/knobs.py` | The model behind those settings: trace split, MILP, simulator | python3, numpy, scipy |

---

## setup_server.py — is the server ready?

Checks the `egs` Ubuntu container end to end: ssh reachability, python 3.8+, PyYAML and psutil for the manager scripts and the monitor, nginx running with a valid config and port 80 listening, php-fpm with its pool socket, MariaDB running, WordPress installed, the nginx access and error logs that the monitor reads, `~/eg` writable for the deployed monitor stack and its database, and an internal HTTP self-test returning 200. It also reports core count and `pm.max_children` as capacity information. Nothing is changed on the server unless you pass `--deploy`, which delegates the sync to `update_server.py`.

```bash
python3 utilities/setup_server.py                       # verify only
python3 utilities/setup_server.py --host egs --deploy   # verify, then deploy the monitor
python3 utilities/setup_server.py --docker-name egserver --no-color
```

---

## setup_client.py — is the traffic machine ready?

Verifies the machine that generates traffic: python 3.8+, k6 on PATH and at least 1.5.0, k6 supporting `--summary-export` (used by `tg.py --summarize`), ssh and scp, the traffic scripts and the monitor and manager files present, every Python file compiling, `tg.py` importing cleanly, the `traffic/runs` output directory writable, and the target server answering over HTTP. With `--install` it detects the OS (Homebrew on macOS, apt on Ubuntu/Debian, the official binary elsewhere) and installs what is missing, only after an explicit `y/N` confirmation.

```bash
python3 utilities/setup_client.py                        # verify only
python3 utilities/setup_client.py --install              # install what is missing, with prompts
python3 utilities/setup_client.py --install --yes        # same, non-interactive
python3 utilities/setup_client.py --install --smoke      # install, then run a 1s k6 run
python3 utilities/setup_client.py --server http://192.168.0.186 --smoke
```

---

## update_server.py — deploy the monitor to the server

Keeps the deployed copy of the monitor in sync with the repo. `monitor.py` goes to `~/eg` on the target, and the whole `manager/` folder (scripts and profile yamls and confs, minus `__pycache__`, `.pyc` and `.DS_Store`) goes to `~/eg/manager`, which is where the monitor finds its profiles by default. After the copy it runs `py_compile` on the server to prove the deployed files are syntactically sound and confirms the files are present. `--dry-run` shows what would change without copying anything; `--smoke` runs a three-second monitor on the server and counts the samples it wrote.

```bash
python3 utilities/update_server.py                       # sync to egs
python3 utilities/update_server.py --dry-run             # show what would change
python3 utilities/update_server.py --smoke               # sync, then run a short monitor
python3 utilities/update_server.py --target egs --quiet  # only failures and the summary
python3 utilities/update_server.py --no-check            # skip the remote py_compile
```

---

## update_client.py — sync the traffic folder between machines

The traffic generator lives in `traffic/` locally and on two client hosts. `push` writes the local folder over the remote one; `pull` brings files back only when the remote copy is newer than the local one (`rsync --update`), so a pull never overwrites newer local work. Neither direction deletes anything.

| Host | Remote path |
|---|---|
| `sb` | `~/eg/traffic` |
| `olds` | `/data/eg/traffic` |

```bash
python3 utilities/update_client.py push                  # traffic -> sb and olds
python3 utilities/update_client.py pull                  # sb and olds -> traffic
python3 utilities/update_client.py push --host sb        # one host only
python3 utilities/update_client.py push --dry-run        # report changes, copy nothing
python3 utilities/update_client.py pull --quiet          # failures and the summary only
```

---

## docker/server/ — build the server image from source

`docker/server/build-server.sh` produces the experiment server as a buildable image
instead of committing a running container, which lets the server be rebuilt from a known
recipe and checked before it is trusted. `docker/server/Dockerfile` pins Ubuntu 26.04.1,
nginx 1.28.3, PHP 8.5.4, MariaDB 11.8.6 and WordPress 7.1.5, copies `monitor.py` and
`manager/` into `/home/ubuntu/eg`, seeds the nginx, php-fpm and MariaDB configs taken
byte-for-byte from the live server, and writes the version strings and the installed
package list to `/etc/egserver-provenance.txt` inside the image.
`docker/server/entrypoint.sh` starts ssh, MariaDB, php-fpm and nginx, creates the
WordPress database, writes `wp-config.php`, runs `wp core install`, and records the
marker `/var/www/wordpress/.eg_installed`, which keeps that install to the first start.

```bash
bash docker/server/build-server.sh build   --arch amd64                        # egserver:amd64
bash docker/server/build-server.sh test    --arch amd64                        # 21 PASS lines, container removed
bash docker/server/build-server.sh install --arch amd64 --ssh-key docker/server/keys/egs.pub
```

| Flag | Default | Meaning |
|---|---|---|
| `--arch ARCH` | `amd64` | `amd64` or `arm64` |
| `--tag TAG` | `egserver:<arch>` | image tag |
| `--base IMAGE` | `ubuntu:26.04` | base image |
| `--name NAME` | `egserver` | container name for `install` and `test` |
| `--wp-version V` | `7.1.5` | WordPress zip version |
| `--wp-url URL` | `http://127.0.0.1` | site url and home |
| `--wp-title TITLE` | `eg experiment` | site title |
| `--wp-db`, `--wp-user`, `--wp-pass` | `wp_test`, `wp_user`, `changeme` | database, user, password |
| `--wp-admin`, `--wp-admin-pass`, `--wp-admin-email` | `admin`, `changeme`, `admin@example.com` | WordPress admin account |
| `--ssh-port`, `--http-port`, `--https-port` | 2222, 80, 443 | host ports |
| `--ssh-key PUB` | `docker/server/keys/egserver_ed25519.pub` | public key installed into the container. A missing pair is generated with `ssh-keygen` and both paths are printed |
| `--key-dir DIR` | `docker/server/keys` | where that pair is created |
| `--save TAR` | off | also `docker save` the image to `TAR` |
| `--no-pin` | off | drop the nginx, php and MariaDB version pins and take whatever the archive has |
| `--force` | off | `install` removes an existing container of the same name |
| `--keep` | off | `test` leaves the container running instead of removing it |
| `--wait SECONDS` | 90 | how long `install` waits for the services to answer |

The build context is the repo root, and `.dockerignore` keeps `results/`, `old/`,
`next/`, `manager-backup/`, `*.tar`, `*.zip` and `*.db` out of it. `test` runs 20 checks
against a throwaway container, covering the four services, `nginx -t`, the fpm socket, the
WordPress database and admin user, a 200 from the home page, `mysqli`, yaml and psutil,
the deployed monitor stack, passwordless sudo, and the md5 of each config against
`manager/nginx_default.conf`, `docker/server/seeds/www.conf` and
`docker/server/seeds/50-server.cnf`, then adds one ssh login from the host and removes the
container. `--arch arm64` on an x86 host needs qemu registered in binfmt, and the script
prints that and exits when it is absent. The `test` subcommand uses host ports 2223,
8080 and 4443, which cannot collide with a live `egserver` on 2222, 80 and 443.

---

## egserver.sh — snapshot, restore or verify the container

Runs on gs, the machine with Docker, and works on the built image or on a committed
snapshot. `TAR` defaults to `./egserver-backup.tar`.

| Option | What it does |
|---|---|
| `--backup [TAR]` | Writes this server's provenance, including the md5 of each config file, to `/etc/egserver-provenance.txt` inside the container, stops MariaDB to make the data files consistent, commits the container as `IMAGE` with the start command baked in as the ENTRYPOINT, starts MariaDB again and the container keeps serving, then saves `IMAGE` to `TAR` |
| `--start-fresh` | Removes `NAME` and runs a new container from `IMAGE`. A snapshot carries its own ENTRYPOINT, an older image gets the start command on the command line |
| `--start-backup [TAR]` | `docker load -i TAR`, then `--start-fresh`, on this machine or another one |
| `--verify` | Twelve checks, covering sshd, mariadbd, php-fpm, nginx, `nginx -t`, the fpm socket, the wordpress site, `SELECT 1`, `wp core is-installed`, a 200 from the home page, the deployed monitor stack and the provenance file. Exits 1 on any FAIL |

| Option | Default | Meaning |
|---|---|---|
| `--name NAME` | `egserver` | container name |
| `--image IMAGE` | `egserver-saved:latest` | image tag to commit to or start from |
| `--ssh-port N` | 2222 | host port for ssh |
| `--http-port N` | 80 | host port for http |
| `--https-port N` | 443 | host port for https |
| `--tar TAR` | `egserver-backup.tar` | snapshot file |
| `--no-volume` | off | do not mount `ubuntu-data:/root` |
| `--ssh-key PUB` | none | copy a public key into the container, repeatable |

Every start uses `--init`, which reaps exited processes and keeps `service nginx restart`
working. `--backup` bakes the ENTRYPOINT, which lets a tar moved to another machine start
its own services with a plain `docker run`. `/root` is the `ubuntu-data` volume, and
commit and save do not include it. On the same host the volume is reused, on another host
it starts empty. MariaDB data, the WordPress files and `~/eg` live in the image layer,
which puts them in the snapshot.

```bash
bash utilities/egserver.sh --backup
bash utilities/egserver.sh --start-fresh --image egserver:amd64
bash utilities/egserver.sh --start-backup /path/to/egserver-backup.tar
bash utilities/egserver.sh --verify --name egserver
```

---

## connect.sh — open a shell in the container

One line, for the machine running Docker: attaches an interactive bash session to the
`egserver` container.

```bash
sh utilities/connect.sh
# equivalent to: sudo docker exec -it egserver bash
```

---

## docker/ — the traffic container on the client

`docker/Dockerfile` packs the client side into one image with k6 1.5.0, `traffic/`,
`aliases/`, `utilities/`, `manager/`, `monitor.py`, `docker/alias_check.py` and
`docker/setup.sh`. It builds for `linux/amd64` and `linux/arm64` from the same file, and
that image is what runs on the traffic machines.

```bash
docker buildx build --platform linux/amd64 -f docker/Dockerfile -t eg-traffic:amd64 .
docker buildx build --platform linux/arm64 -f docker/Dockerfile -t eg-traffic:arm64 .
docker save -o eg-traffic-amd64.tar eg-traffic:amd64      # scp it, then docker load -i
```

Run it on the traffic machine with the host network and the two caps. That is what lets
`aliases.py` add source addresses on the machine's own NIC, and it is the only supported
mode. A container on macOS sits behind the OrbStack VM's NAT, and replies to an alias
address have no route back.

```bash
docker run -it --rm \
  --network host --cap-add=NET_ADMIN --cap-add=NET_RAW \
  -v ~/.ssh:/ssh:ro \
  -v ./results:/app/results \
  eg-traffic:amd64 bash
```

Inside the container.

```bash
./setup.sh --egs egs                                   # ssh check + deploy the monitor
./setup.sh --egs egs --dry-run                         # show what would be deployed
./setup.sh --egs egs --probe                           # also GET every endpoint once
python3 aliases/aliases.py --iface eth0 --create --start 192.168.16.4 --count 500 \
       --prefix 20 --list-file aliases/alias_list.txt
python3 alias_check.py 192.168.16.4 http://192.168.0.186
python3 traffic/tg.py --profile flash --aliases traffic/aliases.txt --summarize results/flash.json
python3 traffic/tg.py --profile browse --env DURATION=3m
```

`docker/setup.sh` checks that `egs` is reachable over ssh without a password and deploys
`monitor.py` and `manager/` with `update_server.py`. If the ssh config has no `Host egs`
entry it asks for host, user and identity file and writes one. `docker/alias_check.py`
opens two TCP handshakes, one plain and one bound to the alias address before connecting.
If the plain one completes and the alias one times out, the container is not on the
server's LAN and per-IP `limit_req` cannot be exercised. Pass `--summarize` or `--csv`
with a path under the mounted `results/` folder, otherwise the output stays inside the
container and is lost when it exits.

To drive traffic at the built image instead of the live container, pass `--base-url` the
host port the container maps, for example `./setup.sh --egs egs --base-url
http://127.0.0.1:8080`, and put the ssh port `install` printed into the `Host egs` entry.
Port 443 is mapped, and `manager/nginx_default.conf` has no `listen 443`, so only http
answers.

---

## monitor.py — the measurement engine

`monitor.py` is the single module that watches the server while traffic runs. It lives
in `~/eg` on `egs`, deployed there by `update_server.py`, and finds its profile files in
the `manager/` folder next to it. Every `--interval` seconds it takes one sample —
per-core CPU, memory, and a socket tally from `ss` on the watched ports — and reads the
nginx access and error logs from where it stopped last time, so each log line is counted
once and once only. All samples go into a sqlite database; `snapshot()` averages any
window of them into one view.

### Two modes

| Mode | Class | What it does |
|---|---|---|
| `run` (default) | `StaticMonitor` | Samples and stores. Nothing is changed on the server. |
| `ips` / `switch` | `SwitchMonitor` | Samples, scores health every interval, and switches nginx + php profiles when the score crosses the threshold. |

### What a sample holds

- **CPU** — utilisation of every core, averaged over the window's samples.
- **Memory** — total, available, used, percent.
- **Sockets** — counts by state on `--ports`: `established`, `half_open` (SYN-RECV),
  `time_wait`. If `ss` is missing the counts are simply zero.
- **Accept queue** — read from the `ss` LISTEN lines only: `queued` (Recv-Q) and
  `backlog` (Send-Q) per listening socket, on the watched ports and on php-fpm's unix
  socket, which is matched by its file name because no port list can name it.
- **HTTP** — requests bucketed into `success`, `server_error`, `timeout`,
  `client_error`, `other`, plus the raw status codes and nginx `request_time` count,
  average and max.
- **Errors** — nginx error-log lines of severity error/warn/alert/crit, classified into
  buckets: `limit_req`, `limit_conn`, `upstream_connect_unavailable`,
  `upstream_connect_refused`, `upstream_connect_timeout`, `upstream_timeout`,
  `upstream_closed`, `upstream_header_error`, `accept_failed`, `fastcgi_stderr`.

### The health score

`Health.evaluate()` turns a snapshot into a number in `[0, 1]`: 0 idle, 1 saturated. A
window with no requests contributes an error rate of 0.

| Component | Default weight | Range |
|---|---|---|
| `cpu` | 0.25 | median over cores of the per-core utilisation in the window |
| `http_error` | 0.25 | share of 5xx plus 408/499/504, with the throttled requests removed |
| `throttle` | 0.25 | share of requests nginx shed with `limit_req` / `limit_conn` |
| `accept_pressure` | 0.25 | "worker_connections are not enough" and "accept() failed" lines against the connections nginx served in the same window |
| `half_open` | 0 (off) | average SYN-RECV sockets ÷ 511, the nginx default listen backlog |
| `accept_queue` | 0 (off) | queued ÷ backlog per listening socket, worst socket in the window |
| `latency` | 0 (off) | 1 − baseline ÷ current: 0 at baseline, 0.5 at 2×, 0.9 at 10× |

`throttle` is kept separate from `http_error` on purpose: nginx writes one error-log
line per rejected request, so a shed 503 is deliberate shedding, not a server failure.
`half_open` is weighted 0 because with a large backlog nginx accepts connections instead
of leaving them in SYN-RECV, so the component stays near zero while the server is
saturated; `accept_pressure` carries that signal. The latency baseline is the median of
the first six windows that had requests, so no application-specific target is needed.
Weights are passed with `--health-weights`.

### Switching rules

In `ips`/`switch` mode the monitor applies the profile named by `--initial-state`
(`default` unless you say otherwise). Each interval scores health over
`--health-window` seconds (10 by default); at or above `--health-threshold` (0.45) it
moves to `restricted`. It leaves `restricted` only after the score falls below
`threshold - --health-hysteresis` (0.10) for `--exit-samples` consecutive samples, which
stops the monitor oscillating at the boundary. Profiles are applied by running
`nginx_manager.py` / `php_manager.py` with
`push --yaml <profile> --host <MANAGER_HOST>`, where `MANAGER_HOST` defaults to
`localhost`; php is reloaded gracefully unless `--restart-php` is given. `PROFILES`
defines `default`, `restricted` and `middle`; `middle` is defined but the switch never
selects it. `--nginx-configs` and `--php-configs` replace the file a state uses
(`restricted=nginx_restricted_gate.conf,restricted=...`), and the monitor exits 2 before
sampling if a named file is not in `--manager-dir`. Each profile is one whole file in `manager/`: nginx profiles are complete
`nginx.conf` texts (`nginx_default.conf`, `nginx_restricted.conf`, `nginx_middle.conf`)
pushed verbatim after `nginx -t` validates them, php profiles are yaml pools
(`php_default.yaml`, `php_restricted.yaml`, `php_middle.yaml`), and
`mariadb_manager.yaml` sits there for the database manager. `runstack.sh` swaps
`nginx_restricted_gate.conf`, `nginx_restricted_perip1.conf` or
`nginx_restricted_joint.conf` over `nginx_restricted.conf` to change which restricted
setting a set of runs uses. Every decision is written to the `switches` table, and every interval —
switch or not — writes one row to `health`, so the score trace is queryable even when no
switch ever happens.

### What lands in the database

| Table | One row per | Columns |
|---|---|---|
| `samples` | probe interval | ts, cpu, mem, sockets, connections, queue (JSON) |
| `http_codes` | interval with logs enabled | totals per bucket, status codes, request_time stats, error count and JSON |
| `switches` | profile decision | ts, stamp, score, from/to state, ok, window, threshold, hysteresis, components |
| `health` | health evaluation (every interval) | ts, stamp, score, cpu, http_error, throttle, accept_pressure, half_open, accept_queue, latency, window, threshold, state, window_requests, sample_count |

Old databases stay usable: the error, queue, throttle, accept_pressure and accept_queue
columns are added on upgrade, and rows written before them existed are left untouched.

```bash
python3 monitor.py --interval 1 --duration 60                       # plain sampling to monitor.db
python3 monitor.py --mode switch --duration 600 --health-threshold 0.5
python3 monitor.py --mode switch --health-weights '{"cpu":0.25,"http_error":0.35,"half_open":0.15,"latency":0.25}'
python3 monitor.py --mode switch --exit-samples 3 --health-hysteresis 0.15
python3 monitor.py --mode switch --initial-state restricted          # start in restricted, let the switch leave
python3 monitor.py --mode switch --nginx-configs restricted=nginx_restricted_perip1.conf
python3 monitor.py --no-http --no-errors                            # cpu, memory and sockets only
python3 monitor.py --duration 30 --db /tmp/smoke.db --ports 80,443
python3 monitor.py --access-filter 'POST|502' --error-log /var/log/nginx/error.log
python3 monitor.py --manager-dir ~/eg/manager --access-log /var/log/nginx/access.log,/var/log/nginx/other.log
```

`Ctrl-C` and `SIGTERM` are handled: the monitor finishes the current sample, commits,
and prints how many samples it took.

---

## traffic/tg.py — the k6 traffic generator

`tg.py` operates k6 on macOS or Ubuntu from the `traffic/` folder, and is what
`update_client.py` keeps in step with the local copy. Run with no arguments it just
reports the k6 version found and how many rows `endpoints.csv` loaded. With `--profile`
it resolves that name to `name`, `name.js`, `k6_name` or `k6_name.js` in `traffic/` or
the current directory, and starts `k6 run` with `--env BASE_URL=<--base-url>`; every
profile reads `BASE_URL` from `__ENV` and keeps its VUs, duration, delays and timeouts as
constants in the `TUNING` block at the top of the file, which `--env` can override.
`--probe` GETs every endpoint in the csv once with urllib and prints status, latency and
type, and a final `N/M responded 200` (status 0 means no response at all). The exit
code is k6's.

| Flag | Default | Meaning |
|---|---|---|
| `--endpoints` | `traffic/endpoints.csv` | csv of paths, types and previous trial stats |
| `--base-url` | `http://192.168.0.186` | host the endpoint paths are joined to |
| `--probe` | off | GET every endpoint once and report status and latency |
| `--profile` | none | k6 profile to run, `.js` and the `k6_` prefix optional |
| `--summarize` | off | write k6's summary json; bare flag means `runs/<profile>_<timestamp>.json`, a value is the exact path |
| `--csv` | none | k6 `--out csv` to this path: one row per metric sample, gzipped if it ends in `.gz` |
| `--aliases` | none | file of source IPs, one per line, passed to k6 as `--local-ips` |
| `--max-aliases` | 0 | use at most this many usable aliases (0 = all of them) |
| `--env` | none | extra `KEY=VALUE` handed to the profile, repeatable (`--env DURATION=3m`) |

### The shipped profiles

| Profile | Shape | Load |
|---|---|---|
| `smoke.js` | 1 VU, 5 requests, 0.5 s apart, 10 s timeout | is the host up at all |
| `browse.js` | 50 VUs for 5 minutes, visits weighted 45% page / 40% wp-json / 10% search / 5% feed, 2–8 s think time, bodies discarded | ~10 req/s of benign browsing |
| `flash.js` | ramps from 0 to 330 VUs over 30 s and holds for `DURATION` (60 s), closed loop, search 40% / page 40% / wp-json 15% / feed 5%, 2–8 s think time | ~65 req/s of benign crowd, above restricted capacity and below default |
| `flash_assets.js` | the `flash.js` crowd, but every HTML page also fetches its same-site CSS, JS and images in one batch, with a per-VU cache | a burst of requests from one IP per visit |
| `ramp.js` | `ramping-arrival-rate` from 10 to 1000 req/s in 10-second steps over half of `DURATION`, then hold, up to 2000 VUs, path `/` | find the ceiling |

`DURATION`, `VUS` and `RISE` are `--env` overrides; the rest are edit-here constants.

### Source IP aliases

`--aliases FILE` reads one address per line (blank lines and everything after `#`
ignored, order preserved, no ranges expanded). Before the run `tg.py` binds a socket to
each address, on both mac and Ubuntu, because k6 can only use a source address the
machine actually owns; anything invalid or unbindable is dropped and printed as skipped.
If nothing in the file is usable, `tg.py` exits 1 and k6 is never started.
`--max-aliases N` keeps the first N usable ones. Without `--aliases`, k6 uses whatever
source address the OS picks.

### Summaries

`--summarize` adds `--summary-export` to the k6 command, creating `runs/` if it is
missing, then prints the headline numbers from that json: requests and their rate,
failed requests and the percentage, checks passed, average/p95/max response time,
iterations, max VUs, and dropped iterations — the last one is the ceiling tell, the
arrival rate asked for more per second than the VUs could carry. `--csv` is the
per-request log the benign profiles use for the crowd/attack split.

```bash
python3 traffic/tg.py                                        # k6 present? endpoints loaded?
python3 traffic/tg.py --probe                                # GET every endpoint once
python3 traffic/tg.py --profile smoke --base-url http://192.168.0.186
python3 traffic/tg.py --profile browse --summarize           # runs/browse_2026-12-04_130000.json
python3 traffic/tg.py --profile flash --csv runs/flash.csv.gz  # one row per request
python3 traffic/tg.py --profile ramp --summarize runs/ramp_ceiling.json
python3 traffic/tg.py --profile ramp --aliases traffic/aliases.txt --max-aliases 20
```

As a library, the same pieces are available without the argument parser:
`TG(base_url=...)`, `check()`, `load_endpoints()`, `probe()`, `load_aliases()`,
`resolve_profile()`, `summary_path()`, `run(profile, env, summary, aliases, csv)`, and
the module-level `usable_ips()`, `read_summary()` and `read_steps()`.

Two things to know before relying on it. The module docstring describes `ramp.js` as
emitting per-step metrics (`step_N_requests`, `step_N_failed`, `step_N_latency`) and a
threshold that makes k6 exit 99; the shipped `ramp.js` defines neither, so the per-step
table that `read_steps()` would print never appears and the exit code is k6's normal one.
`generate()` is also an empty stub.

---

## aliases/aliases.py — build the source-IP pool

`tg.py --aliases` can only use addresses the machine really owns, so this script is what
makes those addresses exist. It adds, removes and checks IP aliases on the client's LAN
interface — `ifconfig <iface> alias` on macOS, `ip addr add/del` on Linux — and works
under root. With no `--iface` it finds the interface carrying the default route
(`route get 8.8.8.8` on macOS, `ip route get 8.8.8.8` on Linux) and prints what it picked;
if that interface does not exist it lists the available ones and exits. Every mode is
given a `--list-file`, the plain one-IP-per-line text file `tg.py` reads.

### Three ways to create aliases

| Mode | Flags | What it does |
|---|---|---|
| Static pool | `--create --start` (plus `--end` or `--count`) | No probing: assigns the contiguous range `start`…`end` and writes it to the list file. The pool is checked against the netmask implied by `--prefix`; if the last address falls outside that network the script stops with an error. |
| From a file | `--create --from-list` | Adds exactly the addresses in `--list-file`, warning if any of them are already on the interface. |
| Legacy probe | `--create` with `--subnet` | Pings every host in the subnet with 64 threads, discards this machine's own addresses and everything in the ARP table, then aliases the first `--share` fraction of the hosts that did not answer. Prints the candidate/taken/free/chosen counts. |

| Flag | Default | Meaning |
|---|---|---|
| `--iface` | auto-detected | Interface to alias |
| `--subnet` | `192.168.0.0/24` | Subnet scanned by the legacy probe mode |
| `--netmask` / `--prefix` | `255.255.240.0` / `--subnet`'s prefix | Alias netmask; `--prefix` wins when both are given |
| `--share` | 0.8 | Fraction of free hosts to alias in probe mode |
| `--timeout` | 0.5 | Per-host ping timeout, seconds |
| `--list-file` | `alias_list.txt` | File written by create, read by destroy and check |
| `--start` / `--end` / `--count` | — / — / 250 | Static pool bounds (`--start` required, `--count` ignored when `--end` is given) |
| `--dry-run` | off | Do the counting and the list file, bind nothing |
| `--verbose` | off | Show the `ifconfig` / `ip` errors instead of swallowing them |

`--destroy` reads the list file and removes every address in it; on Linux it tries both
the given prefix and `/24`, because `ip addr del` fails unless the prefix matches the one
the address was added with. `--check` compares the list against the addresses currently on
the interface and prints `N active / M listed`, with up to 20 missing addresses named.
`--dry-run` still writes the list file for a static pool — it only skips the bind calls.

```bash
sudo python3 aliases/aliases.py --create --start 192.168.16.4 --count 250 --prefix 20
sudo python3 aliases/aliases.py --create --start 192.168.20.4 --end 192.168.20.503 --prefix 20
sudo python3 aliases/aliases.py --create --from-list alias_list_500.txt --prefix 20
sudo python3 aliases/aliases.py --check --list-file alias_list_500.txt
sudo python3 aliases/aliases.py --destroy --list-file alias_list_500.txt
sudo python3 aliases/aliases.py --create --subnet 192.168.0.0/24 --share 0.8   # legacy probe
python3 aliases/aliases.py --create --start 192.168.16.4 --count 250 --dry-run # bounds only

# the two halves together: build the pool, then run k6 from it
sudo python3 aliases/aliases.py --create --start 192.168.16.4 --count 500 --prefix 20 --list-file traffic/aliases.txt
python3 traffic/tg.py --profile ramp --aliases traffic/aliases.txt --max-aliases 100
```

The folder ships the lists the runs used: `alias_list.txt` and `alias_list_500.txt` (500
addresses starting at `192.168.16.4`), `alias_list_250.txt`, `alias_list_100.txt` and
`alias_list_old.txt` (100 addresses starting at `192.168.0.3`, the older probe-based pool).

---

## orch.py — run one experiment end to end

`orch.py` is the orchestrator: `--experiment` picks a function, and each function declares
the hosts it uses and its own health dict (window, threshold, hysteresis, exit_samples,
weights). The available experiments are `smoke`, `benign`, `flash`, `ramp`, `blended`,
`blended_flash`, `waves` and `waves_flash`; `smoke` monitors only, the rest run the switch.
`blended` and `waves` are staggered — the crowd runs on `sb`, the ramp starts on `olds`
after a delay — and a host that fails before a delayed run starts stops the experiment.

| Flag | Default | Meaning |
|---|---|---|
| `--experiment NAME` | — | one of the eight above; `--list` prints them |
| `--base-url` | `http://192.168.0.186` | handed to `tg.py` as k6's `BASE_URL` |
| `--host HOST` | the experiment's hosts | repeatable; can only narrow, never add |
| `--timeout SECONDS` | 120 | allowed wall time per ssh run |
| `--aliases FILE` | none | file of source IPs passed to `tg.py` on every host |
| `--max-ramp-aliases N` | 0 | alias cap for the runs on `olds` (0 = all) |
| `--max-browse-aliases N` | 0 | alias cap for the runs on `sb` |
| `--max-aliases N` | 0 | fallback cap for a host whose specific cap is 0 |
| `--grace SECONDS` | 30 | wait after starting the monitor before traffic starts |
| `--monitor-interval SECONDS` | 1 | monitor probe interval |
| `--monitor-db PATH` | `~/eg/monitor_runs/<experiment>_<stamp>.db` | server-side database |
| `--switch-behavior` | `auto` | `default` and `restricted` freeze the switch; `auto_restricted` starts in restricted and lets health leave it |
| `--nginx-configs` | "" | which conf each state uses, as `state=file` pairs: `restricted=nginx_restricted_gate.conf`. Empty keeps `manager/` as it is |
| `--php-configs` | "" | the same for the php pool yamls |
| `--reps N` | 1 | run the experiment N times, each rep in `results/<experiment>_<stamp>/rep<N>/` |
| `--rep-delay SECONDS` | 30 | pause between reps |
| `--dry-run` | off | report the plan, run nothing |

Every run goes through the same ten stages: announce the hosts, push `traffic/` with
`update_client.py`, push `monitor.py` and `manager/` with `update_server.py`, check each
host's k6 and traffic folder, ask `tg.py` how many aliases each host can bind, start
`monitor.py` on the server in `switch` mode, wait the grace period, run the profiles over
ssh, stop the monitor, pull the databases and k6 summaries, then run `analysis.py` on the
folder. `--switch-behavior default` or `restricted` replaces only `threshold`,
`hysteresis` and `exit_samples`, so the switch never moves; the weights and window stay
the experiment's own. Benign profiles also get a k6 `--csv` per-request log. When it ends,
the run folder holds `run.json` (settings, schedule, alias caps, per-host exit codes and
elapsed time), `monitor.db`, `monitor.log`, `analysis.txt`, one log per host run, and each
k6 summary json. Exit code is 0 only when every host succeeded.

```bash
python3 orch.py --list
python3 orch.py --experiment flash --aliases aliases.txt --max-ramp-aliases 200
python3 orch.py --experiment waves_flash --aliases aliases.txt --switch-behavior restricted
python3 orch.py --experiment waves_flash --reps 3 --rep-delay 10   # rep1, rep2, rep3 in one folder
python3 orch.py --experiment flash --nginx-configs restricted=nginx_restricted_gate.conf
python3 orch.py --experiment smoke --dry-run                        # plan only
```

---

## runstack.sh — the full rep stack

`bash runstack.sh` runs the whole set of variants (~9 h with `REPS=3`, `DELAY=10 s`);
`bash runstack.sh joint` runs only the joint sets, which need the `gate_*` sets already in
`results/`. Every set is run with `--aliases aliases.txt`, the file each host keeps in its
own traffic folder. Three restricted settings are used by copying one conf over
`manager/nginx_restricted.conf` before its sets run — `gate` (10 r/s per IP plus the 30 r/s
gate), `perip1` (1 r/s per IP, no gate) and `joint` (the setting
`explorer/explore.py` writes to `explorer/results/nginx_restricted_joint.conf`).
`orch.py --nginx-configs restricted=<file>` names the same setting without copying a
conf, but the stack still swaps files today. Each set runs `restricted`, `default` and
`auto`, plus `auto_restricted` for a couple of wave sets;
`default` runs once per traffic setting and the `perip1_*` and `joint_*` sets reuse it. At
the end, or on Ctrl-C, the trap puts the gate conf back. Every run's folder is moved into
`results/<set>/` when it finishes, which is the layout `explorer/explore.py` reads.

```bash
bash runstack.sh              # gate, perip1 and joint sets
bash runstack.sh joint        # only the joint sets
```

---

## explorer/ — replay a run and pick the nginx knobs

`explorer/` answers a question the monitor cannot: given the trace a run produced, which
nginx limits would have kept the benign crowd served. It fits nothing and uses no neural
net; it replays the recorded trace against a candidate setting.

`explorer/knobs.py` is the model, `explorer/explore.py` the driver, and
`explorer/milp.md` the formulation written out symbol by symbol.

### The trace and the split

The traffic is a **default** run (no limits), so the trace is what arrived rather than
what got through. `trace()` reads `monitor.db` and gives one row per non-overlapping
health window: request rate, average response time, and the peak established connections.
Each window is split into crowd and attack:

```
crowd   b_t = min(rate_t, B),  B = median rate over the run (the waves take less than
                              half the time, so the median is the crowd's rate)
attack  a_t = rate_t - b_t     (0 in a run without ramp, where it is noise)
```

The crowd and attack source counts come from `run.json`: the alias cap of the host that
ran the benign profile (`n_c`) and of the host that ran ramp (`n_a`).

### The knobs

| Knob | nginx directive | Notes |
|---|---|---|
| `r` | `limit_req_zone $binary_remote_addr ... rate=r r/s` | per-IP rate |
| `rb` | `limit_req ... burst=rb nodelay` | per-IP burst |
| `h` | `limit_req_zone $host ... rate=h r/s` | the gate: the whole host |
| `hb` | `limit_req zone=... burst=hb` | gate burst |
| `c` | `limit_conn ... c` | concurrent requests per IP |

A knob at the top of its range (1000) means off. `pm.max_children` is not a knob: it
needs a php-fpm restart, so it stays the profile's value and enters only through the
backend capacity `C` (`--capacity`, 57 r/s by default).

### The linear model (the MILP)

Per window, one source's allowance is `min(r, c / R0)` — `limit_conn` caps a source at
`c` concurrent requests, which is `c / R0` per second by Little's law, `R0` being the
crowd's response time at low load — and the gate's allowance is `h` alone. Burst does not
enter these equations at all: a bucket of `rb` requests refills only while the source is
under its rate, so under sustained load it adds nothing per window. Every max() is exact
with binaries, so the shed per window is linear:

```
Sb = max(0, b - n_c * allowance)          crowd shed by the per-IP limits
Sa = max(0, a - n_a * allowance)          attack shed by the per-IP limits
G  = max(0, b - Sb + a - Sa - gate)       shed by the gate
O  = max(0, admitted - C)                 backend overload
```

Target: mean crowd shed share `(Sb + G * b / rate) / b <= --benign` (0.05). Objective:
minimise the mean share `(O + G) / rate` — gate shed and backend overload fall on crowd
and attack alike, while a per-IP cut that lands only on attack sources costs nothing —
with a tie-break toward looser limits. `solve()` answers one trace and delegates to
`solve_joint()`, which picks one setting for many traces at once (shared knobs, each trace
keeps its own target, the objective averages over traces). `explore.py` scores every
candidate — the fixed settings and the MILP answer — with `replay()`, the same equations
without the binaries. The ranges are `r`, `h` and `c` from 1 to 1000 and `rb` from 5 to 50,
with `hb` fixed at 0; since the model cannot see burst, the tie-break pushes `rb` to its
lower bound 5, the value the gate and perip1 profiles use.

### The simulator (retired)

`simulate()` replays the trace window by window with token buckets: per-IP buckets of
rate `r` and size `rb`, the `limit_conn` cap `c / R` per source, the gate as a bucket of
rate `h` with a queue of `hb`, then php at `C` r/s with a 500 listen backlog. The crowd
is closed loop — `U = B * (Z + R0)` users, each sending one request per think time plus
response time — so a slow server gets fewer crowd requests, as the real k6 crowd does. A
request fails when it is rejected or waits past the 10 s client timeout.
`grid_search()` scores a grid of settings with it and `refine_bursts()` uses it to choose
the bursts for the MILP's `r`, `h` and `c`. `knobs.py` on its own prints both models side
by side; `explore.py` does not use the simulator, it is kept for cross-checking the linear
answer.

### Running it

```bash
python3 explorer/explore.py results/perip1_nat20                    # one set
python3 explorer/explore.py --all                                   # every set under results/
python3 explorer/explore.py --all --benign 0.05 --capacity 57
python3 explorer/explore.py --all --out /tmp/knobs_out              # another output folder
python3 explorer/knobs.py results/perip1_nat20                      # the model on one set
```

For every set folder `runstack.sh` and `orch.py` write, `explore.py` takes the default
run's trace as the traffic, solves the MILP, and replays the fixed settings
(`default`, `gate`, `perip1`, `joint`) next to the MILP answer, showing the crowd success
each run really measured beside the prediction. A run folder holding `rep1..repN`
(`orch.py --reps`) is replayed rep by rep and reported as mean ± sd, with the MILP answer
as each distinct setting and how many reps chose it. A set without a default run
(`perip1_*` and `joint_*` reuse `gate_*`'s default runs) takes its trace from that set.

Output, in `--out` (default `explorer/results/`):

| File | Contents |
|---|---|
| `knobs.txt` | the text table, also printed |
| `settings.txt`, `.tex`, `.pdf` | per set, every setting's knob values with its predicted and measured success |
| `knobs.tex`, `knobs.pdf` | booktabs table, compiled when pdflatex is available |
| `predicted.pdf`, `predicted.png` | crowd success per setting per set: predicted (solid), measured where it ran (hatched) |
| `calibration.pdf`, `calibration.png` | predicted against measured crowd success for the settings that ran, with sd error bars when there are reps |
| `nginx_restricted_joint.conf` | the joint setting as an nginx profile, ready for `manager/` |

`runstack.sh` then validates the answer by running the `joint_*` sets: the joint setting
is copied over `manager/nginx_restricted.conf` as the restricted profile on the traffic of
the matching `gate_*` set.
