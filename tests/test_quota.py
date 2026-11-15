from kmaas.quota import InMemoryQuotaBackend, estimate_tokens


def test_rpm_limit_denies_after_threshold():
    backend = InMemoryQuotaBackend()
    args = dict(rpm_limit=2, tpm_limit=0, monthly_token_budget=0, estimated_tokens=10)
    assert backend.check_and_reserve("t", "m", **args).allowed
    assert backend.check_and_reserve("t", "m", **args).allowed
    denied = backend.check_and_reserve("t", "m", **args)
    assert not denied.allowed
    assert denied.reason == "tenant_rpm_exceeded"


def test_tpm_limit_denies_oversized_requests():
    backend = InMemoryQuotaBackend()
    assert backend.check_and_reserve(
        "t", "m", rpm_limit=0, tpm_limit=100, monthly_token_budget=0, estimated_tokens=60
    ).allowed
    denied = backend.check_and_reserve(
        "t", "m", rpm_limit=0, tpm_limit=100, monthly_token_budget=0, estimated_tokens=60
    )
    assert not denied.allowed
    assert denied.reason == "tenant_tpm_exceeded"


def test_denied_request_does_not_consume_quota():
    backend = InMemoryQuotaBackend()
    backend.check_and_reserve(
        "t", "m", rpm_limit=0, tpm_limit=0, monthly_token_budget=100, estimated_tokens=60
    )
    denied = backend.check_and_reserve(
        "t", "m", rpm_limit=0, tpm_limit=0, monthly_token_budget=100, estimated_tokens=90
    )
    assert not denied.allowed
    assert backend.counters("t", "m")["budgetTokens"] == 60


def test_monthly_budget_breaker():
    backend = InMemoryQuotaBackend()
    backend.check_and_reserve(
        "t", "m", rpm_limit=0, tpm_limit=0, monthly_token_budget=100, estimated_tokens=90
    )
    denied = backend.check_and_reserve(
        "t", "m", rpm_limit=0, tpm_limit=0, monthly_token_budget=100, estimated_tokens=20
    )
    assert denied.reason == "tenant_budget_exceeded"


def test_quota_is_per_tenant_and_model():
    backend = InMemoryQuotaBackend()
    backend.check_and_reserve(
        "a", "m", rpm_limit=0, tpm_limit=50, monthly_token_budget=0, estimated_tokens=40
    )
    assert backend.check_and_reserve(
        "b", "m", rpm_limit=0, tpm_limit=50, monthly_token_budget=0, estimated_tokens=40
    ).allowed
    assert backend.check_and_reserve(
        "a", "other", rpm_limit=0, tpm_limit=50, monthly_token_budget=0, estimated_tokens=40
    ).allowed


def test_estimate_tokens_includes_declared_output():
    small = estimate_tokens(b'{"messages":[{"role":"user","content":"hi"}],"max_tokens":8}')
    large = estimate_tokens(b'{"messages":[{"role":"user","content":"hi"}],"max_tokens":4000}')
    assert large >= 4000
    assert large > small
