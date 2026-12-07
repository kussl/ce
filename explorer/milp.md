---
title: "The joint MILP (explorer/knobs.py, solve_joint)"
geometry: margin=2.2cm
fontsize: 10pt
header-includes:
  - \usepackage{amsmath}
---

It picks one nginx setting for every recorded scenario at once. The traffic comes from
default runs (no limits), so it is the traffic that arrived, not what got through.

Render: `pandoc explorer/milp.md -o explorer/milp.pdf`

# 1. Index sets

| Symbol | Meaning | Range |
|--|----------|-----|
| $s$ | a scenario: one default run's trace (one rep of one experiment) | $s = 1, \dots, S$ |
| $t$ | a health window of scenario $s$ (non-overlapping) | $t = 1, \dots, T_s$ |

$S$ is the number of traces (13 now). $T_s$ is the number of windows in trace $s$.

# 2. Data (known numbers)

| Symbol | Meaning | Unit | Range / source |
|--|---------|--|-------|
| $C$ | backend capacity: requests php serves per second | r/s | $C > 0$; 57 (5 php workers) |
| $P$ | allowed mean share of crowd requests the limits cut | fraction | $0 \le P \le 1$; 0.05 |
| $W$ | length of a health window | s | $W > 0$; 5 |
| $N_s$ | crowd source IPs in scenario $s$ | IPs | integer, $N_s \ge 1$ (alias cap of the benign host) |
| $K_s$ | attack source IPs in scenario $s$ | IPs | integer, $K_s \ge 0$ (alias cap of the ramp host; 0 without attack) |
| $X_{s,t}$ | total request rate in window $t$ | r/s | $X_{s,t} > 0$ (window requests / $W$) |
| $\bar{B}_s$ | crowd baseline rate: median of $X_{s,t}$ over $t$ | r/s | $\bar{B}_s > 0$ |
| $B_{s,t}$ | crowd rate in window $t$: $\min(X_{s,t}, \bar{B}_s)$ | r/s | $0 < B_{s,t} \le X_{s,t}$ |
| $A_{s,t}$ | attack rate in window $t$: $X_{s,t} - B_{s,t}$, or 0 when $K_s = 0$ | r/s | $A_{s,t} \ge 0$ |
| $R_s$ | crowd response time at low load: median request time over windows with $A_{s,t} < 0.1\,\bar{B}_s$ | s | $R_s > 0$ |
| $M$ | a large constant ("big M") | r/s | $4\,\big(\max X + \max(N, K, 1)\,(1000 + 1000/\min R) + 1000\big)$ |

# 3. Decision variables (the knobs)

| Symbol | Meaning | nginx directive | Range |
|--|------|---------|------|
| $r$ | per-IP request rate | `limit_req_zone $binary_remote_addr ... rate=r` | integer, $1 \le r \le 1000$ |
| $b$ | per-IP burst | `limit_req ... burst=b nodelay` | integer, $5 \le b \le 50$ |
| $h$ | gate: total request rate for the host | `limit_req_zone $host ... rate=h` | integer, $1 \le h \le 1000$ |
| $c$ | concurrent requests per IP | `limit_conn ... c` | integer, $1 \le c \le 1000$ |

1000 means "off": no trace comes near 1000 r/s. The burst $b$ does not enter any
constraint: under sustained load a burst bucket stays empty, so it adds nothing per
window. The objective pushes it to its lower bound, 5 (the value the gate and perip1
profiles use). The gate burst is fixed at 0.

# 4. Auxiliary variables

Per scenario $s$:

| Symbol | Meaning | Range |
|--|----------|-----|
| $L_s$ | allowance: the most requests per second one source IP gets through | real, $L_s \ge 0$ |
| $y_s$ | which limit binds: 0 = rate $r$, 1 = limit_conn | binary, $y_s \in \{0, 1\}$ |

Per scenario $s$ and window $t$ (all rates in r/s):

| Symbol | Meaning | Range |
|--|----------|-----|
| $U_{s,t}$ | crowd requests cut by the per-IP limits | real, $\ge 0$ |
| $V_{s,t}$ | attack requests cut by the per-IP limits | real, $\ge 0$ |
| $G_{s,t}$ | requests cut by the gate (crowd and attack together) | real, $\ge 0$ |
| $O_{s,t}$ | overload: requests let through beyond capacity $C$ | real, $\ge 0$ |
| $u_{s,t}, v_{s,t}, g_{s,t}$ | binaries that make $U$, $V$, $G$ exact | binary, $\{0, 1\}$ |

# 5. The model

Read every $\max(0, \cdot)$ as "how much is over the limit, or 0".

**Allowance per IP.** limit_conn caps one IP at $c$ requests in flight. Each request
takes about $R_s$ seconds, so $c$ requests in flight allow $c / R_s$ requests per
second (Little's law). The tighter of the two limits wins:
$$
L_s = \min\!\left(r,\ \frac{c}{R_s}\right)
$$

**Per-IP cut.** All crowd IPs are alike and so are all attack IPs, so each class
shares its traffic evenly over its IPs:
$$
U_{s,t} = \max\!\left(0,\ B_{s,t} - N_s L_s\right), \qquad
V_{s,t} = \max\!\left(0,\ A_{s,t} - K_s L_s\right) \quad (V_{s,t} = 0 \text{ when } K_s = 0)
$$

**Gate cut.** What passed the per-IP limits and is over the host rate:
$$
G_{s,t} = \max\!\left(0,\ B_{s,t} - U_{s,t} + A_{s,t} - V_{s,t} - h\right)
$$

**Overload.** What passed both limits and is over capacity:
$$
O_{s,t} \ge B_{s,t} + A_{s,t} - U_{s,t} - V_{s,t} - G_{s,t} - C, \qquad O_{s,t} \ge 0
$$

**Crowd target, one per scenario.** The gate cuts crowd and attack in proportion to
their rates, so the crowd's part of $G_{s,t}$ is $G_{s,t} B_{s,t} / X_{s,t}$. The mean
share of the crowd cut over the windows stays at or below $P$:
$$
\frac{1}{T_s} \sum_{t=1}^{T_s} \left( \frac{U_{s,t}}{B_{s,t}} + \frac{G_{s,t}}{X_{s,t}} \right) \le P
\qquad \text{for every } s
$$

**Objective.** Minimize the mean share of traffic hurt by the gate or by overload.
The gate and overload fall on crowd and attack alike. A per-IP cut that lands on the
attack costs nothing, so $V$ is not in the objective. Each scenario counts equally,
whatever its length.

The hurt share of window $t$ in scenario $s$:
$$
H_{s,t} = \frac{O_{s,t} + G_{s,t}}{X_{s,t}}
$$
The damage of scenario $s$, the mean hurt share over its windows:
$$
D_s = \frac{1}{T_s} \sum_{t=1}^{T_s} H_{s,t}
$$
The objective, the mean damage over the scenarios:
$$
\min\ \ \frac{1}{S} \sum_{s=1}^{S} D_s
$$

Where:

- $H_{s,t}$: share of window $t$'s traffic that was cut by the gate or overloaded the
  backend, between 0 and 1.
- $D_s$: damage of scenario $s$, between 0 and 1.
- $O_{s,t}$, $G_{s,t}$, $X_{s,t}$: overload, gate cut and total rate of window $t$ (r/s).
- $S$: number of scenarios; $T_s$: number of windows in scenario $s$.

Note on the implementation: settings that reach the same objective are broken
by a tiny extra term in the code (`solve_joint` in `knobs.py`, weights of at most
$10^{-6}$): it prefers the loosest limits (highest $r$, $h$, $c$) and the smallest
burst $b$. It never changes which setting is best, only which of several equally
good ones is returned.

# 6. Making min and max linear (what the solver sees)

**Each max**, for example $U = \max(0, E)$ with $E = B - N L$, uses the binary $u$:
$$
\begin{aligned}
U &\ge E, & U &\ge 0, \\
U &\le E + M (1 - u) \quad (u = 1:\ U = E), & U &\le M u \quad (u = 0:\ U = 0).
\end{aligned}
$$
The same pattern applies to $V$ with $v$ and to $G$ with $g$.

**The min**, $L = \min(r, c/R)$, uses the binary $y$:
$$
\begin{aligned}
L &\le r, & L &\le c / R, \\
L &\ge r - M y \quad (y = 0:\ L = r), & L &\ge c/R - M (1 - y) \quad (y = 1:\ L = c/R).
\end{aligned}
$$

Solver: scipy `milp` (HiGHS), time limit 300 s.

# 7. What the model leaves out

- Bursts (see section 3).
- The crowd's reaction: a slower server gets fewer crowd requests (closed loop).
  The model replays the default run's rates as they were.
- The time requests wait in queues. A request is either cut, served, or overload.
- `pm.max_children`: it needs a php-fpm restart, so it stays the default value and
  enters only through $C$.
