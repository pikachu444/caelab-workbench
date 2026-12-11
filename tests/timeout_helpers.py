"""Allow slower runners to extend test wait budgets."""

import math
import os


def scaled_timeout(seconds: float) -> float:
    """Scale a wait in seconds by a finite factor of at least one."""
    try:
        scale = float(os.environ.get("CAELAB_TEST_TIMEOUT_SCALE", "1.0"))
    except ValueError:
        return seconds
    if not math.isfinite(scale) or scale <= 1.0:
        return seconds
    scaled = seconds * scale
    return scaled if math.isfinite(scaled) else seconds
