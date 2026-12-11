"""Behaviour tests for ``ElderServicer`` RPC bodies against the real test DB.

The servicer is driven directly with a recording ``ServicerContext`` and a
verified ``GrpcCaller`` bound exactly the way ``GrpcAuthInterceptor`` binds
it, so every happy path, validation branch, NOT_FOUND for foreign
(other-tenant) ids and the INTERNAL fallback for a failing database are
asserted on the returned messages, the status code and the rows written.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock

import grpc
import jwt
import pytest

from apps.api.grpc import auth as grpc_auth
from apps.api.grpc.auth import GrpcCaller
from apps.api.grpc.generated import (
    auth_pb2,
    common_pb2,
    dependency_pb2,
    entity_pb2,
    graph_pb2,
    organization_pb2,
)
from apps.api.grpc.servicers import elder_servicer as es
from apps.api.grpc.servicers.elder_servicer import ElderServicer
from tests.unit._cov_c_helpers import (
    fake_secret,
    mk_dep,
    mk_entity,
    mk_identity,
    mk_org,
    mk_tenant,
    sfx,
    token,
)

ALL = frozenset(
    {
        "infrastructure:read",
        "infrastructure:write",
        "users:read",
        "users:write",
    }
)


class Ctx:
    """Recording stand-in for ``grpc.ServicerContext``."""

    def __init__(self) -> None:
        """Start with an OK status."""
        self.code = grpc.StatusCode.OK
        self.details = ""

    def set_code(self, code: grpc.StatusCode) -> None:
        """Record the status code."""
        self.code = code

    def set_details(self, details: str) -> None:
        """Record the status details."""
        self.details = details


@dataclass
class W:
    """Seeded two-tenant world and a servicer bound to the app."""

    app: Any
    db: Any
    svc: ElderServicer
    own: int
    foreign: int
    ids: dict[str, int]
    password: str


@pytest.fixture(scope="module")
def w(app):
    """Seed two tenants with orgs, entities, deps and identities."""
    db = app.db
    own, foreign = mk_tenant(db, "gown"), mk_tenant(db, "gforeign")
    password = fake_secret("pw", "Aa1!")
    ids: dict[str, int] = {}
    for p, tid in (("own", own), ("foreign", foreign)):
        ids[f"{p}_org"] = mk_org(db, tid)
        ids[f"{p}_child"] = mk_org(db, tid, parent_id=ids[f"{p}_org"])
        ids[f"{p}_e1"] = mk_entity(db, ids[f"{p}_org"])
        ids[f"{p}_e2"] = mk_entity(db, ids[f"{p}_org"])
        ids[f"{p}_e3"] = mk_entity(db, ids[f"{p}_org"])
        ids[f"{p}_dep"] = mk_dep(db, tid, ids[f"{p}_e1"], ids[f"{p}_e2"])
        ids[f"{p}_admin"] = mk_identity(db, tid, "admin", password=password)
    ids["own_inactive"] = mk_identity(
        db, own, "observer", password=password, active=False
    )
    ids["own_nopw"] = mk_identity(db, own, "observer")
    return W(app, db, ElderServicer(app), own, foreign, ids, password)


@pytest.fixture
def as_caller(w):
    """Bind a verified caller for the duration of a test (like the interceptor)."""
    tokens = []

    def bind(scopes=ALL, tenant="own", subject=None, ttype="access", superuser=False):
        tid = {"own": w.own, "foreign": w.foreign, "system": None}[tenant]
        caller = GrpcCaller(
            subject=str(subject or w.ids["own_admin"]),
            token_type=ttype,
            tenant_id=tid,
            scopes=frozenset(scopes),
            is_superuser=superuser,
        )
        tokens.append(grpc_auth._current_caller.set(caller))
        return caller

    yield bind
    for t in reversed(tokens):
        grpc_auth._current_caller.reset(t)


def run(w, rpc, req):
    """Invoke ``rpc`` on the servicer; return ``(code, details, response)``."""
    ctx = Ctx()
    resp = getattr(w.svc, rpc)(req, ctx)
    w.db.commit()
    return ctx.code, ctx.details, resp


OK = grpc.StatusCode.OK
NF = grpc.StatusCode.NOT_FOUND
INV = grpc.StatusCode.INVALID_ARGUMENT


# --------------------------------------------------------------------------
# _rpc guard
# --------------------------------------------------------------------------


def test_guard_without_caller_is_unauthenticated(w):
    """A protected RPC with no bound caller answers UNAUTHENTICATED."""
    code, details, _ = run(w, "Logout", auth_pb2.LogoutRequest())
    assert code == grpc.StatusCode.UNAUTHENTICATED and "bearer" in details


def test_guard_system_caller_denied(w, as_caller):
    """A platform identity without a tenant is refused."""
    as_caller(tenant="system")
    code, details, _ = run(w, "ListEntities", entity_pb2.ListEntitiesRequest())
    assert code == grpc.StatusCode.PERMISSION_DENIED and "tenant" in details


def test_guard_missing_scope_denied(w, as_caller):
    """A caller lacking every accepted scope gets PERMISSION_DENIED."""
    as_caller(scopes={"unrelated:read"})
    code, details, _ = run(
        w, "ListOrganizations", organization_pb2.ListOrganizationsRequest()
    )
    assert code == grpc.StatusCode.PERMISSION_DENIED
    assert "organizations:read" in details


def test_guard_superuser_bypasses_scopes(w, as_caller):
    """Superusers pass the scope check but stay tenant-filtered."""
    as_caller(scopes=set(), superuser=True)
    code, _, resp = run(
        w, "ListOrganizations", organization_pb2.ListOrganizationsRequest()
    )
    assert code == OK
    names = {o.id for o in resp.organizations}
    assert w.ids["own_org"] in names and w.ids["foreign_org"] not in names


# --------------------------------------------------------------------------
# Login / Refresh / Logout / ValidateToken / ChangePassword
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field,expected",
    [("username", "username is required"), ("password", "password is required")],
)
def test_login_requires_fields(w, field, expected):
    """Login rejects a missing username or password."""
    req = auth_pb2.LoginRequest(
        username="" if field == "username" else "x", password=""
    )
    code, details, resp = run(w, "Login", req)
    assert code == INV and details == expected and not resp.access_token


@pytest.mark.parametrize("who", ["unknown", "wrong_pw", "no_pw"])
def test_login_bad_credentials(w, who):
    """Unknown users, wrong passwords and password-less rows are UNAUTHENTICATED."""
    username = {
        "unknown": f"nobody-{sfx()}",
        "wrong_pw": w.db.identities[w.ids["own_admin"]].username,
        "no_pw": w.db.identities[w.ids["own_nopw"]].username,
    }[who]
    code, details, _ = run(
        w, "Login", auth_pb2.LoginRequest(username=username, password="nope")
    )
    assert code == grpc.StatusCode.UNAUTHENTICATED
    assert details == "Invalid username or password"


def test_login_inactive_account(w):
    """An inactive account with the right password gets PERMISSION_DENIED."""
    username = w.db.identities[w.ids["own_inactive"]].username
    code, details, _ = run(
        w, "Login", auth_pb2.LoginRequest(username=username, password=w.password)
    )
    assert code == grpc.StatusCode.PERMISSION_DENIED and "inactive" in details


def test_login_then_refresh_round_trip(w):
    """Login issues typed tokens; RefreshToken mints a new access token."""
    username = w.db.identities[w.ids["own_admin"]].username
    code, _, login = run(
        w, "Login", auth_pb2.LoginRequest(username=username, password=w.password)
    )
    assert code == OK and login.token_type == "Bearer" and login.expires_in > 0
    assert login.identity.username == username
    claims = jwt.decode(login.refresh_token, options={"verify_signature": False})
    assert claims["type"] == "refresh"
    assert w.db.identities[w.ids["own_admin"]].last_login_at is not None

    code, _, ref = run(
        w,
        "RefreshToken",
        auth_pb2.RefreshTokenRequest(refresh_token=login.refresh_token),
    )
    assert code == OK and ref.access_token
    new = jwt.decode(ref.access_token, options={"verify_signature": False})
    assert new["type"] == "access" and new["auth_time"] == claims["auth_time"]


def test_refresh_requires_token(w):
    """An empty refresh token is INVALID_ARGUMENT."""
    code, details, _ = run(w, "RefreshToken", auth_pb2.RefreshTokenRequest())
    assert code == INV and "refresh_token" in details


def test_refresh_rejects_access_token(w):
    """An access token presented as a refresh token is UNAUTHENTICATED."""
    tok = token(w.app, w.ids["own_admin"], w.own, ttype="access")
    code, details, _ = run(
        w, "RefreshToken", auth_pb2.RefreshTokenRequest(refresh_token=tok)
    )
    assert (
        code == grpc.StatusCode.UNAUTHENTICATED and details == "Invalid refresh token"
    )


def test_refresh_inactive_identity(w):
    """A valid refresh token for an inactive identity is refused."""
    tok = token(w.app, w.ids["own_inactive"], w.own, ttype="refresh")
    code, details, _ = run(
        w, "RefreshToken", auth_pb2.RefreshTokenRequest(refresh_token=tok)
    )
    assert code == grpc.StatusCode.UNAUTHENTICATED and "inactive" in details


def test_refresh_exception_is_internal(w, monkeypatch):
    """A verifier crash is reported as INTERNAL, not leaked as an exception."""
    monkeypatch.setattr(
        ElderServicer, "_verify_jwt_token", MagicMock(side_effect=RuntimeError("kaput"))
    )
    code, details, _ = run(
        w, "RefreshToken", auth_pb2.RefreshTokenRequest(refresh_token="x")
    )
    assert code == grpc.StatusCode.INTERNAL and "kaput" in details


def test_verify_jwt_empty_token_is_none(w):
    """The shared verifier wrapper fails closed on an empty token."""
    assert w.svc._verify_jwt_token("") is None


def test_logout_success(w, as_caller):
    """Logout is a stateless success for a verified caller."""
    as_caller()
    code, _, resp = run(w, "Logout", auth_pb2.LogoutRequest())
    assert code == OK and resp.status.success


def test_get_current_identity(w, as_caller):
    """The caller's own identity is returned from the bearer subject."""
    as_caller()
    code, _, resp = run(w, "GetCurrentIdentity", auth_pb2.GetCurrentIdentityRequest())
    assert code == OK and resp.identity.id == w.ids["own_admin"]


def test_get_current_identity_service_token_not_found(w, as_caller):
    """A service-worker caller has no identity row: NOT_FOUND."""
    as_caller(ttype="service_worker", subject="svc-x")
    code, _, _ = run(w, "GetCurrentIdentity", auth_pb2.GetCurrentIdentityRequest())
    assert code == NF


def test_get_current_identity_foreign_subject(w, as_caller):
    """A subject that is not in the caller's tenant is NOT_FOUND."""
    as_caller(subject=w.ids["foreign_admin"])
    code, details, _ = run(
        w, "GetCurrentIdentity", auth_pb2.GetCurrentIdentityRequest()
    )
    assert code == NF and details == "User not found"


@pytest.mark.parametrize(
    "cur,new,code,frag",
    [
        ("", "n", INV, "current_password"),
        ("c", "", INV, "new_password"),
        ("c", "n", grpc.StatusCode.UNIMPLEMENTED, "REST"),
    ],
)
def test_change_password(w, as_caller, cur, new, code, frag):
    """ChangePassword validates input and then defers to the REST API."""
    as_caller()
    got, details, _ = run(
        w,
        "ChangePassword",
        auth_pb2.ChangePasswordRequest(current_password=cur, new_password=new),
    )
    assert got == code and frag in details


def test_validate_token_paths(w, as_caller):
    """ValidateToken: missing, garbage, own-tenant valid, foreign-tenant invalid."""
    as_caller()
    code, _, _ = run(w, "ValidateToken", auth_pb2.ValidateTokenRequest())
    assert code == INV
    _, _, bad = run(
        w, "ValidateToken", auth_pb2.ValidateTokenRequest(access_token="junk")
    )
    assert bad.valid is False
    own_tok = token(w.app, w.ids["own_admin"], w.own)
    _, _, good = run(
        w, "ValidateToken", auth_pb2.ValidateTokenRequest(access_token=own_tok)
    )
    assert good.valid and good.identity.id == w.ids["own_admin"]
    assert good.expires_at.seconds > 0
    foreign_tok = token(w.app, w.ids["foreign_admin"], w.foreign)
    _, _, other = run(
        w, "ValidateToken", auth_pb2.ValidateTokenRequest(access_token=foreign_tok)
    )
    assert other.valid is False


# --------------------------------------------------------------------------
# Identities
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "missing,expected",
    [("username", "username"), ("email", "email"), ("password", "password")],
)
def test_register_requires_fields(w, as_caller, missing, expected):
    """RegisterIdentity reports the first missing required field."""
    as_caller()
    fields = {"username": "u", "email": "e@example.test", "password": "p"}
    fields[missing] = ""
    code, details, _ = run(
        w, "RegisterIdentity", auth_pb2.RegisterIdentityRequest(**fields)
    )
    assert code == INV and expected in details


def test_register_creates_observer_in_caller_tenant(w, as_caller):
    """A service account is created as a non-superuser observer in-tenant."""
    as_caller()
    name = f"svc-{sfx()}"
    code, _, resp = run(
        w,
        "RegisterIdentity",
        auth_pb2.RegisterIdentityRequest(
            username=name,
            email=f"{name}@example.test",
            password=fake_secret("p"),
            display_name="Svc",
            identity_type=auth_pb2.IdentityType.SERVICE_ACCOUNT,
        ),
    )
    assert code == OK and resp.identity.username == name
    assert not resp.access_token and not resp.refresh_token
    row = w.db.identities[resp.identity.id]
    assert (row.tenant_id, row.portal_role, row.is_superuser) == (
        w.own,
        "observer",
        False,
    )
    assert row.identity_type == "service_account"


@pytest.mark.parametrize("dup", ["username", "email"])
def test_register_duplicate(w, as_caller, dup):
    """Duplicate usernames and emails are ALREADY_EXISTS."""
    as_caller()
    existing = w.db.identities[w.ids["foreign_admin"]]
    fields = {
        "username": f"x-{sfx()}",
        "email": f"x-{sfx()}@example.test",
        "password": "p",
    }
    fields[dup] = getattr(existing, dup)
    code, _, _ = run(w, "RegisterIdentity", auth_pb2.RegisterIdentityRequest(**fields))
    assert code == grpc.StatusCode.ALREADY_EXISTS


def test_list_identities_filters(w, as_caller):
    """ListIdentities is tenant-filtered and honours type/provider/active/search."""
    as_caller()
    req = auth_pb2.ListIdentitiesRequest(
        identity_type=auth_pb2.IdentityType.HUMAN,
        auth_provider=auth_pb2.AuthProvider.LOCAL,
        active_only=True,
        filters=common_pb2.FilterOptions(filters={"search": "covc-admin"}),
        pagination=common_pb2.PaginationRequest(page=1, per_page=10),
    )
    code, _, resp = run(w, "ListIdentities", req)
    ids = {i.id for i in resp.identities}
    assert code == OK and w.ids["own_admin"] in ids
    assert w.ids["foreign_admin"] not in ids and w.ids["own_inactive"] not in ids
    assert resp.pagination.per_page == 10 and resp.pagination.total >= 1


def test_list_identities_service_account_filter(w, as_caller):
    """Filtering by SERVICE_ACCOUNT excludes the seeded humans."""
    as_caller()
    req = auth_pb2.ListIdentitiesRequest(
        identity_type=auth_pb2.IdentityType.SERVICE_ACCOUNT
    )
    _, _, resp = run(w, "ListIdentities", req)
    assert w.ids["own_admin"] not in {i.id for i in resp.identities}


def test_get_identity_own_and_foreign(w, as_caller):
    """GetIdentity returns own rows and NOT_FOUND for foreign ids."""
    as_caller()
    code, _, resp = run(
        w, "GetIdentity", auth_pb2.GetIdentityRequest(id=w.ids["own_admin"])
    )
    assert code == OK and resp.identity.id == w.ids["own_admin"]
    code, _, _ = run(
        w, "GetIdentity", auth_pb2.GetIdentityRequest(id=w.ids["foreign_admin"])
    )
    assert code == NF


def test_update_identity_superuser_refused(w):
    """is_superuser can never be set over gRPC (checked before auth)."""
    code, details, _ = run(
        w, "UpdateIdentity", auth_pb2.UpdateIdentityRequest(id=1, is_superuser=True)
    )
    assert code == grpc.StatusCode.PERMISSION_DENIED and "is_superuser" in details


def test_update_identity_fields_and_foreign(w, as_caller):
    """UpdateIdentity writes own rows only; foreign ids are NOT_FOUND."""
    as_caller()
    iid = mk_identity(w.db, w.own, "observer")
    code, _, resp = run(
        w,
        "UpdateIdentity",
        auth_pb2.UpdateIdentityRequest(
            id=iid, email=f"n-{sfx()}@example.test", display_name="New", is_active=False
        ),
    )
    assert code == OK and resp.identity.display_name == "New"
    assert w.db.identities[iid].is_active is False
    code, _, _ = run(w, "UpdateIdentity", auth_pb2.UpdateIdentityRequest(id=iid))
    assert code == OK
    code, _, _ = run(
        w,
        "UpdateIdentity",
        auth_pb2.UpdateIdentityRequest(id=w.ids["foreign_admin"], display_name="pwn"),
    )
    assert code == NF and w.db.identities[w.ids["foreign_admin"]].full_name != "pwn"


def test_delete_identity(w, as_caller):
    """DeleteIdentity removes own rows and refuses foreign ids."""
    as_caller()
    iid = mk_identity(w.db, w.own, "observer")
    code, _, resp = run(w, "DeleteIdentity", auth_pb2.DeleteIdentityRequest(id=iid))
    assert code == OK and resp.status.success and w.db.identities[iid] is None
    code, _, _ = run(
        w, "DeleteIdentity", auth_pb2.DeleteIdentityRequest(id=w.ids["foreign_admin"])
    )
    assert code == NF and w.db.identities[w.ids["foreign_admin"]] is not None


# --------------------------------------------------------------------------
# Organizations
# --------------------------------------------------------------------------


def test_list_organizations_filters(w, as_caller):
    """ListOrganizations filters by parent and name within the tenant."""
    as_caller()
    name = w.db.organizations[w.ids["own_child"]].name
    req = organization_pb2.ListOrganizationsRequest(
        parent_id=w.ids["own_org"],
        filters=common_pb2.FilterOptions(filters={"name": name}),
    )
    code, _, resp = run(w, "ListOrganizations", req)
    assert code == OK and [o.id for o in resp.organizations] == [w.ids["own_child"]]


def test_get_organization(w, as_caller):
    """GetOrganization returns own orgs and NOT_FOUND for foreign ones."""
    as_caller()
    code, _, resp = run(
        w,
        "GetOrganization",
        organization_pb2.GetOrganizationRequest(id=w.ids["own_org"]),
    )
    assert code == OK and resp.organization.id == w.ids["own_org"]
    code, _, _ = run(
        w,
        "GetOrganization",
        organization_pb2.GetOrganizationRequest(id=w.ids["foreign_org"]),
    )
    assert code == NF


def test_create_organization_full_and_invalid(w, as_caller):
    """CreateOrganization validates name/parent/owner/group and stores tenant."""
    as_caller()
    code, details, _ = run(
        w, "CreateOrganization", organization_pb2.CreateOrganizationRequest()
    )
    assert code == INV and details == "name is required"
    name = f"new-{sfx()}"
    code, _, resp = run(
        w,
        "CreateOrganization",
        organization_pb2.CreateOrganizationRequest(
            name=name,
            description="d",
            parent_id=w.ids["own_org"],
            owner_identity_id=w.ids["own_admin"],
        ),
    )
    assert code == OK and resp.organization.parent_id == w.ids["own_org"]
    row = w.db.organizations[resp.organization.id]
    assert row.tenant_id == w.own and row.owner_identity_id == w.ids["own_admin"]


@pytest.mark.parametrize(
    "field,frag",
    [
        ("parent_id", "Parent organization"),
        ("owner_identity_id", "Owner identity"),
        ("owner_group_id", "owner_group_id"),
    ],
)
def test_create_organization_bad_refs(w, as_caller, field, frag):
    """Foreign parents/owners and owner groups are INVALID_ARGUMENT."""
    as_caller()
    value = {
        "parent_id": w.ids["foreign_org"],
        "owner_identity_id": w.ids["foreign_admin"],
        "owner_group_id": 1,
    }[field]
    code, details, _ = run(
        w,
        "CreateOrganization",
        organization_pb2.CreateOrganizationRequest(name="x", **{field: value}),
    )
    assert code == INV and frag in details


def test_update_organization(w, as_caller):
    """UpdateOrganization writes fields, rejects self-parenting and foreign ids."""
    as_caller()
    oid = mk_org(w.db, w.own)
    code, _, resp = run(
        w,
        "UpdateOrganization",
        organization_pb2.UpdateOrganizationRequest(
            id=oid,
            name="renamed",
            description="dd",
            parent_id=w.ids["own_org"],
            owner_identity_id=w.ids["own_admin"],
        ),
    )
    assert code == OK and resp.organization.name == "renamed"
    code, _, _ = run(
        w, "UpdateOrganization", organization_pb2.UpdateOrganizationRequest(id=oid)
    )
    assert code == OK
    code, details, _ = run(
        w,
        "UpdateOrganization",
        organization_pb2.UpdateOrganizationRequest(id=oid, parent_id=oid),
    )
    assert code == INV and "Parent" in details
    code, _, _ = run(
        w,
        "UpdateOrganization",
        organization_pb2.UpdateOrganizationRequest(id=w.ids["foreign_org"], name="x"),
    )
    assert code == NF


def test_delete_organization(w, as_caller):
    """Orgs with children cannot be deleted; leaf orgs can; foreign are NOT_FOUND."""
    as_caller()
    parent = mk_org(w.db, w.own)
    child = mk_org(w.db, w.own, parent_id=parent)
    code, _, _ = run(
        w, "DeleteOrganization", organization_pb2.DeleteOrganizationRequest(id=parent)
    )
    assert code == grpc.StatusCode.FAILED_PRECONDITION
    code, _, resp = run(
        w, "DeleteOrganization", organization_pb2.DeleteOrganizationRequest(id=child)
    )
    assert code == OK and resp.status.success and w.db.organizations[child] is None
    code, _, _ = run(
        w,
        "DeleteOrganization",
        organization_pb2.DeleteOrganizationRequest(id=w.ids["foreign_child"]),
    )
    assert code == NF


def test_org_children_and_hierarchy(w, as_caller):
    """Children list and hierarchy walk stay within the tenant."""
    as_caller()
    code, _, resp = run(
        w,
        "GetOrganizationChildren",
        organization_pb2.GetOrganizationChildrenRequest(id=w.ids["own_org"]),
    )
    assert code == OK and w.ids["own_child"] in {c.id for c in resp.children}
    code, _, resp = run(
        w,
        "GetOrganizationHierarchy",
        organization_pb2.GetOrganizationHierarchyRequest(id=w.ids["own_child"]),
    )
    assert code == OK and resp.root.id == w.ids["own_org"]
    assert w.ids["own_child"] in {o.id for o in resp.flattened_hierarchy}
    for rpc, req in (
        ("GetOrganizationChildren", organization_pb2.GetOrganizationChildrenRequest),
        ("GetOrganizationHierarchy", organization_pb2.GetOrganizationHierarchyRequest),
    ):
        code, _, _ = run(w, rpc, req(id=w.ids["foreign_org"]))
        assert code == NF


def test_hierarchy_stops_at_foreign_parent(w, as_caller):
    """An org whose parent is in another tenant is its own in-tenant root."""
    as_caller()
    oid = mk_org(w.db, w.own, parent_id=w.ids["foreign_org"])
    code, _, resp = run(
        w,
        "GetOrganizationHierarchy",
        organization_pb2.GetOrganizationHierarchyRequest(id=oid),
    )
    assert code == OK and resp.root.id == oid and list(resp.flattened_hierarchy) == []


# --------------------------------------------------------------------------
# Entities
# --------------------------------------------------------------------------


def test_list_entities_type_and_org_filters(w, as_caller):
    """ListEntities filters by type and org; foreign orgs yield an empty page."""
    as_caller()
    code, _, resp = run(
        w,
        "ListEntities",
        entity_pb2.ListEntitiesRequest(
            organization_id=w.ids["own_org"], entity_type=entity_pb2.EntityType.COMPUTE
        ),
    )
    assert code == OK and w.ids["own_e1"] in {e.id for e in resp.entities}
    _, _, resp = run(
        w,
        "ListEntities",
        entity_pb2.ListEntitiesRequest(organization_id=w.ids["foreign_org"]),
    )
    assert list(resp.entities) == [] and resp.pagination.total == 0


def test_entity_crud(w, as_caller):
    """Create, get, update (incl. move) and delete an entity in-tenant."""
    as_caller()
    code, _, resp = run(
        w,
        "CreateEntity",
        entity_pb2.CreateEntityRequest(
            organization_id=w.ids["own_org"],
            entity_type=entity_pb2.EntityType.VPC,
            name="vpc-1",
        ),
    )
    assert code == OK and resp.entity.entity_type == entity_pb2.EntityType.VPC
    eid = resp.entity.id
    code, _, got = run(w, "GetEntity", entity_pb2.GetEntityRequest(id=eid))
    assert code == OK and got.entity.name == "vpc-1"
    code, _, upd = run(
        w,
        "UpdateEntity",
        entity_pb2.UpdateEntityRequest(
            id=eid,
            name="vpc-2",
            entity_type=entity_pb2.EntityType.SUBNET,
            organization_id=w.ids["own_child"],
        ),
    )
    assert code == OK and upd.entity.organization_id == w.ids["own_child"]
    assert w.db.entities[eid].type == "subnet"
    code, _, _ = run(w, "UpdateEntity", entity_pb2.UpdateEntityRequest(id=eid))
    assert code == OK
    code, _, _ = run(
        w,
        "UpdateEntity",
        entity_pb2.UpdateEntityRequest(id=eid, organization_id=w.ids["foreign_org"]),
    )
    assert code == NF and w.db.entities[eid].organization_id == w.ids["own_child"]
    code, _, d = run(w, "DeleteEntity", entity_pb2.DeleteEntityRequest(id=eid))
    assert code == OK and d.status.success and w.db.entities[eid] is None


@pytest.mark.parametrize(
    "rpc,req",
    [
        ("GetEntity", lambda i: entity_pb2.GetEntityRequest(id=i)),
        ("UpdateEntity", lambda i: entity_pb2.UpdateEntityRequest(id=i, name="x")),
        ("DeleteEntity", lambda i: entity_pb2.DeleteEntityRequest(id=i)),
        (
            "GetEntityDependencies",
            lambda i: entity_pb2.GetEntityDependenciesRequest(id=i),
        ),
    ],
)
def test_entity_foreign_ids_not_found(w, as_caller, rpc, req):
    """Every per-entity RPC answers NOT_FOUND for another tenant's entity."""
    as_caller()
    code, _, _ = run(w, rpc, req(w.ids["foreign_e1"]))
    assert code == NF and w.db.entities[w.ids["foreign_e1"]] is not None


def test_create_entity_foreign_org(w, as_caller):
    """Creating an entity in a foreign org is NOT_FOUND."""
    as_caller()
    code, details, _ = run(
        w,
        "CreateEntity",
        entity_pb2.CreateEntityRequest(organization_id=w.ids["foreign_org"], name="x"),
    )
    assert code == NF and "Organization" in details


def test_entity_dependencies(w, as_caller):
    """GetEntityDependencies lists the tenant's edges touching the entity."""
    as_caller()
    code, _, resp = run(
        w,
        "GetEntityDependencies",
        entity_pb2.GetEntityDependenciesRequest(id=w.ids["own_e1"]),
    )
    assert code == OK and w.ids["own_dep"] in {d.id for d in resp.dependencies}


def test_batch_create_entities(w, as_caller):
    """Batch create reports foreign orgs as per-index errors."""
    as_caller()
    req = entity_pb2.BatchCreateEntitiesRequest(
        entities=[
            entity_pb2.CreateEntityRequest(organization_id=w.ids["own_org"], name="b1"),
            entity_pb2.CreateEntityRequest(
                organization_id=w.ids["foreign_org"], name="b2"
            ),
        ]
    )
    code, _, resp = run(w, "BatchCreateEntities", req)
    assert code == OK and [e.name for e in resp.entities] == ["b1"]
    assert list(resp.errors) == [
        f"Index 1: Organization {w.ids['foreign_org']} not found"
    ]


# --------------------------------------------------------------------------
# Dependencies
# --------------------------------------------------------------------------


def test_list_dependencies_filters(w, as_caller):
    """ListDependencies filters by source and target within the tenant."""
    as_caller()
    req = dependency_pb2.ListDependenciesRequest(
        source_entity_id=w.ids["own_e1"], target_entity_id=w.ids["own_e2"]
    )
    code, _, resp = run(w, "ListDependencies", req)
    assert code == OK and [d.id for d in resp.dependencies] == [w.ids["own_dep"]]


def test_dependency_crud(w, as_caller):
    """Create, get, update metadata/type and delete a dependency."""
    as_caller()
    code, _, resp = run(
        w,
        "CreateDependency",
        dependency_pb2.CreateDependencyRequest(
            source_entity_id=w.ids["own_e2"],
            target_entity_id=w.ids["own_e3"],
            metadata={"k": "v"},
        ),
    )
    assert code == OK
    did = resp.dependency.id
    assert w.db.dependencies[did].tenant_id == w.own
    code, _, got = run(w, "GetDependency", dependency_pb2.GetDependencyRequest(id=did))
    assert code == OK and got.dependency.source_entity_id == w.ids["own_e2"]
    code, _, upd = run(
        w,
        "UpdateDependency",
        dependency_pb2.UpdateDependencyRequest(
            id=did,
            dependency_type=entity_pb2.DependencyType.RELATED_TO,
            metadata={"k": "w"},
        ),
    )
    assert code == OK and w.db.dependencies[did].metadata == {"k": "w"}
    code, _, _ = run(
        w, "UpdateDependency", dependency_pb2.UpdateDependencyRequest(id=did)
    )
    assert code == OK
    code, _, d = run(
        w, "DeleteDependency", dependency_pb2.DeleteDependencyRequest(id=did)
    )
    assert code == OK and d.status.success and w.db.dependencies[did] is None


@pytest.mark.parametrize(
    "src,dst,code,frag",
    [
        (0, 1, INV, "source_entity_id"),
        (1, 0, INV, "target_entity_id"),
        ("foreign_e1", "own_e1", NF, "Source entity"),
        ("own_e1", "foreign_e1", NF, "Target entity"),
    ],
)
def test_create_dependency_invalid(w, as_caller, src, dst, code, frag):
    """Missing endpoints are INVALID_ARGUMENT; foreign endpoints NOT_FOUND."""
    as_caller()
    s = w.ids[src] if isinstance(src, str) else src
    t = w.ids[dst] if isinstance(dst, str) else dst
    got, details, _ = run(
        w,
        "CreateDependency",
        dependency_pb2.CreateDependencyRequest(source_entity_id=s, target_entity_id=t),
    )
    assert got == code and frag in details


@pytest.mark.parametrize(
    "rpc,req",
    [
        ("GetDependency", lambda i: dependency_pb2.GetDependencyRequest(id=i)),
        ("UpdateDependency", lambda i: dependency_pb2.UpdateDependencyRequest(id=i)),
        ("DeleteDependency", lambda i: dependency_pb2.DeleteDependencyRequest(id=i)),
    ],
)
def test_dependency_foreign_ids_not_found(w, as_caller, rpc, req):
    """Per-dependency RPCs answer NOT_FOUND for another tenant's dependency."""
    as_caller()
    code, _, _ = run(w, rpc, req(w.ids["foreign_dep"]))
    assert code == NF and w.db.dependencies[w.ids["foreign_dep"]] is not None


def test_bulk_dependencies(w, as_caller):
    """Bulk create/delete report per-item errors and only touch own rows."""
    as_caller()
    req = dependency_pb2.BulkCreateDependenciesRequest(
        dependencies=[
            dependency_pb2.CreateDependencyRequest(
                source_entity_id=w.ids["own_e3"], target_entity_id=w.ids["own_e1"]
            ),
            dependency_pb2.CreateDependencyRequest(
                source_entity_id=0, target_entity_id=1
            ),
            dependency_pb2.CreateDependencyRequest(
                source_entity_id=1, target_entity_id=0
            ),
            dependency_pb2.CreateDependencyRequest(
                source_entity_id=w.ids["own_e1"], target_entity_id=w.ids["foreign_e1"]
            ),
        ]
    )
    code, _, resp = run(w, "BulkCreateDependencies", req)
    assert code == OK and len(resp.dependencies) == 1
    assert [e.split(":")[0] for e in resp.errors] == ["Index 1", "Index 2", "Index 3"]
    new_id = resp.dependencies[0].id
    code, _, resp = run(
        w,
        "BulkDeleteDependencies",
        dependency_pb2.BulkDeleteDependenciesRequest(
            ids=[new_id, w.ids["foreign_dep"]]
        ),
    )
    assert code == OK and resp.deleted_count == 1
    assert list(resp.errors) == [f"Dependency {w.ids['foreign_dep']} not found"]
    assert w.db.dependencies[w.ids["foreign_dep"]] is not None


# --------------------------------------------------------------------------
# Graph
# --------------------------------------------------------------------------


def test_dependency_graph_by_org_and_entity(w, as_caller):
    """The graph is built per org or around an entity; neither selects INVALID."""
    as_caller()
    code, _, resp = run(
        w,
        "GetDependencyGraph",
        graph_pb2.GetDependencyGraphRequest(organization_id=w.ids["own_org"]),
    )
    assert code == OK and w.ids["own_e1"] in {n.id for n in resp.graph.nodes}
    assert resp.graph.metadata["truncated"] == "false"
    code, _, resp = run(
        w,
        "GetDependencyGraph",
        graph_pb2.GetDependencyGraphRequest(entity_id=w.ids["own_e1"], depth=1),
    )
    assert code == OK and w.ids["own_e2"] in {n.id for n in resp.graph.nodes}
    code, _, _ = run(w, "GetDependencyGraph", graph_pb2.GetDependencyGraphRequest())
    assert code == INV


@pytest.mark.parametrize("field", ["organization_id", "entity_id"])
def test_dependency_graph_foreign(w, as_caller, field):
    """Foreign org/entity ids are NOT_FOUND for the graph RPC."""
    as_caller()
    value = w.ids["foreign_org" if field == "organization_id" else "foreign_e1"]
    code, _, _ = run(
        w, "GetDependencyGraph", graph_pb2.GetDependencyGraphRequest(**{field: value})
    )
    assert code == NF


def test_analyze_graph_cycles_and_orphans(w, as_caller):
    """AnalyzeGraph reports cycles, orphans and statistics for an org."""
    as_caller()
    org = mk_org(w.db, w.own)
    a, b, lone = mk_entity(w.db, org), mk_entity(w.db, org), mk_entity(w.db, org)
    mk_dep(w.db, w.own, a, b)
    mk_dep(w.db, w.own, b, a)
    code, _, resp = run(
        w, "AnalyzeGraph", graph_pb2.AnalyzeGraphRequest(organization_id=org)
    )
    by = {r.analysis_type: r for r in resp.results}
    assert code == OK and resp.status.success
    assert sorted(by["circular_dependencies"].items[0].related_entity_ids) == sorted(
        [a, b]
    )
    assert [i.entity_id for i in by["orphaned_entities"].items] == [lone]
    assert by["statistics"].statistics["is_acyclic"] == "False"


def test_analyze_graph_empty_and_foreign(w, as_caller):
    """An org without entities reports nothing; a foreign org is NOT_FOUND."""
    as_caller()
    empty = mk_org(w.db, w.own)
    code, _, resp = run(
        w, "AnalyzeGraph", graph_pb2.AnalyzeGraphRequest(organization_id=empty)
    )
    assert code == OK and resp.status.message == "No entities to analyze"
    code, _, _ = run(
        w,
        "AnalyzeGraph",
        graph_pb2.AnalyzeGraphRequest(organization_id=w.ids["foreign_org"]),
    )
    assert code == NF


def test_find_path(w, as_caller):
    """FindPath returns the hop list, or path_found=False when none exists."""
    as_caller()
    code, _, resp = run(
        w,
        "FindPath",
        graph_pb2.FindPathRequest(
            source_entity_id=w.ids["own_e1"], target_entity_id=w.ids["own_e2"]
        ),
    )
    assert code == OK and resp.path_found and resp.paths[0].total_hops == 1
    lone = mk_entity(w.db, w.ids["own_org"])
    _, _, resp = run(
        w,
        "FindPath",
        graph_pb2.FindPathRequest(
            source_entity_id=w.ids["own_e1"], target_entity_id=lone
        ),
    )
    assert resp.path_found is False and resp.status.message == "No path exists"
    code, details, _ = run(
        w,
        "FindPath",
        graph_pb2.FindPathRequest(
            source_entity_id=w.ids["own_e1"], target_entity_id=w.ids["foreign_e1"]
        ),
    )
    assert code == NF and "Target" in details


def test_entity_impact(w, as_caller):
    """GetEntityImpact counts direct and indirect downstream entities."""
    as_caller()
    org = mk_org(w.db, w.own)
    a, b, c = (mk_entity(w.db, org) for _ in range(3))
    mk_dep(w.db, w.own, a, b)
    mk_dep(w.db, w.own, b, c)
    code, _, resp = run(
        w, "GetEntityImpact", graph_pb2.GetEntityImpactRequest(entity_id=a)
    )
    assert code == OK
    assert (
        resp.impact.direct_dependencies == 1 and resp.impact.indirect_dependencies == 2
    )
    assert sorted(e.id for e in resp.impact.affected_entities) == sorted([b, c])
    assert resp.impact.impact_score == 1 + 2 * 2
    lone = mk_entity(w.db, org)
    _, _, resp = run(
        w, "GetEntityImpact", graph_pb2.GetEntityImpactRequest(entity_id=lone)
    )
    assert resp.impact.impact_score == 0
    code, _, _ = run(
        w,
        "GetEntityImpact",
        graph_pb2.GetEntityImpactRequest(entity_id=w.ids["foreign_e1"]),
    )
    assert code == NF


def test_health_check(w):
    """HealthCheck reports healthy without auth."""
    code, _, resp = run(w, "HealthCheck", common_pb2.Empty())
    assert code == OK and resp.success and resp.details["service"] == "elder-grpc"


def test_create_timestamp_helper(w):
    """``_create_timestamp`` maps None to epoch zero and keeps microseconds."""
    from datetime import UTC, datetime

    assert w.svc._create_timestamp(None).seconds == 0
    ts = w.svc._create_timestamp(datetime(2026, 1, 2, 3, 4, 5, 6000, tzinfo=UTC))
    assert ts.nanos == 6_000_000 and ts.seconds > 0


# --------------------------------------------------------------------------
# Failing database -> INTERNAL
# --------------------------------------------------------------------------

_BROKEN_CASES = [
    ("Login", lambda: auth_pb2.LoginRequest(username="u", password="p")),
    ("GetCurrentIdentity", auth_pb2.GetCurrentIdentityRequest),
    (
        "RegisterIdentity",
        lambda: auth_pb2.RegisterIdentityRequest(username="u", email="e", password="p"),
    ),
    ("ValidateToken", None),
    ("ListIdentities", auth_pb2.ListIdentitiesRequest),
    ("GetIdentity", lambda: auth_pb2.GetIdentityRequest(id=1)),
    ("UpdateIdentity", lambda: auth_pb2.UpdateIdentityRequest(id=1)),
    ("DeleteIdentity", lambda: auth_pb2.DeleteIdentityRequest(id=1)),
    ("ListOrganizations", organization_pb2.ListOrganizationsRequest),
    ("GetOrganization", lambda: organization_pb2.GetOrganizationRequest(id=1)),
    (
        "CreateOrganization",
        lambda: organization_pb2.CreateOrganizationRequest(name="n", parent_id=1),
    ),
    ("UpdateOrganization", lambda: organization_pb2.UpdateOrganizationRequest(id=1)),
    ("DeleteOrganization", lambda: organization_pb2.DeleteOrganizationRequest(id=1)),
    (
        "GetOrganizationChildren",
        lambda: organization_pb2.GetOrganizationChildrenRequest(id=1),
    ),
    (
        "GetOrganizationHierarchy",
        lambda: organization_pb2.GetOrganizationHierarchyRequest(id=1),
    ),
    ("ListEntities", entity_pb2.ListEntitiesRequest),
    ("GetEntity", lambda: entity_pb2.GetEntityRequest(id=1)),
    ("CreateEntity", lambda: entity_pb2.CreateEntityRequest(organization_id=1)),
    ("UpdateEntity", lambda: entity_pb2.UpdateEntityRequest(id=1)),
    ("DeleteEntity", lambda: entity_pb2.DeleteEntityRequest(id=1)),
    ("GetEntityDependencies", lambda: entity_pb2.GetEntityDependenciesRequest(id=1)),
    (
        "BatchCreateEntities",
        lambda: entity_pb2.BatchCreateEntitiesRequest(
            entities=[entity_pb2.CreateEntityRequest()]
        ),
    ),
    ("ListDependencies", dependency_pb2.ListDependenciesRequest),
    ("GetDependency", lambda: dependency_pb2.GetDependencyRequest(id=1)),
    (
        "CreateDependency",
        lambda: dependency_pb2.CreateDependencyRequest(
            source_entity_id=1, target_entity_id=2
        ),
    ),
    ("UpdateDependency", lambda: dependency_pb2.UpdateDependencyRequest(id=1)),
    ("DeleteDependency", lambda: dependency_pb2.DeleteDependencyRequest(id=1)),
    (
        "GetDependencyGraph",
        lambda: graph_pb2.GetDependencyGraphRequest(organization_id=1),
    ),
    ("AnalyzeGraph", lambda: graph_pb2.AnalyzeGraphRequest(organization_id=1)),
    (
        "FindPath",
        lambda: graph_pb2.FindPathRequest(source_entity_id=1, target_entity_id=2),
    ),
    ("GetEntityImpact", lambda: graph_pb2.GetEntityImpactRequest(entity_id=1)),
]


@pytest.mark.parametrize("rpc,make", _BROKEN_CASES, ids=[c[0] for c in _BROKEN_CASES])
def test_db_failure_is_internal(w, as_caller, rpc, make):
    """Any database failure is mapped to INTERNAL with the operation named."""
    as_caller()
    broken_db = MagicMock(side_effect=RuntimeError("db down"))
    broken_db.identities.__getitem__.side_effect = RuntimeError("db down")
    broken_app = MagicMock()
    broken_app.db = broken_db
    broken_app.config = w.app.config
    svc = ElderServicer(broken_app)
    if make is None:
        req = auth_pb2.ValidateTokenRequest(
            access_token=token(w.app, w.ids["own_admin"], w.own)
        )
        svc._verify_jwt_token = w.svc._verify_jwt_token
    else:
        req = make()
    ctx = Ctx()
    getattr(svc, rpc)(req, ctx)
    assert ctx.code == grpc.StatusCode.INTERNAL and "db down" in ctx.details


@pytest.mark.parametrize(
    "rpc,req",
    [
        (
            "BulkCreateDependencies",
            dependency_pb2.BulkCreateDependenciesRequest(
                dependencies=[
                    dependency_pb2.CreateDependencyRequest(
                        source_entity_id=1, target_entity_id=2
                    )
                ]
            ),
        ),
        (
            "BulkDeleteDependencies",
            dependency_pb2.BulkDeleteDependenciesRequest(ids=[1]),
        ),
    ],
)
def test_bulk_item_failures_are_per_item_errors(w, as_caller, rpc, req):
    """A failing row lookup inside a bulk RPC becomes a per-item error string."""
    as_caller()
    broken_app = MagicMock()
    broken_app.db = MagicMock(side_effect=RuntimeError("row boom"))
    svc = ElderServicer(broken_app)
    ctx = Ctx()
    resp = svc.__getattribute__(rpc)(req, ctx)
    assert ctx.code == OK and "row boom" in resp.errors[0]


def test_batch_entities_insert_failure_is_per_item(w, as_caller, monkeypatch):
    """An insert failure in BatchCreateEntities is reported for that index only."""
    as_caller()
    monkeypatch.setattr(
        ElderServicer,
        "_entity_insert_data",
        MagicMock(side_effect=RuntimeError("bad row")),
    )
    req = entity_pb2.BatchCreateEntitiesRequest(
        entities=[
            entity_pb2.CreateEntityRequest(organization_id=w.ids["own_org"], name="z")
        ]
    )
    code, _, resp = run(w, "BatchCreateEntities", req)
    assert code == OK and list(resp.errors) == ["Index 0: bad row"]


def test_logout_and_health_internal_paths(w, as_caller, monkeypatch):
    """Logout/HealthCheck map a response-building failure to INTERNAL."""
    as_caller()
    monkeypatch.setattr(
        ElderServicer,
        "_create_status_response",
        MagicMock(
            side_effect=[
                RuntimeError("x"),
                RuntimeError("y"),
                common_pb2.StatusResponse(),
            ]
        ),
    )
    code, _, _ = run(w, "Logout", auth_pb2.LogoutRequest())
    assert code == grpc.StatusCode.INTERNAL
    code, _, _ = run(w, "HealthCheck", common_pb2.Empty())
    assert code == grpc.StatusCode.INTERNAL


def test_change_password_internal_path(w, as_caller, monkeypatch):
    """A failure inside ChangePassword is reported as INTERNAL."""
    as_caller()
    broken_app = MagicMock()
    type(broken_app).db = property(
        lambda self: (_ for _ in ()).throw(RuntimeError("no db"))
    )
    svc = ElderServicer(broken_app)
    ctx = Ctx()
    svc.ChangePassword(
        auth_pb2.ChangePasswordRequest(current_password="a", new_password="b"), ctx
    )
    assert ctx.code == grpc.StatusCode.INTERNAL


def test_scope_constants_match_rest():
    """The gRPC scope tables accept the REST ``infrastructure:*`` scopes."""
    assert (
        "infrastructure:read" in es.ORG_READ and "infrastructure:write" in es.DEP_WRITE
    )
