import unittest

from ospf_validation import evaluate, lsa_alerts, restore_evidence, recovery

INV = dict(
    runId="test",
    site="lab",
    routers=["r1", "r2"],
    areas=["0"],
    version=1,
    target="service-loopback",
    prefix="dst",
    approvedNextHopSets=[["a", "b"], ["b"]],
    effectiveMs=0,
    graceMs=1000,
    maxPollGapMs=1800,
)


def event(seq, at, lsid="x", **extra):
    return dict(
        dict(
            runId="test",
            eventId=f"{lsid}-{seq}",
            router="r1",
            area="0",
            lsaType=1,
            linkStateId=lsid,
            advertisingRouter="r2",
            sequence=seq,
            eventMs=at,
            collectedMs=at + 1,
            disposition="observed",
        ),
        **extra,
    )


def sample(i, ok=False):
    t = i * 1000
    return dict(
        sequence=i,
        sampleId=f"s{i}",
        runId="test",
        target="service-loopback",
        prefix="dst",
        version=1,
        neighborFull=True,
        routeMs=t,
        nextHops=(["b"] if ok else []),
        probe=dict(
            requestId=f"p{i}",
            issuedMs=t + 2,
            completedMs=t + (14 if ok else 202),
            status="response" if ok else "deadline",
            latencyMs=12 if ok else None,
        ),
    )


class OspfEvaluation(unittest.TestCase):
    def test_deterministic_event_time_identity_and_exact_duplicate(self):
        a, b, c = event(1, 1000), event(90, 1050, "y"), event(2, 1100)
        ordered, quality = lsa_alerts([c, b, a, dict(a, collectedMs=1300)], INV)
        self.assertEqual(ordered, [])
        self.assertEqual(quality["duplicates"], 1)
        self.assertGreater(quality["orderInversions"], 0)
        self.assertEqual(lsa_alerts([a, b, c], INV)[0], [])
        with self.assertRaises(ValueError):
            lsa_alerts([a, dict(a, advertisingRouter="r1")], INV)

    def test_verified_positive_includes_rejection_and_unknown_excluded(self):
        incidents = [
            dict(
                incidentId=f"case{i}",
                runId="test",
                site="lab",
                cause=cause,
                evidence="independent-record",
                startMs=t,
                endMs=t + 999,
                collectionComplete=True,
                kind=kind,
            )
            for i, (t, cause, kind) in enumerate(
                [
                    (0, "approved", "normal_convergence"),
                    (1000, "malicious", "rejected_healthy"),
                    (2000, "unknown", "impact"),
                ]
            )
        ]
        report = evaluate(INV, [event(7, 1100, disposition="rejected")], incidents, [], [])
        self.assertEqual(report["positiveDetection"], dict(numerator=1, denominator=1, rate=1))
        self.assertEqual(report["normalConvergenceFalsePositive"]["denominator"], 1)
        self.assertEqual(report["incidents"][1]["alertDelayMs"], 100)
        self.assertEqual(
            evaluate(INV, [], incidents[:1], [], [])["positiveDetection"]["rate"], None
        )
        self.assertEqual(
            evaluate(INV, [], [dict(incidents[0], collectionComplete=False)], [], [])[
                "normalConvergenceFalsePositive"
            ]["denominator"],
            0,
        )

    def test_restore_requires_distinct_fresh_adjacent_post_grace_evidence(self):
        a, b = sample(1), sample(2)
        self.assertIsNotNone(restore_evidence([a, b], INV, 0, 1))
        for pair in (
            [sample(0), a],
            [a, sample(3)],
            [a, dict(b, nextHops=None)],
            [a, dict(b, version=2)],
            [a, sample(2, True)],
            [a, dict(b, nextHops=["b"])],
            [a, dict(b, probe=a["probe"])],
            [a, dict(b, neighborFull=None)],
        ):
            self.assertIsNone(restore_evidence(pair, INV, 0, 1), pair)
        self.assertIsNone(restore_evidence([a, b], INV, 0, 2))

    def test_route_and_three_distinct_service_receipts_have_different_clocks(self):
        a, b, c = sample(1), sample(2, True), sample(3, True)
        rows = [a, b, c, sample(5, True), sample(6, True), sample(7, True)]
        result = recovery(rows, INV)
        self.assertEqual(result["route"]["elapsedMs"], 1000)
        self.assertEqual(result["service"]["elapsedMs"], 5812)
        self.assertEqual(recovery([b, c], INV)["service"]["status"], "no_violation")
        self.assertEqual(
            recovery([a, b, dict(c, probe=b["probe"]), sample(4, True)], INV)["service"]["status"],
            "unrecovered",
        )


if __name__ == "__main__":
    unittest.main()
