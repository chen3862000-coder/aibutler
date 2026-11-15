import pytest
from fastapi import HTTPException

from kmaas.oidc import Principal


def _principal(tenant="team-a", roles=("tenant-owner",)):
    return Principal(
        subject="user-1", tenant_id=tenant, roles=frozenset(roles), auth_method="oidc"
    )


def test_tenant_owner_can_manage_only_own_tenant():
    owner = _principal()
    assert owner.may_manage_tenant("team-a")
    assert not owner.may_manage_tenant("team-b")
    assert owner.may_manage_models("team-a")
    assert not owner.may_read_tenant("team-b")


def test_billing_viewer_can_read_but_not_manage():
    viewer = _principal(roles=("billing-viewer",))
    assert viewer.may_read_tenant("team-a")
    assert not viewer.may_manage_tenant("team-a")
    assert not viewer.may_manage_models("team-a")


def test_platform_admin_is_global_but_needs_no_tenant():
    admin = Principal(
        subject="root", tenant_id=None, roles=frozenset({"platform-admin"}), auth_method="oidc"
    )
    assert admin.is_platform_admin()
    assert admin.may_manage_tenant("any-tenant")
    assert admin.may_read_tenant("any-tenant")


def test_role_without_tenant_cannot_manage():
    orphan = Principal(
        subject="user-2", tenant_id=None, roles=frozenset({"tenant-owner"}), auth_method="oidc"
    )
    assert not orphan.may_manage_tenant("team-a")


async def test_invalid_oidc_configuration_raises(monkeypatch):
    from kmaas import oidc

    monkeypatch.delenv("OIDC_ISSUER", raising=False)
    assert oidc.oidc_config() is None
    with pytest.raises(HTTPException):
        await oidc.verify_oidc_token("a.b.c")
