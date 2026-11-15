from kmaas.usage import InMemoryUsageStore, UsageEvent


def _event(tenant="team-a", model="chat-local", request_id="req-1"):
    return UsageEvent(
        tenant_id=tenant,
        principal_id="app-1",
        logical_model=model,
        request_id=request_id,
    )


def test_usage_recording_is_idempotent_per_request_and_model():
    store = InMemoryUsageStore()
    store.record(_event())
    store.record(_event())
    store.record(_event(model="embedding-default"))
    summary = store.summary("team-a")
    assert summary == [
        {
            "logicalModel": "chat-local",
            "unit": "requests",
            "source": "gateway-observed",
            "count": 1,
        },
        {
            "logicalModel": "embedding-default",
            "unit": "requests",
            "source": "gateway-observed",
            "count": 1,
        },
    ]


def test_usage_summary_is_tenant_scoped():
    store = InMemoryUsageStore()
    store.record(_event(tenant="team-a"))
    store.record(_event(tenant="team-b"))
    assert len(store.summary("team-a")) == 1
    assert store.summary("team-b")[0]["logicalModel"] == "chat-local"
    assert store.summary("team-c") == []


def test_event_id_distinguishes_models():
    assert _event(model="a").event_id != _event(model="b").event_id
