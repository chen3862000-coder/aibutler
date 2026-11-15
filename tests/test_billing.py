from kmaas.billing import InMemoryBillingStore


def _event(
    event_id="e1", tenant="team-a", model="deepseek-chat", input_tokens=1000, output_tokens=500
):
    return {
        "event_id": event_id,
        "tenant_id": tenant,
        "principal_id": "app-1",
        "logical_model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "usage_source": "provider-reported",
    }


def test_billing_computes_cost_from_versioned_pricing():
    store = InMemoryBillingStore()
    store.ingest([_event()])
    summary = store.summary("team-a")
    # deepseek-chat default: 0.27 in / 1.10 out per million tokens
    expected = (1000 * 0.27 + 500 * 1.10) / 1_000_000
    assert summary["totalTokens"] == 1500
    assert abs(summary["totalCostUsd"] - round(expected, 8)) < 1e-9
    item = summary["items"][0]
    assert item["usageSources"] == ["provider-reported"]


def test_billing_ingest_is_idempotent():
    store = InMemoryBillingStore()
    assert len(store.ingest([_event()])) == 1
    assert store.ingest([_event()]) == []
    assert store.summary("team-a")["requests"] == 1


def test_billing_summary_is_tenant_scoped():
    store = InMemoryBillingStore()
    store.ingest([_event(), _event(event_id="e2", tenant="team-b")])
    assert store.summary("team-a")["requests"] == 1
    assert store.summary("team-b")["requests"] == 1
    assert store.summary("team-c")["requests"] == 0


def test_self_hosted_models_have_zero_internal_cost():
    store = InMemoryBillingStore()
    store.ingest([_event(model="chat-local")])
    assert store.summary("team-a")["totalCostUsd"] == 0


def test_adjustments_are_included_in_net_cost():
    store = InMemoryBillingStore()
    store.ingest([_event()])
    store.add_adjustment("team-a", {"amountUsd": 5.0, "reason": "credit", "category": "credit"})
    summary = store.summary("team-a")
    assert summary["adjustmentsUsd"] == 5.0
    assert summary["netCostUsd"] == round(summary["totalCostUsd"] + 5.0, 8)


def test_price_change_does_not_rewrite_history():
    store = InMemoryBillingStore()
    store.ingest([_event()])
    before = store.summary("team-a")["totalCostUsd"]
    store.add_pricing(
        {
            "logicalModel": "deepseek-chat",
            "inputPerMillion": 100,
            "outputPerMillion": 100,
            "rateVersion": "v2",
        }
    )
    store.ingest([_event(event_id="e2")])
    summary = store.summary("team-a")
    old_row = store.list_events("team-a")[0]
    assert old_row["rate_version"] == "deepseek-2026-01"
    assert summary["totalCostUsd"] > before


def test_list_events_is_tenant_scoped():
    store = InMemoryBillingStore()
    store.ingest([_event(), _event(event_id="e2", tenant="team-b")])
    assert len(store.list_events("team-a")) == 1
    assert store.list_events("team-a")[0]["event_id"] == "e1"
