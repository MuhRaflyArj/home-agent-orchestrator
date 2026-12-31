"""HTTP read budget for a queued inference request."""

import math
import os

import httpx


def inference_timeout(default: float) -> httpx.Timeout:
    raw = os.getenv("HAO_INFERENCE_TIMEOUT_SECONDS")
    if not raw:
        return httpx.Timeout(default)
    seconds = float(raw)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("HAO_INFERENCE_TIMEOUT_SECONDS must be positive and finite")
    return httpx.Timeout(default, read=seconds)
