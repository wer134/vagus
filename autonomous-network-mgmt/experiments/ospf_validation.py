"""Score passive OSPF records and independently labelled incidents on the recorded clock."""

import argparse
import json
from collections import defaultdict, deque
from pathlib import Path


def lsa_alerts(events, inventory):
    """Replay installed-LSA changes or explicit router rejections, never unchanged polls."""
    unique = {}
    duplicates = inversions = 0
    previous = None
    for row in events:
        if row["runId"] != inventory["runId"] or row["collectedMs"] < row["eventMs"]:
            raise ValueError("foreign run or invalid collection clock")
        key = row["eventId"]
        if key in unique:
            if {k: v for k, v in row.items() if k != "collectedMs"} != {
                k: v for k, v in unique[key].items() if k != "collectedMs"
            }:
                raise ValueError(f"conflicting event ID {key}")
            duplicates += 1
            continue
        order = (row["eventMs"], key)
        inversions += int(previous is not None and previous > order)
        previous = order
        unique[key] = row
    history = defaultdict(deque)
    last_seq = {}
    alerts = []
    for row in sorted(unique.values(), key=lambda r: (r["eventMs"], r["eventId"])):
        identity = tuple(
            row[k] for k in ("router", "area", "lsaType", "linkStateId", "advertisingRouter")
        )
        reasons = []
        t = row["eventMs"]
        if (
            row["router"] not in inventory["routers"]
            or row["advertisingRouter"] not in inventory["routers"]
        ):
            reasons.append("router_outside_inventory")
        if row["area"] not in inventory["areas"]:
            reasons.append("area_outside_inventory")
        if row["disposition"] == "rejected":
            reasons.append("router_recorded_rejection")
        elif row["disposition"] == "observed":
            # RFC 2328 sequence numbers are signed 32-bit values.
            seq = row["sequence"]
            if seq > 0x7FFFFFFF:
                seq -= 1 << 32
            q = history[identity]
            while q and q[0] < t - 5000:
                q.popleft()
            if identity in last_seq and not 0 <= seq - last_seq[identity] <= 50:
                reasons.append("sequence_discontinuity")
            if len(q) >= 3:
                reasons.append("frequent_changes")
            q.append(t)
            last_seq[identity] = seq
        else:
            raise ValueError("unrecognized observation disposition")
        if reasons:
            alerts.append(dict(eventId=row["eventId"], eventMs=t, reasons=reasons))
    return alerts, dict(uniqueEvents=len(unique), duplicates=duplicates, orderInversions=inversions)


def route_state(row, inv):
    if (
        row["runId"] != inv["runId"]
        or row["target"] != inv["target"]
        or row["prefix"] != inv["prefix"]
        or row["version"] != inv["version"]
        or row["routeMs"] < inv["effectiveMs"]
        or row["nextHops"] is None
    ):
        return None
    return sorted(set(row["nextHops"])) in [sorted(set(h)) for h in inv["approvedNextHopSets"]]


def service_state(row):
    p = row.get("probe")
    if not p or not p.get("requestId") or p["completedMs"] < p["issuedMs"]:
        return None
    if p["status"] == "response" and p["latencyMs"] is not None:
        return p["latencyMs"] <= 100
    if p["status"] == "deadline" and p["completedMs"] - p["issuedMs"] > 100:
        return False
    return None


def restore_evidence(samples, inv, changed_ms, latest_version):
    if len(samples) < 2 or latest_version != inv["version"]:
        return None
    a, b = samples[-2:]
    for row in (a, b):
        if (
            route_state(row, inv) is not False
            or service_state(row) is not False
            or row["neighborFull"] is not True
            or row["routeMs"] < changed_ms + inv["graceMs"]
            or row["probe"]["issuedMs"] < row["routeMs"]
        ):
            return None
    if (
        a["sampleId"] == b["sampleId"]
        or a["sequence"] + 1 != b["sequence"]
        or a["probe"]["requestId"] == b["probe"]["requestId"]
        or a["probe"]["completedMs"] > b["routeMs"]
        or b["probe"]["completedMs"] - a["routeMs"] > inv["maxPollGapMs"]
    ):
        return None
    return dict(
        runId=inv["runId"],
        observationId=f'{b["sampleId"]}-restore-evidence',
        version=latest_version,
        target=inv["target"],
        action="restore-approved-ospf-network",
        sampleIds=[a["sampleId"], b["sampleId"]],
        requestIds=[a["probe"]["requestId"], b["probe"]["requestId"]],
    )


def recovery(samples, inv):
    first_route = first_service = restored_route = restored_service = None
    valid_route = valid_service = streak = 0
    last_sequence = None
    used = set()
    missing_route = missing_service = 0
    for row in sorted(samples, key=lambda x: x["sequence"]):
        if row["runId"] != inv["runId"]:
            raise ValueError("foreign sample")
        gap = last_sequence is not None and last_sequence + 1 != row["sequence"]
        if gap:
            streak = 0
            skipped = max(0, row["sequence"] - last_sequence - 1)
            missing_route += skipped
            missing_service += skipped
        last_sequence = row["sequence"]
        route = route_state(row, inv)
        if route is None:
            missing_route += 1
        else:
            valid_route += 1
            if first_route is None and not route:
                first_route = row["routeMs"]
            elif first_route is not None and restored_route is None and route:
                restored_route = row["routeMs"]
        service = service_state(row)
        p = row.get("probe") or {}
        if service is None or p["requestId"] in used:
            missing_service += 1
            streak = 0
            continue
        used.add(p["requestId"])
        valid_service += 1
        if not service:
            if first_service is None:
                first_service = p["completedMs"]
            streak = 0
        elif first_service is not None:
            streak += 1
            if streak == 3 and restored_service is None:
                restored_service = p["completedMs"]

    def outcome(first, restored, valid, missing):
        if first is None:
            status = "no_violation" if valid and not missing else "insufficient"
        else:
            status = "recovered" if restored is not None else "unrecovered"
        return dict(
            status=status,
            firstObservedMs=first,
            confirmedMs=restored,
            elapsedMs=None if restored is None else round(restored - first, 3),
            valid=valid,
            missing=missing,
        )

    return dict(
        route=outcome(first_route, restored_route, valid_route, missing_route),
        service=outcome(first_service, restored_service, valid_service, missing_service),
    )


def evaluate(inventory, events, incidents, samples, receipts):
    alerts, quality = lsa_alerts(events, inventory)
    results = []
    for incident in incidents:
        if incident["runId"] != inventory["runId"] or incident["site"] != inventory["site"]:
            raise ValueError("foreign incident label")
        start, end = incident["startMs"], incident["endMs"]
        window = [
            r
            for r in samples
            if start <= r["routeMs"]
            and (r.get("probe") or {}).get("completedMs", r["routeMs"]) <= end
        ]
        writes = [r for r in receipts if start <= r["appliedMs"] <= end and r["applied"]]
        in_window = [a for a in alerts if start <= a["eventMs"] <= end]
        first = in_window[0] if in_window else None
        results.append(
            dict(
                **incident,
                firstAlert=first,
                alertDelayMs=(round(first["eventMs"] - start, 3) if first else None),
                writes=len(writes),
                **recovery(window, inventory),
            )
        )

    def rate(cause, kind=None):
        eligible = [
            r
            for r in results
            if r["cause"] == cause
            and r.get("evidence")
            and r["collectionComplete"]
            and (kind is None or r["kind"] == kind)
        ]
        n = sum(r["firstAlert"] is not None for r in eligible)
        return dict(
            numerator=n, denominator=len(eligible), rate=n / len(eligible) if eligible else None
        )

    return dict(
        incidents=results,
        alerts=alerts,
        quality=quality,
        positiveDetection=rate("malicious"),
        normalConvergenceFalsePositive=rate("approved", "normal_convergence"),
        approvedChangeFalsePositive=rate("approved"),
        unnecessaryWrites=sum(
            r["writes"] for r in results if r["kind"] in {"normal_convergence", "rejected_healthy"}
        ),
    )


def score_folder(directory):
    def read(name):
        return json.loads((directory / f"{name}.json").read_text())

    return evaluate(
        *(read(name) for name in ("inventory", "events", "incidents", "samples", "receipts"))
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    print(json.dumps(score_folder(p.parse_args().directory), indent=2))
