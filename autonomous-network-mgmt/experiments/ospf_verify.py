"""Recalculate FRR arm scores, gate inputs and independent receiver evidence from disk."""

import argparse
import hashlib
import json
from pathlib import Path

from ospf_frr import PEER, changed_lsas, installed_hops, read_neighbor
from ospf_validation import evaluate, lsa_alerts, restore_evidence


def verify_receiver(samples, receiver):
    sent = [row["probe"]["requestId"] for row in samples]
    received = [row["requestId"] for row in receiver]
    if len(sent) != len(set(sent)) or len(received) != len(set(received)):
        raise ValueError("duplicate request or receiver identity")
    acked = {row["probe"]["requestId"] for row in samples if row["probe"]["status"] == "response"}
    if not set(received) <= set(sent) or not acked <= set(received):
        raise ValueError("sender and receiver identities disagree")
    return dict(
        issued=len(sent),
        received=len(received),
        deadlines=len(sent) - len(acked),
        receivedWithoutAck=len(set(received) - acked),
    )


def verify_transport(transactions, run_id, sample_ids, receipts):
    offsets = []
    broker_writes = []
    for record in transactions:
        reply = record["receipt"]
        if record["run_id"] != run_id or any(
            record[k] != reply.get(k) for k in ("run_id", "event_key", "command_id", "operation")
        ):
            raise ValueError("unmatched broker receipt")
        command, ack = record["events"]
        if (
            command["type"] != "net_security"
            or ack["type"] != "receipt"
            or command["request_id"] != ack["request_id"]
            or ack.get("ok") is not True
        ):
            raise ValueError("unmatched command and reply identities")
        for event, topic in ((command, "paper.commands.v2"), (ack, "paper.events.v2")):
            if event["kafka"]["topic"] != topic or event["kafka"]["offset"] < 0:
                raise ValueError("unexpected topic or offset")
        offsets.append([command["kafka"]["offset"], ack["kafka"]["offset"]])
        if record["operation"] == "observe":
            if (
                reply.get("recorded") is not True
                or not set(reply["evidence"]["sampleIds"]) <= sample_ids
            ):
                raise ValueError("unmatched observation evidence")
        elif record["operation"] == "apply_fixed" and reply.get("applied"):
            broker_writes.append(reply["device_receipt"])
        else:
            raise ValueError("unconfirmed or unknown operation")
    if transactions and broker_writes != receipts:
        raise ValueError("Kafka and device receipts disagree")
    return offsets


def verify_arm(directory):
    def read(name):
        return json.loads((directory / (name + ".json")).read_text())

    inv = read("inventory")
    manifest = read("manifest")
    samples = read("samples")
    labels = read("incidents")
    receipts = read("receipts")
    maintenance = {change["changeId"]: change for change in read("maintenance")}
    for label in labels:
        change_id = label["evidence"].removeprefix("maintenance.json#")
        if label["startMs"] != maintenance[change_id]["appliedMs"]:
            raise ValueError("change source and independent incident label disagree")
    prior = {}
    events = []
    for i, row in enumerate(samples):
        if (
            row["sequence"] != i
            or row["nextHops"] != installed_hops(row["rawRoute"], inv["prefix"])
            or row["neighborFull"] != read_neighbor(row["rawNeighbor"], PEER)
        ):
            raise ValueError("raw FRR output and sampled state disagree")
        events.extend(
            changed_lsas(
                row["rawLsdb"],
                prior,
                inv["runId"],
                row["sampleId"],
                row["lsaMs"],
                row["collectedMs"],
            )
        )
    policy_polls = {}
    if (directory / "decisions.json").exists():
        by_id = {r["sampleId"]: r for r in read("decisions")}
        scored_ids = set()
        for label in labels:
            matched = [r for r in samples if label["startMs"] <= r["routeMs"] <= label["endMs"]]
            qualifying = 0
            for r in matched:
                d = by_id[r["sampleId"]]
                scored_ids.add(r["sampleId"])
                i = r["sequence"]
                gate = restore_evidence(
                    samples[max(0, i - 1) : i + 1], inv, label["startMs"], inv["version"]
                )
                if (
                    d["qualified"] != bool(gate)
                    or d["changedMs"] != label["startMs"]
                    or d["decisionMs"] < r["probe"]["completedMs"]
                ):
                    raise ValueError("recorded online gate disagrees with raw evidence")
                qualifying += int(gate is not None)
            policy_polls[label["kind"]] = dict(evaluated=len(matched), qualified=qualifying)
        if scored_ids != set(by_id):
            raise ValueError("missing or extraneous online gate evaluation")
        registered = read("registered-configs")
        for change in maintenance.values():
            if change["label"] == "approved-loopback-withdrawal":
                if (
                    change["before"] != registered["approved"]
                    or change["after"] != registered["withdrawn"]
                ):
                    raise ValueError("maintenance differs from registered baseline or scoped drift")
            if change["label"] == "fixed-baseline-restore":
                if (
                    change["before"] != registered["withdrawn"]
                    or change["after"] != registered["approved"]
                ):
                    raise ValueError("restoration differs from registered baseline")
    report = evaluate(inv, events, labels, samples, receipts)
    if read("events") != events or read("score") != report:
        raise ValueError("raw LSDB or recalculated incident scores disagree")
    # Quality perturbations apply to saved observations only.
    quality_input = list(reversed(events)) + events[:1]
    transformed, quality = lsa_alerts(quality_input, inv)
    if transformed != report["alerts"]:
        raise ValueError("alert result depends on replay order or duplicate collection")
    receiver = [
        json.loads(line)
        for line in (directory / "service-rx.jsonl").read_text().splitlines()
        if line
    ]
    probes = verify_receiver(samples, receiver)
    gate_record = None
    chronology = None
    if manifest["mode"] != "pilot":
        impact = next(label for label in report["incidents"] if label["kind"] == "approved_drift")
        by_id = {r["sampleId"]: r for r in samples}
        gate_record = read("gate") if (directory / "gate.json").exists() else None
        first_gate = next(
            (
                gate
                for i in range(1, len(samples))
                if (
                    gate := restore_evidence(
                        samples[i - 1 : i + 1], inv, impact["startMs"], inv["version"]
                    )
                )
            ),
            None,
        )
        if first_gate != gate_record:
            raise ValueError("recalculated gate differs from recorded gate")
        if gate_record:
            pair = [by_id[sid] for sid in gate_record["sampleIds"]]
            missing = [pair[0], dict(pair[1], nextHops=None)]
            if restore_evidence(missing, inv, impact["startMs"], inv["version"]) is not None:
                raise ValueError("a missing route observation authorized a write")
            quality["writeWhenSecondRouteMissing"] = False
        if receipts:
            if gate_record is None or len(receipts) != 1 or manifest["mode"] != "restore":
                raise ValueError("write lacks scoped authorization")
            receipt = receipts[0]
            last = by_id[gate_record["sampleIds"][-1]]
            follow = next(row for row in samples if row["routeMs"] >= receipt["configReadbackMs"])
            chronology = dict(
                lastEvidenceMs=last["probe"]["completedMs"],
                appliedMs=receipt["appliedMs"],
                configReadbackMs=receipt["configReadbackMs"],
                nextRouteMs=follow["routeMs"],
                nextServiceCompletionMs=follow["probe"]["completedMs"],
            )
            if list(chronology.values()) != sorted(chronology.values()):
                raise ValueError("receipt, readback and follow-up probe clocks disagree")
            if receipt["observationId"] != gate_record["observationId"]:
                raise ValueError("receipt and gate identity mismatch")
    transport = read("transport")
    offsets = verify_transport(
        transport, inv["runId"], {row["sampleId"] for row in samples}, receipts
    )
    return dict(
        runId=inv["runId"],
        mode=manifest["mode"],
        site=inv["site"],
        rawHashes={
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(directory.iterdir())
            if p.is_file() and p.suffix in {".json", ".jsonl"}
        },
        receiver=probes,
        onlinePolicyPolls=policy_polls,
        chronology=chronology,
        observedLsaChanges=len(events),
        qualityPerturbation=quality,
        kafkaTransactions=len(transport),
        kafkaOffsets=offsets,
        gate=gate_record,
        scores=report,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="+", type=Path)
    args = parser.parse_args()
    print(json.dumps([verify_arm(path) for path in args.directories], indent=2))
