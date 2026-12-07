"""Digest: turns the files in a run folder into one short summary.

Run folders are results/<experiment>_<timestamp>/, or
results/<experiment>_<timestamp>/rep<N>/ when the experiment was repeated with
--reps. Each folder holds run.json, monitor.db, monitor.log, analysis.txt and the
pulled k6 summary json and csv files.

Everything the digest reads comes from the monitor db: the server-side probes, not
the k6 client numbers.

Digest(db_path).learn() fits one ReLU MLP, one output per health component, on one
run's monitor.db, splitting the run by time. .predict() turns a feature row into a
component vector, and .report() prints the fit quality and the held-out tail
predicted against the truth.
"""

import bisect
import json
import sqlite3

import numpy as np
from sklearn.metrics import mean_absolute_error, r2_score
from sklearn.neural_network import MLPRegressor
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

# Components the score is built from, in the order the health table stores them.
# Measured across the 16 runs collected so far: cpu, http_error, accept_queue and
# latency all move; throttle fires in 6 of 16 runs; half_open peaks at 0.02; and
# accept_pressure is 0.000 in every db, because nginx never logged an accept
# failure, so it has no signal to learn from yet.
COMPONENTS = (
    "cpu",
    "http_error",
    "throttle",
    "accept_pressure",
    "half_open",
    "accept_queue",
    "latency",
)

# The states the switch can actually put the server in. middle is in PROFILES but no
# switch rule selects it, so it is not an input column until the switch can use it.
STATES = ("default", "restricted")

# An open connection carrying no traffic is idle, not loaded. Capping the ratio stops
# a dead sample with 1501 keep-alive sockets from becoming an outlier the scaler
# cannot place. 10 s is the value tested on all 19 collected runs: uncapped the ratio
# is 20 times worse, and 5 s, 20 s and 60 s are all worse than not using the column.
MAX_CONN_SECONDS = 10.0

# Inputs, in order.
#   rate          window_requests / window. The strongest input: in the runs where
#               throttle fires, r(rate, throttle) is 0.89-0.97, and r(rate,
#               http_error) is above 0.9.
#   state_*      one hot over STATES. Only 3 of the 16 runs collected so far had the
#               switch fire, so this column is dead in the rest.
#   cpu_2nd_max  second busiest core over 100. The median core hides one hot core;
#               the second highest is what latency and accept queue respond to.
#   conn_per_rate connections divided by the request rate, so it reads as the seconds
#               a connection stays open. 300 sockets at 500 req/s is 0.6 s, 300
#               sockets at 1 req/s is 300 s: the keep-alive tail that fools the net
#               after a wave ends. It replaces the raw connection count, which on its
#               own reads as load even when no traffic is arriving. It is still the
#               only input that can drive accept_pressure, which happens when ESTAB
#               reaches the nginx worker_connections limit.
#   *_lag1     the same measure from the previous interval. The net has no memory,
#               so it cannot see a drop: rate 2 req/s with 1501 connections still
#               open looks like a loaded server. The lag columns are the only way
#               it can. They are raw probe values one interval back, never a
#               component from the previous interval.
FEATURES = (
    "rate",
    "state_default",
    "state_restricted",
    "cpu_2nd_max",
    "conn_per_rate",
    "rate_lag1",
    "connections_lag1",
    "queue_ratio_lag1",
)

# Default Health weights, so a predicted component vector can be turned into a
# predicted score the same way monitor.py does.
SCORE_WEIGHTS = {"cpu": 0.25, "http_error": 0.25, "throttle": 0.25,
                 "accept_pressure": 0.25, "half_open": 0.0, "accept_queue": 0.0}

DEFAULT_TEST_SPLIT = 0.2

# 201 training rows do not support 64x32: that net memorised the run (train mae
# 0.0121, test mae 0.1176). 16x8 with a stronger L2 penalty generalises.
NET = (16, 8)
ALPHA = 1e-2


class Digest:
    """Build the digest of one run folder."""

    # lbfgs stopped at 1000 iterations on the longer runs, so the fit was cut off.
    MAX_ITER = 3000

    def __init__(self, run_folder):
        """run_folder is the run directory, or its monitor.db path directly."""
        self.db_path = run_folder
        self.model = None
        self.x = np.empty((0, len(FEATURES)), dtype=float)
        self.y = np.empty((0, len(COMPONENTS)), dtype=float)
        self.split = 0
        self.stamps = []
        self.test_fraction = DEFAULT_TEST_SPLIT
        self.metrics = []

    @staticmethod
    def _second_largest(values):
        """The second highest value in values, 0.0 when there is nothing to rank."""
        if not values:
            return 0.0
        if len(values) == 1:
            return float(values[0])
        return float(sorted(values, reverse=True)[1])

    @staticmethod
    def _json(row, column, default):
        """Read one json column of a sqlite row, falling back to default."""
        try:
            value = json.loads(row[column] or "")
        except (TypeError, ValueError, KeyError):
            return default
        return value if value else default

    @staticmethod
    def _nearest_probe(probe_ts, probe_rows, ts):
        """The samples row closest in time to ts, or None if there is no sample."""
        if not probe_ts:
            return None
        index = bisect.bisect_left(probe_ts, ts)
        best = None
        for candidate in (index - 1, index):
            if 0 <= candidate < len(probe_ts):
                if best is None or abs(probe_ts[candidate] - ts) < abs(probe_ts[best] - ts):
                    best = candidate
        return probe_rows[best] if best is not None else None

    def training_arrays(self):
        """Return (X, y) read from this run's monitor.db, as numpy arrays.

        One row per health sample, oldest first. A health row with no probe sample
        next to it gets 0.0 for the probe features. A db with no health rows (a smoke
        run, where the monitor only samples) gives two empty arrays. The lag columns
        of the first sample repeat its own values, since there is no earlier interval.
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            health = conn.execute(
                "SELECT ts, stamp, state, window, window_requests, "
                + ", ".join(COMPONENTS)
                + " FROM health ORDER BY ts"
            ).fetchall()
            probes = conn.execute(
                "SELECT ts, cpu, connections, queue FROM samples ORDER BY ts"
            ).fetchall()
        finally:
            conn.close()

        if not health:
            return self.x, self.y

        probe_ts = [float(row["ts"]) for row in probes]

        x_rows = []
        y_rows = []
        stamps = []
        prev_rate = prev_connections = prev_ratio = None
        for row in health:
            window = float(row["window"] or 0.0)
            rate = float(row["window_requests"] or 0) / window if window > 0 else 0.0
            state = (row["state"] or "default").strip().lower()
            one_hot = [1.0 if state == name else 0.0 for name in STATES]

            probe = self._nearest_probe(probe_ts, probes, float(row["ts"]))
            if probe is None:
                cores, connections, queue = [], {}, {}
            else:
                cores = self._json(probe, "cpu", [])
                connections = self._json(probe, "connections", {})
                queue = self._json(probe, "queue", {})

            connections_total = (float(connections.get("established", 0))
                                 + float(connections.get("time_wait", 0)))
            ratio = float(queue.get("ratio", 0.0))
            conn_seconds = min(connections_total / max(rate, 1.0), MAX_CONN_SECONDS)

            x_rows.append(
                [rate]
                + one_hot
                + [self._second_largest(cores) / 100.0,
                   conn_seconds,
                   rate if prev_rate is None else prev_rate,
                   connections_total if prev_connections is None else prev_connections,
                   ratio if prev_ratio is None else prev_ratio]
            )
            prev_rate, prev_connections, prev_ratio = rate, connections_total, ratio
            y_rows.append([float(row[name] or 0.0) for name in COMPONENTS])
            stamps.append(row["stamp"])

        self.stamps = stamps

        self.x = np.asarray(x_rows, dtype=float)
        self.y = np.asarray(y_rows, dtype=float)
        return self.x, self.y

    def learn(self, test_fraction=DEFAULT_TEST_SPLIT, verbose=True):
        """Fit one ReLU MLP, one output per component, on this run.

        test_fraction is the tail of the run held out. The rows are a time series, so
        the split is by time, never random. StandardScaler is fitted on the training
        rows only, so rate (0-1000) and connections (0-1500) do not dwarf the state
        columns.

        Returns (model, metrics). metrics is one dict per component with the test mae,
        R2, bias, mean and max. Returns (None, []) when the db has too few rows.
        """
        if not 0.0 < test_fraction < 1.0:
            raise ValueError("test_fraction must be between 0 and 1")

        x, y = self.training_arrays()
        total = len(x)
        if total < 10:
            if verbose:
                print(f"{self.db_path}: only {total} health rows, not enough to train")
            return None, []

        self.test_fraction = test_fraction
        self.split = int(total * (1.0 - test_fraction))
        x_train, x_test = x[:self.split], x[self.split:]
        y_train, y_test = y[:self.split], y[self.split:]

        self.model = Pipeline(
            [
                ("scale", StandardScaler()),
                (
                    "mlp",
                    MLPRegressor(
                        hidden_layer_sizes=NET,
                        activation="relu",
                        solver="lbfgs",
                        alpha=ALPHA,
                        max_iter=self.MAX_ITER,
                        random_state=0,
                    ),
                ),
            ]
        )
        self.model.fit(x_train, y_train)

        train_pred = self.model.predict(x_train)
        test_pred = self.model.predict(x_test)

        self.metrics = []
        for index, name in enumerate(COMPONENTS):
            truth = y_test[:, index]
            pred = test_pred[:, index]
            if np.ptp(truth) == 0:
                # Nothing to explain: the component never moved in the test window.
                self.metrics.append({"component": name, "mae": 0.0, "r2": None,
                                    "bias": 0.0, "mean": float(truth.mean()),
                                    "max": float(truth.max()), "n": len(truth)})
                continue
            self.metrics.append({
                "component": name,
                "mae": float(mean_absolute_error(truth, pred)),
                "r2": float(r2_score(truth, pred)),
                "bias": float(np.mean(pred - truth)),
                "mean": float(truth.mean()),
                "max": float(truth.max()),
                "n": len(truth),
            })

        self.train_mae = float(mean_absolute_error(y_train, train_pred))
        self.test_mae = float(mean_absolute_error(y_test, test_pred))
        self.test_rows = [(self.stamps[self.split + i], x[self.split + i], y[self.split + i])
                          for i in range(total - self.split)]
        self.test_pred = test_pred

        if verbose:
            self.report()

        return self.model, self.metrics

    def predict(self, features):
        """Predict the health components of one feature row.

        features is either a sequence in FEATURES order, a dict keyed by FEATURE name
        (missing features are 0.0), or an (n, len(FEATURES)) array. The prediction is
        clamped to [0, 1] because every component is clamped in monitor.py.

        Returns a dict of component name -> value for one row, or a list of such dicts
        for an array of rows.
        """
        if self.model is None:
            raise RuntimeError("learn() must be called before predict()")

        if isinstance(features, dict):
            features = [float(features.get(name, 0.0)) for name in FEATURES]

        rows = np.asarray(features, dtype=float)
        if rows.ndim == 1:
            rows = rows.reshape(1, -1)
        if rows.shape[1] != len(FEATURES):
            raise ValueError(f"expected {len(FEATURES)} features, got {rows.shape[1]}")

        preds = np.clip(self.model.predict(rows), 0.0, 1.0)
        dicts = [dict(zip(COMPONENTS, [float(v) for v in row])) for row in preds]
        return dicts[0] if len(dicts) == 1 else dicts

    @staticmethod
    def score(components):
        """Turn a component dict into a score with the default monitor weights."""
        total = sum(SCORE_WEIGHTS.get(name, 0.0) for name in components)
        if total <= 0:
            return 0.0
        return sum(components[name] * SCORE_WEIGHTS.get(name, 0.0)
                   for name in components) / total

    def report(self, tail_every=10):
        """Print the fit, the input scaling, the per-component quality and the tail."""
        if self.model is None:
            print(f"{self.db_path}: not trained")
            return None

        scaler = self.model.named_steps["scale"]
        total = len(self.x)
        states = {name: int(self.x[:, 1 + i].sum()) for i, name in enumerate(STATES)}

        print(f"run {self.db_path}")
        print(f"  samples {total}: train {self.split}, test {total - self.split} "
              f"(last {self.test_fraction} by time)")
        print(f"  states: " + ", ".join(f"{name} {states[name]}" for name in STATES))

        print(f"  {'feature':>13} {'raw min':>9} {'raw max':>9} "
              f"{'scale mean':>10} {'scale std':>10}")
        for index, name in enumerate(FEATURES):
            column = self.x[:self.split, index]
            print(f"  {name:>13} {column.min():>9.4f} {column.max():>9.4f} "
                  f"{scaler.mean_[index]:>10.4f} {scaler.scale_[index]:>10.4f}")

        print(f"  {'component':>15} {'n':>4} {'test mae':>9} {'test R2':>8} "
              f"{'bias':>8} {'test mean':>9} {'test max':>9}")
        for row in self.metrics:
            r2 = "n/a" if row["r2"] is None else f"{row['r2']:>8.3f}"
            print(f"  {row['component']:>15} {row['n']:>4} {row['mae']:>9.4f} {r2:>8} "
                  f"{row['bias']:>8.4f} {row['mean']:>9.4f} {row['max']:>9.4f}")

        # The score is what the switch acts on, so its error matters more than the
        # error of any single component.
        actual = [self.score(dict(zip(COMPONENTS, self.y[self.split + i])))
                  for i in range(total - self.split)]
        pred = [self.score(dict(zip(COMPONENTS, self.test_pred[i])))
                for i in range(total - self.split)]
        score_mae = float(np.mean([abs(a - p) for a, p in zip(actual, pred)]))
        score_max = float(np.max([abs(a - p) for a, p in zip(actual, pred)]))
        print(f"  score  actual mean {np.mean(actual):.3f}  predicted mean "
              f"{np.mean(pred):.3f}  mae {score_mae:.3f}  worst error {score_max:.3f}")
        print(f"  overall component mae train {self.train_mae:.4f}, test {self.test_mae:.4f}")

        print(f"  test tail, every {tail_every}th sample")
        print(f"  {'stamp':>19} {'rate':>7} {'prev':>7} {'cpu2':>5} {'sec':>5} {'pconn':>6} "
              f"{'score':>6} {'pred':>6} {'worst component error':>32}")
        for i in range(0, total - self.split, tail_every):
            stamp, features, truth = self.test_rows[i]
            predicted = self.predict(features)
            errors = [(abs(predicted[name] - truth[j]), name, truth[j], predicted[name])
                      for j, name in enumerate(COMPONENTS)]
            worst = max(errors)
            print(f"  {stamp:>19} {features[0]:>7.1f} {features[5]:>7.1f} "
                  f"{features[3]:>5.2f} {features[4]:>5.1f} {features[6]:>6.0f} "
                  f"{self.score(dict(zip(COMPONENTS, truth))):>6.3f} "
                  f"{self.score(predicted):>6.3f} "
                  f"{worst[1]:>12} {worst[2]:.3f} -> {worst[3]:.3f} "
                  f"(|{worst[0]:.3f}|)")

        return {"run": self.db_path, "samples": total, "test_mae": self.test_mae,
                "score_mae": score_mae, "metrics": self.metrics}
