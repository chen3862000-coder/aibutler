from unittest.mock import Mock

import pytest

from kmaas.gateway_auth import TenantPolicyCache
from kmaas.operator import (
    reconcile_model_access_policy,
    reconcile_tenant_quota,
    validate_model_access_policy,
    validate_tenant_quota,
)

TENANT = {
    "metadata": {"name": "marketing"},
    "spec": {
        "modelGrants": [
            {"name": "chat-marketing", "enabled": True},
            {"name": "embedding-minilm", "enabled": True},
        ],
        "allowedPrincipals": ["owner-1"],
        "members": [{"principalId": "dev-1", "role": "model-developer"}],
    },
}


def test_policy_within_tenant_grants_is_valid():
    assert validate_model_access_policy({"modelNames": ["chat-marketing"]}, TENANT) is None


def test_policy_rejects_ungranted_model():
    error = validate_model_access_policy({"modelNames": ["deepseek-chat"]}, TENANT)
    assert error and "not granted" in error


def test_policy_rejects_principal_outside_tenant():
    error = validate_model_access_policy(
        {"modelNames": ["chat-marketing"], "allowedPrincipals": ["stranger"]}, TENANT
    )
    assert error and "not tenant members" in error


def test_policy_allows_tenant_member_principal():
    assert (
        validate_model_access_policy(
            {"modelNames": ["chat-marketing"], "allowedPrincipals": ["dev-1"]}, TENANT
        )
        is None
    )


def test_policy_requires_at_least_one_model():
    assert validate_model_access_policy({"modelNames": []}, TENANT)


@pytest.mark.parametrize(
    "spec,expected",
    [
        ({"tokensPerMinute": 100}, True),
        ({"tokensPerMinute": 0, "monthlyTokenBudget": 0}, False),
        ({"monthlyTokenBudget": -1}, False),
        ({"maxRequestsPerMinute": 10}, True),
    ],
)
def test_tenant_quota_validation(spec, expected):
    assert (validate_tenant_quota(spec) is None) is expected


def test_reconcile_policy_uses_owning_tenant():
    api = Mock()
    api.get_cluster_custom_object.return_value = TENANT
    result = reconcile_model_access_policy(
        "chat-only", "tenant-marketing", {"modelNames": ["chat-marketing"]}, api
    )
    assert result["ready"] is True
    api.get_cluster_custom_object.assert_called_once_with(
        "kmaas.aibutler.dev", "v1alpha1", "tenants", "marketing"
    )


def test_reconcile_policy_without_tenant_fails_closed():
    api = Mock()
    api.get_cluster_custom_object.side_effect = __import__(
        "kubernetes.client.exceptions", fromlist=["ApiException"]
    ).ApiException(status=404)
    result = reconcile_model_access_policy(
        "chat-only", "tenant-missing", {"modelNames": ["chat-marketing"]}, api
    )
    assert result["ready"] is False


def test_reconcile_quota_reports_enforced():
    result = reconcile_tenant_quota({"tokensPerMinute": 500})
    assert result["ready"] is True
    assert result["tokensPerMinute"] == 500


def test_cache_policy_narrows_models_and_principals():
    cache = TenantPolicyCache()
    cache.replace(
        grants={"marketing": {"chat-marketing": {"maxRequestsPerMinute": 5}}},
        principals={"marketing": {"owner-1"}},
        published={"chat-marketing": {"name": "chat-marketing"}},
        limits={"marketing": {"tokensPerMinute": 100, "monthlyTokenBudget": 1000}},
        policies={
            "marketing": {
                "modelNames": {"chat-marketing"},
                "allowedPrincipals": {"owner-1"},
            }
        },
    )
    assert cache.policy_allows("marketing", "chat-marketing", "owner-1")
    assert not cache.policy_allows("marketing", "embedding-minilm", "owner-1")
    assert not cache.policy_allows("marketing", "chat-marketing", "dev-1")


def test_cache_without_policy_does_not_restrict():
    cache = TenantPolicyCache()
    cache.replace(
        grants={"marketing": {"chat-marketing": {}}},
        principals={"marketing": {"owner-1"}},
        published={"chat-marketing": {"name": "chat-marketing"}},
        limits={},
        policies={},
    )
    assert cache.policy_allows("marketing", "chat-marketing", "anyone")
