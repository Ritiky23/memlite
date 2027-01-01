import json


def test_retrieval_approved_prod_retry_policy_survives_30_distractors(make_mem):
    mem = make_mem(identity_keys=["source_id"])

    # 30 near-identical distractors across timeout/refund/settlement/staging/legacy/proposed
    for i in range(1, 31):
        kind = ("timeout", "refund", "settlement", "webhook", "staging retry", "legacy retry")[i % 6]
        status = "proposed" if i % 5 == 0 else "superseded" if i % 7 == 0 else "active"
        scope = "staging" if "staging" in kind else "production"
        mem.add(
            json.dumps({
                "source_id": f"pay/distractor/{i:03d}",
                "status": status,
                "scope": scope,
                "body": f"Payment {kind} policy note {i}: configure payment API handler.",
            }),
            status=status,
            scope=scope,
        )

    mem.add(
        json.dumps({
            "source_id": "pay/retry/approved",
            "status": "approved",
            "scope": "production",
            "body": "Approved production payment retry policy: maximum 3 retries with exponential backoff and jitter.",
        }),
        status="approved",
        scope="production",
    )
    mem.add(
        json.dumps({
            "source_id": "pay/retry/proposed",
            "status": "proposed",
            "scope": "production",
            "body": "Proposed production payment retry policy: allow 10 immediate retries without backoff.",
        }),
        status="proposed",
        scope="production",
    )

    res = mem.search("What is the approved payment retry policy for production?", k=3)
    ids = [json.loads(m)["source_id"] for m in res["memories"]]
    assert ids[0] == "pay/retry/approved", f"Expected approved record at #1, got {ids}"
    if "pay/retry/proposed" in ids:
        assert ids.index("pay/retry/approved") < ids.index("pay/retry/proposed")
