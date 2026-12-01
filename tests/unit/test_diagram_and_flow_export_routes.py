"""Unit tests for diagram and flow (pipeline) image/JSON export routes."""

import base64
import io
import json
import sys
import types
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image

try:
    import google.cloud.firestore_v1  # noqa: F401
except ImportError:
    _g_mod = sys.modules.setdefault("google", types.ModuleType("google"))
    _gc_mod = sys.modules.setdefault("google.cloud", types.ModuleType("google.cloud"))
    _g_mod.cloud = _gc_mod
    _fs_mod = types.ModuleType("google.cloud.firestore_v1")
    _fs_mod.aggregation = types.ModuleType("google.cloud.firestore_v1.aggregation")
    sys.modules["google.cloud.firestore_v1"] = _fs_mod
    _gc_mod.firestore_v1 = _fs_mod

from pydal import DAL, Field
from quart import Quart, g, request

from apps.api.modules.diagrams.routes.export import export_bp
from apps.api.modules.flows.routes.pipelines import bp as flows_bp


def _build_test_db() -> DAL:
    """Create an in-memory SQLite PyDAL instance with diagram and flow tables."""
    db = DAL("sqlite:memory")

    db.define_table(
        "dg_diagrams",
        Field("tenant_id", "integer"),
        Field("village_id", "string"),
        Field("title", "string"),
        Field("owner_identity_id", "integer"),
        Field("is_public", "boolean", default=False),
        Field("status", "string", default="draft"),
        Field("created_at", "datetime"),
        Field("updated_at", "datetime"),
    )
    db.define_table(
        "dg_diagram_versions",
        Field("diagram_id", "integer"),
        Field("tenant_id", "integer"),
        Field("version_number", "integer"),
        Field("content_json", "json"),
        Field("created_at", "datetime"),
    )
    db.define_table(
        "dg_shares",
        Field("diagram_id", "integer"),
        Field("shared_with_identity_id", "integer"),
        Field("permission", "string"),
    )
    db.define_table(
        "dg_shapes",
        Field("diagram_id", "integer"),
        Field("shape_id", "string"),
        Field("shape_type", "string"),
        Field("label", "string"),
        Field("x", "double"),
        Field("y", "double"),
        Field("width", "double"),
        Field("height", "double"),
        Field("fill_color", "string"),
        Field("stroke_color", "string"),
    )
    db.define_table(
        "dg_connectors",
        Field("diagram_id", "integer"),
        Field("connector_id", "string"),
        Field("source_shape_id", "integer"),
        Field("target_shape_id", "integer"),
        Field("label", "string"),
    )

    db.define_table(
        "iceflows_credentials",
        Field("tenant_id", "integer"),
        Field("credential_id", "string"),
        Field("name", "string"),
        Field("provider", "string"),
    )
    db.define_table(
        "iceflows",
        Field("tenant_id", "integer"),
        Field("flow_id", "string"),
        Field("village_id", "string"),
        Field("name", "string"),
        Field("description", "text"),
        Field("repository_url", "string"),
        Field("repository_provider", "string"),
        Field("repository_name", "string"),
        Field("default_branch", "string"),
        Field("credential_id", "integer"),
        Field("gitops_enabled", "boolean", default=False),
        Field("gitops_repo_url", "string"),
        Field("gitops_branch", "string"),
        Field("gitops_path", "string"),
        Field("status", "string", default="draft"),
        Field("is_enabled", "boolean", default=True),
        Field("created_by_identity_id", "integer"),
        Field("tags", "json"),
        Field("created_at", "datetime"),
        Field("updated_at", "datetime"),
    )
    db.define_table(
        "iceflows_stages",
        Field("tenant_id", "integer"),
        Field("stage_id", "string"),
        Field("flow_id", "integer"),
        Field("stage_order", "integer"),
        Field("branch_name", "string"),
        Field("display_name", "string"),
        Field("description", "text"),
        Field("is_production", "boolean", default=False),
        Field("auto_promote", "boolean", default=False),
        Field("require_approval", "boolean", default=True),
        Field("min_approvers", "integer", default=1),
        Field("override_min_approvers", "integer", default=2),
        Field("day_restrictions", "json"),
        Field("time_restrictions", "json"),
        Field("notification_config", "json"),
        Field("is_enabled", "boolean", default=True),
        Field("created_at", "datetime"),
        Field("updated_at", "datetime"),
    )
    db.define_table(
        "iceflows_stage_tests",
        Field("tenant_id", "integer"),
        Field("stage_id", "integer"),
        Field("name", "string"),
        Field("test_type", "string"),
        Field("execution_order", "integer", default=0),
    )
    db.define_table(
        "iceflows_stage_calls",
        Field("tenant_id", "integer"),
        Field("stage_id", "integer"),
        Field("name", "string"),
        Field("call_type", "string"),
        Field("execution_order", "integer", default=0),
    )
    db.define_table(
        "iceflows_stage_approvers",
        Field("tenant_id", "integer"),
        Field("stage_id", "integer"),
        Field("role", "string"),
    )
    db.define_table(
        "iceflows_stage_reviews",
        Field("tenant_id", "integer"),
        Field("stage_id", "integer"),
        Field("review_type", "string"),
    )

    now = datetime.now(UTC)

    # Tenant 1 diagram (owned by identity 10)
    d1 = db.dg_diagrams.insert(
        tenant_id=1,
        village_id="vid_d1",
        title="Arch Diagram",
        owner_identity_id=10,
        is_public=False,
        created_at=now,
        updated_at=now,
    )
    db.dg_diagram_versions.insert(
        diagram_id=d1,
        tenant_id=1,
        version_number=1,
        content_json={
            "nodes": [
                {
                    "id": "n1",
                    "type": "rectangle",
                    "position": {"x": 50, "y": 50},
                    "data": {"label": "API Gateway"},
                },
                {
                    "id": "n2",
                    "type": "rounded",
                    "position": {"x": 300, "y": 50},
                    "data": {"label": "Worker"},
                },
            ],
            "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
        },
        created_at=now,
    )

    # Tenant 1 private diagram owned by identity 99
    d_priv = db.dg_diagrams.insert(
        tenant_id=1,
        village_id="vid_dpriv",
        title="Private Diagram",
        owner_identity_id=99,
        is_public=False,
        created_at=now,
        updated_at=now,
    )
    db.dg_diagram_versions.insert(
        diagram_id=d_priv,
        tenant_id=1,
        version_number=1,
        content_json={"nodes": [], "edges": []},
        created_at=now,
    )

    # Tenant 2 diagram
    d_t2 = db.dg_diagrams.insert(
        tenant_id=2,
        village_id="vid_dt2",
        title="Tenant 2 Diagram",
        owner_identity_id=20,
        is_public=True,
        created_at=now,
        updated_at=now,
    )
    db.dg_diagram_versions.insert(
        diagram_id=d_t2,
        tenant_id=2,
        version_number=1,
        content_json={"nodes": [], "edges": []},
        created_at=now,
    )

    # Tenant 1 flow pipeline with 2 stages
    f1 = db.iceflows.insert(
        tenant_id=1,
        flow_id="flow-uuid-1",
        village_id="vid_f1",
        name="Release Pipeline",
        description="Main CI/CD",
        repository_url="https://github.com/penguintechinc/elder",
        repository_provider="github",
        repository_name="elder",
        default_branch="main",
        status="active",
        is_enabled=True,
        created_by_identity_id=10,
        tags=["release"],
        created_at=now,
        updated_at=now,
    )
    s1 = db.iceflows_stages.insert(
        tenant_id=1,
        stage_id="st-1",
        flow_id=f1,
        stage_order=1,
        branch_name="alpha",
        display_name="Alpha",
        is_production=False,
        created_at=now,
        updated_at=now,
    )
    db.iceflows_stages.insert(
        tenant_id=1,
        stage_id="st-2",
        flow_id=f1,
        stage_order=2,
        branch_name="main",
        display_name="Production",
        is_production=True,
        created_at=now,
        updated_at=now,
    )
    db.iceflows_stage_tests.insert(
        tenant_id=1,
        stage_id=s1,
        name="Unit Tests",
        test_type="unit",
        execution_order=1,
    )

    # Tenant 2 flow pipeline
    db.iceflows.insert(
        tenant_id=2,
        flow_id="flow-uuid-2",
        village_id="vid_f2",
        name="Other Tenant Flow",
        repository_url="https://github.com/penguintechinc/other",
        repository_provider="github",
        status="draft",
        is_enabled=True,
        created_by_identity_id=20,
        created_at=now,
        updated_at=now,
    )

    db.commit()
    db._test_ids = {"d1": d1, "d_priv": d_priv, "d_t2": d_t2, "f1": f1, "f2": 2}
    return db


def _build_test_app(db: DAL) -> Quart:
    """Create a Quart app with diagram export and flow blueprints."""
    app = Quart(__name__)
    app.db = db
    app.register_blueprint(export_bp, url_prefix="/api/v1/diagrams")
    app.register_blueprint(flows_bp, url_prefix="/api/v1/flows")

    @app.before_request
    async def _inject_claims():
        if request.headers.get("X-Test-Auth") != "1":
            g.claims = {}
            return
        tenant = request.headers.get("X-Test-Tenant", "")
        identity = request.headers.get("X-Test-Identity")
        scopes = [s for s in request.headers.get("X-Test-Scopes", "").split(",") if s]
        g.claims = {
            "tenant": tenant,
            "identity_id": int(identity) if identity else None,
            "scope": scopes,
        }

    return app


def _mock_current_user():
    if request.headers.get("X-Test-Auth") != "1":
        return None
    return SimpleNamespace(
        id=int(request.headers.get("X-Test-Identity", "10")),
        username="tester",
        is_superuser=False,
    )


def _auth_headers(
    tenant: str = "1",
    identity: str = "10",
    scopes: str = "diagrams:read,flows:read",
    extra: dict | None = None,
) -> dict[str, str]:
    headers = {
        "X-Test-Auth": "1",
        "X-Test-Tenant": tenant,
        "X-Test-Identity": identity,
        "X-Test-Scopes": scopes,
    }
    if extra:
        headers.update(extra)
    return headers


@pytest.fixture
def client_and_ids():
    db = _build_test_db()
    app = _build_test_app(db)
    with patch(
        "apps.api.auth.decorators.get_current_user", side_effect=_mock_current_user
    ):
        yield app.test_client(), db._test_ids


@pytest.mark.asyncio
async def test_diagram_export_svg_png_jpg_raw(client_and_ids):
    client, ids = client_and_ids
    d1 = ids["d1"]

    # SVG default transparent=true (no opaque background rect)
    resp_svg = await client.get(
        f"/api/v1/diagrams/{d1}/export/svg", headers=_auth_headers()
    )
    assert resp_svg.status_code == 200
    assert "image/svg+xml" in resp_svg.content_type
    assert resp_svg.headers.get("ETag")
    svg_text = await resp_svg.get_data(as_text=True)
    assert "<svg" in svg_text
    assert "API Gateway" in svg_text

    # PNG default transparent=true preserves alpha channel
    resp_png = await client.get(
        f"/api/v1/diagrams/{d1}/export/png", headers=_auth_headers()
    )
    assert resp_png.status_code == 200
    assert resp_png.content_type == "image/png"
    assert resp_png.headers.get("ETag")
    png_bytes = await resp_png.get_data()
    assert png_bytes.startswith(b"\x89PNG")
    img_png = Image.open(io.BytesIO(png_bytes))
    assert img_png.mode == "RGBA"

    # PNG transparent=false with custom bg composites onto solid background
    resp_png_opaque = await client.get(
        f"/api/v1/diagrams/{d1}/export/png?transparent=false&bg=%23112233",
        headers=_auth_headers(),
    )
    assert resp_png_opaque.status_code == 200
    img_opaque = Image.open(io.BytesIO(await resp_png_opaque.get_data()))
    assert img_opaque.getpixel((0, 0))[:3] == (0x11, 0x22, 0x33)

    # JPG always opaque RGB
    resp_jpg = await client.get(
        f"/api/v1/diagrams/{d1}/export/jpg?transparent=true&bg=%23ffffff",
        headers=_auth_headers(),
    )
    assert resp_jpg.status_code == 200
    assert resp_jpg.content_type == "image/jpeg"
    jpg_bytes = await resp_jpg.get_data()
    assert jpg_bytes.startswith(b"\xff\xd8\xff")
    img_jpg = Image.open(io.BytesIO(jpg_bytes))
    assert img_jpg.mode == "RGB"


@pytest.mark.asyncio
async def test_diagram_export_base64_and_etag_304(client_and_ids):
    client, ids = client_and_ids
    d1 = ids["d1"]

    resp = await client.get(
        f"/api/v1/diagrams/{d1}/export/png?encoding=base64",
        headers=_auth_headers(),
    )
    assert resp.status_code == 200
    body = json.loads(await resp.get_data(as_text=True))
    assert body["format"] == "png"
    assert body["mime_type"] == "image/png"
    assert body["encoding"] == "base64"
    assert isinstance(body["cached"], bool)
    assert body["etag"]
    decoded = base64.b64decode(body["data"])
    assert decoded.startswith(b"\x89PNG")

    # If-None-Match returns 304 Not Modified
    etag = resp.headers["ETag"]
    resp_304 = await client.get(
        f"/api/v1/diagrams/{d1}/export/png?encoding=base64",
        headers=_auth_headers(extra={"If-None-Match": etag}),
    )
    assert resp_304.status_code == 304
    assert resp_304.headers.get("ETag") == etag


@pytest.mark.asyncio
async def test_diagram_export_auth_tenant_and_validation(client_and_ids):
    client, ids = client_and_ids
    d1 = ids["d1"]

    # Unauthenticated -> 401
    resp_401 = await client.get(f"/api/v1/diagrams/{d1}/export/png")
    assert resp_401.status_code == 401

    # Missing diagrams:read scope -> 403
    resp_403_scope = await client.get(
        f"/api/v1/diagrams/{d1}/export/png",
        headers=_auth_headers(scopes="flows:read"),
    )
    assert resp_403_scope.status_code == 403

    # Missing tenant -> 403
    resp_403_tenant = await client.get(
        f"/api/v1/diagrams/{d1}/export/png",
        headers=_auth_headers(tenant=""),
    )
    assert resp_403_tenant.status_code == 403

    # Cross-tenant & private diagram -> 404 BEFORE accessing S3 cache
    with patch("apps.api.modules.diagrams.routes.export.get_or_render") as mock_render:
        resp_t2 = await client.get(
            f"/api/v1/diagrams/{ids['d_t2']}/export/png",
            headers=_auth_headers(tenant="1"),
        )
        assert resp_t2.status_code == 404

        resp_priv = await client.get(
            f"/api/v1/diagrams/{ids['d_priv']}/export/png",
            headers=_auth_headers(tenant="1", identity="10"),
        )
        assert resp_priv.status_code == 404
        mock_render.assert_not_called()

    # Invalid format -> 400
    resp_400_fmt = await client.get(
        f"/api/v1/diagrams/{d1}/export/gif", headers=_auth_headers()
    )
    assert resp_400_fmt.status_code == 400

    # Invalid bg -> 400
    resp_400_bg = await client.get(
        f"/api/v1/diagrams/{d1}/export/png?bg=red", headers=_auth_headers()
    )
    assert resp_400_bg.status_code == 400

    # Kill-switch disables raster export -> 501
    with patch(
        "apps.api.modules.diagrams.routes.export.flag_enabled", return_value=True
    ):
        resp_501 = await client.get(
            f"/api/v1/diagrams/{d1}/export/png", headers=_auth_headers()
        )
        assert resp_501.status_code == 501


@pytest.mark.asyncio
async def test_flow_pipeline_export_routes(client_and_ids):
    client, ids = client_and_ids
    f1 = ids["f1"]

    # SVG
    resp_svg = await client.get(
        f"/api/v1/flows/pipelines/{f1}/export/svg", headers=_auth_headers()
    )
    assert resp_svg.status_code == 200
    assert "image/svg+xml" in resp_svg.content_type
    svg_text = await resp_svg.get_data(as_text=True)
    assert "<svg" in svg_text
    assert "Alpha" in svg_text
    assert "Production" in svg_text

    # PNG base64 + ETag 304
    resp_png = await client.get(
        f"/api/v1/flows/pipelines/{f1}/export/png?encoding=base64",
        headers=_auth_headers(),
    )
    assert resp_png.status_code == 200
    body = json.loads(await resp_png.get_data(as_text=True))
    assert body["format"] == "png"
    assert body["mime_type"] == "image/png"
    assert body["encoding"] == "base64"
    assert base64.b64decode(body["data"]).startswith(b"\x89PNG")

    resp_304 = await client.get(
        f"/api/v1/flows/pipelines/{f1}/export/png?encoding=base64",
        headers=_auth_headers(extra={"If-None-Match": resp_png.headers["ETag"]}),
    )
    assert resp_304.status_code == 304

    # JPG
    resp_jpg = await client.get(
        f"/api/v1/flows/pipelines/{f1}/export/jpg", headers=_auth_headers()
    )
    assert resp_jpg.status_code == 200
    assert resp_jpg.content_type == "image/jpeg"
    assert (await resp_jpg.get_data()).startswith(b"\xff\xd8\xff")

    # JSON
    resp_json = await client.get(
        f"/api/v1/flows/pipelines/{f1}/export/json", headers=_auth_headers()
    )
    assert resp_json.status_code == 200
    flow_data = json.loads(await resp_json.get_data(as_text=True))
    assert flow_data["name"] == "Release Pipeline"
    assert len(flow_data["stages"]) == 2

    # Missing flows:read scope -> 403
    resp_403 = await client.get(
        f"/api/v1/flows/pipelines/{f1}/export/png",
        headers=_auth_headers(scopes="diagrams:read"),
    )
    assert resp_403.status_code == 403

    # Cross-tenant -> 404 BEFORE accessing S3 cache
    with patch("apps.api.modules.flows.routes.pipelines.get_or_render") as mock_render:
        resp_404 = await client.get(
            f"/api/v1/flows/pipelines/{ids['f2']}/export/png",
            headers=_auth_headers(tenant="1"),
        )
        assert resp_404.status_code == 404
        mock_render.assert_not_called()

    # Invalid format -> 400
    resp_400 = await client.get(
        f"/api/v1/flows/pipelines/{f1}/export/bmp", headers=_auth_headers()
    )
    assert resp_400.status_code == 400
