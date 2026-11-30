"""Unit tests for backend empty-data, 404-on-empty, and penguin_dal compatibility fixes."""

import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from quart import Quart, g

try:
    import croniter  # noqa: F401
except ImportError:
    sys.modules["croniter"] = MagicMock()

from apps.api.api.v1.logs import get_logs, search_logs
from apps.api.modules.access_reviews.routes.access_reviews import get_my_reviews
from apps.api.modules.flows.routes.promotions import get_promotion, list_promotions
from apps.api.modules.services_oncall.routes.on_call_rotations_history import (
    get_shift_history,
)
from apps.api.services.access_review.service import AccessReviewService
from apps.api.services.costs.cost_service import CostService


def _unwrap(fn):
    """Unwrap decorator layers to get the underlying route coroutine/function."""
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _make_field(name: str):
    """Build a minimal FieldProxy-like object supporting PyDAL query operators."""
    field = MagicMock()
    field.name = name
    for op in (
        "__eq__",
        "__ne__",
        "__lt__",
        "__le__",
        "__gt__",
        "__ge__",
        "__invert__",
    ):
        getattr(field, op).return_value = MagicMock()
    field.belongs.return_value = MagicMock()
    return field


class _FakeTable:
    """Fake PyDAL table whose attributes return FieldProxy-like mocks."""

    def __init__(self, name: str):
        self._name = name
        self._fields: dict[str, MagicMock] = {}

    def __getattr__(self, item: str):
        if item.startswith("_"):
            raise AttributeError(item)
        if item not in self._fields:
            self._fields[item] = _make_field(f"{self._name}.{item}")
        return self._fields[item]


class _FakeDB:
    """Lightweight fake DB supporting db(query).count() / .select() / .update()."""

    def __init__(self):
        self._tables: dict[str, _FakeTable] = {}
        self.call_log: list[tuple[str, dict]] = []
        self.count_value = 0
        self.select_queue: list[list] = []
        self.update_calls: list[dict] = []

    def __getattr__(self, item: str):
        if item.startswith("_"):
            raise AttributeError(item)
        if item not in self._tables:
            self._tables[item] = _FakeTable(item)
        return self._tables[item]

    def __call__(self, query=None):
        db = self

        class _QuerySet:
            def count(self_qs):
                db.call_log.append(("count", {}))
                return db.count_value

            def select(self_qs, *args, **kwargs):
                assert "join" not in kwargs, "penguin_dal does not support join="
                assert (
                    "distinct" not in kwargs
                ), "penguin_dal does not support distinct="
                db.call_log.append(("select", kwargs))
                if db.select_queue:
                    return db.select_queue.pop(0)
                return []

            def first(self_qs):
                rows = self_qs.select()
                return rows[0] if rows else None

            def update(self_qs, **kwargs):
                db.update_calls.append(kwargs)
                return 1

        return _QuerySet()


@pytest.mark.asyncio
async def test_get_shift_history_empty():
    """get_shift_history returns 200 with empty items when there are 0 shifts."""
    app = Quart(__name__)
    db = _FakeDB()
    db.count_value = 0
    db.select_queue = [[]]

    app.db = db

    async def _fake_validate(table, resource_id, label):
        return SimpleNamespace(id=resource_id), None

    async with app.test_request_context("/1/history"):
        with patch(
            "apps.api.modules.services_oncall.routes.on_call_rotations_history.validate_resource_exists",
            side_effect=_fake_validate,
        ):
            resp, status = await _unwrap(get_shift_history)(1)

    assert status == 200
    payload = await resp.get_json()
    assert payload["items"] == []
    assert payload["total"] == 0


@pytest.mark.asyncio
async def test_get_shift_history_with_missing_identity():
    """get_shift_history handles shifts whose identity_id has no matching identity."""
    app = Quart(__name__)
    db = _FakeDB()
    db.count_value = 2
    shifts = [
        SimpleNamespace(
            id=10,
            rotation_id=1,
            identity_id=101,
            shift_start="2026-01-01T00:00:00Z",
            shift_end="2026-01-02T00:00:00Z",
            is_override=False,
            override_id=None,
            alerts_received=1,
            incidents_created=0,
            created_at="2026-01-01T00:00:00Z",
        ),
        SimpleNamespace(
            id=11,
            rotation_id=1,
            identity_id=999,
            shift_start="2026-01-02T00:00:00Z",
            shift_end="2026-01-03T00:00:00Z",
            is_override=False,
            override_id=None,
            alerts_received=0,
            incidents_created=0,
            created_at="2026-01-02T00:00:00Z",
        ),
    ]
    identities = [SimpleNamespace(id=101, username="alice")]
    db.select_queue = [shifts, identities]
    app.db = db

    async def _fake_validate(table, resource_id, label):
        return SimpleNamespace(id=resource_id), None

    async with app.test_request_context("/1/history"):
        with patch(
            "apps.api.modules.services_oncall.routes.on_call_rotations_history.validate_resource_exists",
            side_effect=_fake_validate,
        ):
            resp, status = await _unwrap(get_shift_history)(1)

    assert status == 200
    payload = await resp.get_json()
    assert payload["total"] == 2
    assert payload["items"][0]["identity_name"] == "alice"
    assert payload["items"][1]["identity_name"] is None


def test_access_review_list_and_owner_empty_assignments():
    """list_reviews(reviewer_id=...) and get_reviews_for_owner return empty on 0 assignments."""
    db = _FakeDB()
    db.select_queue = [[], []]
    svc = AccessReviewService(db)

    listed = svc.list_reviews(tenant_id=1, reviewer_id=42, limit=25, offset=0)
    assert listed == {"reviews": [], "total": 0, "limit": 25, "offset": 0}

    owned = svc.get_reviews_for_owner(owner_identity_id=42)
    assert owned == []


@pytest.mark.asyncio
async def test_logs_and_search_logs_return_200_when_no_file():
    """get_logs and search_logs return 200 empty payloads when no log file exists."""
    app = Quart(__name__)

    async with app.test_request_context("/api/v1/logs"):
        g.current_user = SimpleNamespace(email="admin@example.com")
        with patch("apps.api.api.v1.logs._get_log_file_path", return_value=None):
            resp, status = _unwrap(get_logs)()
            assert status == 200
            body = await resp.get_json()
            assert body == {
                "lines": [],
                "total": 0,
                "file": None,
                "message": "No logs recorded yet",
            }

    async with app.test_request_context("/api/v1/logs/search?q=err"):
        g.current_user = SimpleNamespace(email="admin@example.com")
        with patch("apps.api.api.v1.logs._get_log_file_path", return_value=None):
            resp, status = _unwrap(search_logs)()
            assert status == 200
            body = await resp.get_json()
            assert body == {
                "matches": [],
                "total": 0,
                "query": "err",
                "message": "No logs recorded yet",
            }


def test_cost_service_calculate_aggregates_empty_and_populated():
    """CostService.calculate_aggregates sums in Python and handles 0 rows cleanly."""
    db_empty = _FakeDB()
    db_empty.select_queue = [[], [], []]
    CostService(db_empty).calculate_aggregates(resource_cost_id=7)
    assert len(db_empty.update_calls) == 1
    assert db_empty.update_calls[0]["cost_to_date"] == 0.0
    assert db_empty.update_calls[0]["cost_ytd"] == 0.0
    assert db_empty.update_calls[0]["cost_mtd"] == 0.0

    db_full = _FakeDB()
    today = date.today()
    db_full.select_queue = [
        [
            SimpleNamespace(cost_amount="12.50", snapshot_date=today),
            SimpleNamespace(cost_amount=None, snapshot_date=today),
            SimpleNamespace(cost_amount=7.5, snapshot_date=today),
        ],
        [SimpleNamespace(cost_amount="12.50", snapshot_date=today)],
        [SimpleNamespace(cost_amount="5.00", snapshot_date=today)],
    ]
    CostService(db_full).calculate_aggregates(resource_cost_id=8)
    assert len(db_full.update_calls) == 1
    assert db_full.update_calls[0]["cost_to_date"] == 20.0
    assert db_full.update_calls[0]["cost_ytd"] == 12.5
    assert db_full.update_calls[0]["cost_mtd"] == 5.0


@pytest.mark.asyncio
async def test_promotions_per_page_zero_and_non_numeric_id():
    """list_promotions clamps per_page=0 and get_promotion returns 404 on non-numeric ID."""
    app = Quart(__name__)
    db = _FakeDB()
    db.count_value = 0
    db.select_queue = [[]]
    app.db = db

    async with app.test_request_context("/promotions?per_page=0"):
        with patch(
            "apps.api.modules.flows.routes.promotions._get_tenant_id",
            return_value=1,
        ):
            resp, status = await _unwrap(list_promotions)()
    assert status == 200
    body = await resp.get_json()
    assert body["data"] == []
    assert body["per_page"] == 1
    assert body["pages"] == 0

    async with app.test_request_context("/promotions/not-a-number"):
        with patch(
            "apps.api.modules.flows.routes.promotions._get_tenant_id",
            return_value=1,
        ):
            resp, status = await _unwrap(get_promotion)("not-a-number")
    assert status == 404
    err_body = await resp.get_json()
    assert err_body["error"] == "Promotion not found"


@pytest.mark.asyncio
async def test_access_reviews_my_reviews_uses_g_current_user():
    """get_my_reviews reads g.current_user.id (not g.user.id) and returns 200 on empty."""
    app = Quart(__name__)
    fake_service = MagicMock()
    fake_service.get_reviews_for_owner.return_value = []

    async with app.test_request_context("/access-reviews/my-reviews"):
        g.current_user = SimpleNamespace(id=1)
        with patch(
            "apps.api.modules.access_reviews.routes.access_reviews.get_service",
            return_value=fake_service,
        ):
            resp, status = _unwrap(get_my_reviews)()
    assert status == 200
    body = await resp.get_json()
    assert body == {"reviews": []}
    fake_service.get_reviews_for_owner.assert_called_once_with(
        owner_identity_id=1, status=None
    )
