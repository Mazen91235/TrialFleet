import json


STREAMS = {"log": "output.log", "artifact": "artifact.tar.gz"}


def evidence_sizes(folder, result):
    sizes = {}
    for kind, name in STREAMS.items():
        if kind == "artifact" and result.get("status") != "passed":
            continue
        try:
            sizes[kind] = (folder / name).stat().st_size
        except OSError:
            pass
    return sizes


def acknowledged_offsets(folder):
    offsets = {}
    for kind in STREAMS:
        try:
            value = json.loads((folder / f"{kind}-offset.json").read_bytes())
        except (OSError, ValueError):
            continue
        if type(value) is int and value >= 0:
            offsets[kind] = value
    return offsets


def reporting_label(sizes, offsets):
    """Show byte progress while the final result receipt is pending."""
    if not isinstance(sizes, dict):
        return "Reporting"
    totals = {kind: sizes[kind] for kind in STREAMS
              if type(sizes.get(kind)) is int and 0 <= sizes[kind] <= 2**53}
    total = sum(totals.values())
    if not total:
        return "Reporting"
    sent = sum(min(size, offsets.get(kind, 0)) for kind, size in totals.items())
    return f"Reporting ({100 * sent // total}%)"


def coordinator_reporting(attempt, health):
    if attempt["status"] != "running" or not isinstance(reports := health.get("reporting"), dict):
        return None
    if attempt["id"] not in reports:
        return None
    return reporting_label(reports[attempt["id"]], {
        "log": attempt["log_bytes"], "artifact": attempt["artifact_bytes"],
    })
