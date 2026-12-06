"""Time-series smoothing filters (2-state constant-velocity Kalman filter)."""

from __future__ import annotations

import numpy as np


def kalman_filter_1d(
    timestamps: np.ndarray,
    values: np.ndarray,
    process_noise: float = 500.0,
    measurement_noise: float = 4.0,
) -> np.ndarray:
    """Apply a 2-state (value, rate) Kalman filter over possibly irregular timestamps.

    Parameters
    ----------
    timestamps:
        Monotonically non-decreasing timestamp array in seconds.
    values:
        1D array of measured telemetry samples.
    process_noise:
        Model acceleration variance (q). Smaller values yield heavier damping/smoothing;
        larger values track rapid changes more closely.
    measurement_noise:
        Measurement variance (r). Larger values suppress sensor jitter more strongly.
    """
    t = np.asarray(timestamps, dtype=np.float64)
    z = np.asarray(values, dtype=np.float64)
    n = len(z)
    if len(t) != n:
        raise ValueError(f"timestamps ({len(t)}) and values ({n}) must have the same length.")
    if n == 0:
        return z.copy()
    if process_noise <= 0.0:
        raise ValueError("process_noise must be positive.")
    if measurement_noise <= 0.0:
        raise ValueError("measurement_noise must be positive.")

    out = np.empty(n, dtype=np.float64)

    # Find first finite sample for clean startup without transient from 0
    finite_idx = np.flatnonzero(np.isfinite(z))
    if len(finite_idx) == 0:
        return np.zeros(n, dtype=np.float64)

    first_val = float(z[int(finite_idx[0])])
    x0 = first_val
    x1 = 0.0
    p00 = float(measurement_noise)
    p01 = 0.0
    p11 = 1.0
    q = float(process_noise)
    r = float(measurement_noise)

    out[0] = x0
    for k in range(1, n):
        dt = float(t[k] - t[k - 1])
        if dt > 0.0:
            dt2 = dt * dt
            dt3 = dt2 * dt
            dt4 = dt3 * dt

            x0_p = x0 + x1 * dt
            x1_p = x1
            p00_p = p00 + 2.0 * dt * p01 + dt2 * p11 + 0.25 * dt4 * q
            p01_p = p01 + dt * p11 + 0.5 * dt3 * q
            p11_p = p11 + dt2 * q
        else:
            x0_p = x0
            x1_p = x1
            p00_p = p00
            p01_p = p01
            p11_p = p11

        zk = float(z[k])
        if np.isfinite(zk):
            s = p00_p + r
            k0 = p00_p / s
            k1 = p01_p / s
            innov = zk - x0_p
            x0 = x0_p + k0 * innov
            x1 = x1_p + k1 * innov
            p00 = (1.0 - k0) * p00_p
            p01 = (1.0 - k0) * p01_p
            p11 = p11_p - k1 * p01_p
        else:
            x0, x1 = x0_p, x1_p
            p00, p01, p11 = p00_p, p01_p, p11_p

        out[k] = x0

    return out
