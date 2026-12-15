"""Coordinator connection policy shared with registered workers."""
DEFAULT_TIMING = {
    "lease_seconds": 300,
    "poll_seconds": 3,
    "offline_seconds": 15,
    "backoff_seconds": [30, 60, 120, 240, 480, 960, 1920],
}


def validate_timing(settings):
    timing = DEFAULT_TIMING | settings
    if set(timing) != DEFAULT_TIMING.keys():
        raise ValueError("Unknown connection setting")
    lease, interval, offline = (timing[key] for key in ("lease_seconds", "poll_seconds", "offline_seconds"))
    delays = timing["backoff_seconds"]
    if (any(type(value) is not int for value in (lease, interval, offline)) or
            not 1 <= interval <= 300 or not max(3 * interval, 20) <= lease <= 86400 or
            not 2 * interval <= offline <= lease):
        raise ValueError("Use a poll interval of 1–300 seconds, a lease of at least 20 seconds and three polls, "
                         "and an offline threshold between two polls and the lease duration")
    if (not isinstance(delays, list) or not 1 <= len(delays) <= 30 or
            any(type(value) is not int or not 1 <= value <= 86400 for value in delays) or
            delays != sorted(set(delays))):
        raise ValueError("Enter increasing reconnect delays between 1 and 86400 seconds")
    return timing
