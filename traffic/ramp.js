/**
 * ramp.js - requests/sec climb from MIN_RPS to MAX_RPS over half of DURATION, then
 * hold at MAX_RPS for the other half and stop.
 *
 * python3 tg.py --profile ramp
 *
 * Requests use throw: true and are caught, so a timeout does not print a
 * "Request Failed" warning line; it is still counted in http_reqs,
 * http_req_failed and the checks.
 *
 * TUNING PARAMETERS
 *   MIN_RPS 10, MAX_RPS 2000, MIN_VUS 1, MAX_VUS 2000, DURATION_MINUTES 1,
 *   STEP_SECONDS 10, TIMEOUT 10000 (ms), PATH '/'
 *   __ENV.DURATION (seconds) overrides DURATION_MINUTES, so
 *   python3 tg.py --profile ramp --env DURATION=30 runs a 30 second ramp.
 */

import http from 'k6/http';
import { check } from 'k6';

const BASE_URL = __ENV.BASE_URL || 'http://192.168.0.186';
const MIN_RPS = 10;
const MAX_RPS = 1000;
const MIN_VUS = 1;
const MAX_VUS = 2000;
const DURATION_MINUTES = 1;
// tg.py --env DURATION=30 makes a 30 second ramp; without it the constant above is
// used. Number() rejects a value like "30s", so pass plain seconds.
const DURATION = Number(__ENV.DURATION) || DURATION_MINUTES * 60;
const RAMP_SECONDS = Math.floor(DURATION / 2);
const HOLD_SECONDS = Math.floor(DURATION / 2);
// 10 s steps for the full-length ramp, shorter steps for a short wave so the
// climb still has more than one step.
const STEP_SECONDS = Math.max(1, Math.min(10, Math.floor(RAMP_SECONDS / 3)));
const TIMEOUT = 10000;
const PATH = '/';

const STEPS = Math.max(1, Math.floor(RAMP_SECONDS / STEP_SECONDS));

export const options = {
  scenarios: {
    ramp: {
      executor: 'ramping-arrival-rate',
      startRate: MIN_RPS,
      timeUnit: '1s',
      preAllocatedVUs: MIN_VUS,
      maxVUs: MAX_VUS,
      stages: [
        ...Array.from({ length: STEPS }, (_, i) => ({
          target: Math.round(MIN_RPS + (MAX_RPS - MIN_RPS) * (i + 1) / STEPS),
          duration: `${STEP_SECONDS}s`,
        })),
        { target: MAX_RPS, duration: `${HOLD_SECONDS}s` },
      ],
    },
  },
  discardResponseBodies: true,
};

// getQuiet is http.get with throw: true: k6 raises an error instead of logging a
// "Request Failed" warning for every timeout, and we turn that error into null.
// The request is still recorded in http_reqs and http_req_failed.
function getQuiet(url) {
  try {
    return http.get(url, { timeout: TIMEOUT, throw: true });
  } catch (err) {
    return null;
  }
}

export default function () {
  const res = getQuiet(BASE_URL + PATH);
  check(res, { 'status is 200': (r) => Boolean(r) && r.status === 200 });
}
