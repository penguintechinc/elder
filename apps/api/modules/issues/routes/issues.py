"""Issues management API endpoints for Elder enterprise features using PyDAL with async/await."""

# flake8: noqa: E501

import asyncio
import logging
from dataclasses import asdict, replace
from datetime import UTC, datetime, timezone
from typing import Any, Dict, Literal, Optional, Tuple
from uuid import uuid4

from penguin_libs.pydantic import RequestModel
from pydantic import Field
from quart import Blueprint, current_app, g, jsonify, request

from apps.api.auth.decorators import login_required, require_scope
from apps.api.common.identity import identity_in_tenant
from apps.api.common.licensing.enforce import check_limit
from apps.api.models.dataclasses import (
    IssueCommentDTO,
    IssueDTO,
    IssueLabelDTO,
    PaginatedResponse,
    from_pydal_row,
    from_pydal_rows,
)
from apps.api.modules.issues.routes.common import _tenant_id, get_tenant_scoped_issue
from apps.api.services.webhooks.assignment import (
    AssignmentEvent,
    schedule_issue_assigned_webhooks,
)
from apps.api.services.webhooks.service import tenant_ref_nowait
from apps.api.utils.async_utils import run_in_threadpool
from apps.api.utils.pydal_helpers import PaginationParams
from apps.api.utils.quart_validation import validated_request
from apps.api.utils.tenant_scoping import get_tenant_scoped
from apps.api.utils.village_id import mint_village_id
from shared.webhooks import send_issue_created_webhooks
from shared.webhooks.delivery import schedule_background

bp = Blueprint("issues", __name__)

logger = logging.getLogger(__name__)


def _to_utc(dt: datetime | None) -> datetime | None:
    """Normalize naive or aware datetime to UTC-aware for safe comparison/storage."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _lowercase_issue_casing(dto: IssueDTO) -> IssueDTO:
    """Normalize status, priority, issue_type to lowercase for API responses.

    DB stores these as UPPERCASE enum names (OPEN, HIGH, SUPPORT). This helper
    normalizes them to lowercase for a clean lowercase API contract.
    """
    dto_dict = asdict(dto)
    if dto_dict.get("status"):
        dto_dict["status"] = dto_dict["status"].lower()
    if dto_dict.get("priority"):
        dto_dict["priority"] = dto_dict["priority"].lower()
    if dto_dict.get("issue_type"):
        dto_dict["issue_type"] = dto_dict["issue_type"].lower()
    return IssueDTO(**dto_dict)


def _org_unit_in_tenant(db: Any, org_unit_id: int | None, tenant_id: int) -> bool:
    """Return True if org_unit_id is unset or belongs to tenant_id.

    Org-unit counterpart to identity_in_tenant: guards against cross-tenant
    IDOR when an issue's assignee_id targets organizations.id
    (assignee_type="org_unit"). A None id is treated as valid.
    """
    if org_unit_id is None:
        return True
    return (
        db(
            (db.organizations.id == org_unit_id)
            & (db.organizations.tenant_id == tenant_id)
        )
        .select()
        .first()
        is not None
    )


def _resolve_assignee_type(
    db: Any,
    tenant_id: int,
    assignee_id: int | None,
    assignee_type: str | None,
) -> tuple[str | None, bool]:
    """Resolve the polymorphic assignee_type and validate assignee_id is in tenant.

    Returns (resolved_type, ok). resolved_type is None when assignee_id is
    None (no assignee being set/changed) and ok is always True in that case.
    Defaults resolved_type to "identity" for back-compat when assignee_id is
    given without an explicit assignee_type. ok=False means the target row
    doesn't exist in the caller's tenant (cross-tenant IDOR guard).
    """
    if assignee_id is None:
        return None, True
    resolved = assignee_type or "identity"
    if resolved == "identity":
        return resolved, identity_in_tenant(db, assignee_id, tenant_id)
    return resolved, _org_unit_in_tenant(db, assignee_id, tenant_id)


def _mint_village_id(tenant_id: int, redis_client: Any | None) -> str:
    """Mint a village_id via Redis, falling back cleanly to CSPRNG hex."""
    return mint_village_id(tenant_id, redis_client)


# ============================================================================
# Request Models
# ============================================================================


class CreateIssueRequest(RequestModel):
    """Request to create a new issue."""

    title: str = Field(..., min_length=1, max_length=255, description="Issue title")
    organization_id: int = Field(..., ge=1, description="Organization ID")
    description: str | None = Field(default=None, description="Issue description")
    status: str = Field(default="open", description="Issue status")
    priority: str = Field(default="medium", description="Priority level")
    issue_type: str = Field(default="other", description="Issue type")
    assignee_id: int | None = Field(default=None, ge=1, description="Assignee ID")
    assignee_type: Literal["identity", "org_unit"] | None = Field(
        default=None,
        description="Disambiguates assignee_id: identities.id or organizations.id",
    )
    is_incident: int = Field(default=0, description="Is incident flag")
    channel: str | None = Field(
        default=None,
        max_length=20,
        description="Support channel the issue was raised through (e.g. email, chat, phone)",
    )
    category: str | None = Field(
        default=None,
        max_length=100,
        description="Support category/topic (e.g. billing, technical)",
    )
    metadata: dict[str, Any] | None = Field(
        default=None, description="Universal free-form JSON metadata bag"
    )
    parent_issue_id: int | None = Field(
        default=None, ge=1, description="Parent issue id for sub-tasks"
    )
    start_date: datetime | None = Field(default=None, description="Issue start date")
    end_date: datetime | None = Field(default=None, description="Issue end date")


class UpdateIssueRequest(RequestModel):
    """Request to update an existing issue."""

    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None)
    status: str | None = Field(default=None)
    priority: str | None = Field(default=None)
    issue_type: str | None = Field(default=None)
    assignee_id: int | None = Field(default=None, ge=1)
    assignee_type: Literal["identity", "org_unit"] | None = Field(
        default=None,
        description="Disambiguates assignee_id: identities.id or organizations.id",
    )
    organization_id: int | None = Field(default=None, ge=1)
    is_incident: int | None = Field(default=None)
    channel: str | None = Field(default=None, max_length=20)
    category: str | None = Field(default=None, max_length=100)
    metadata: dict[str, Any] | None = Field(
        default=None, description="Universal free-form JSON metadata bag"
    )
    parent_issue_id: int | None = Field(default=None, ge=1)
    start_date: datetime | None = Field(default=None, description="Issue start date")
    end_date: datetime | None = Field(default=None, description="Issue end date")


class CreateIssueCommentRequest(RequestModel):
    """Request to create an issue comment."""

    content: str = Field(..., min_length=1, description="Comment content")


class CreateIssueLabelRequest(RequestModel):
    """Request to create an issue label."""

    name: str = Field(..., min_length=1, max_length=255, description="Label name")
    color: str = Field(..., description="Label color (hex)")
    description: str | None = Field(default=None, description="Label description")


class AddIssueLabelRequest(RequestModel):
    """Request to add a label to an issue."""

    label_id: int = Field(..., ge=1, description="Label ID")


class CreateIssueEntityLinkRequest(RequestModel):
    """Request to link an entity to an issue."""

    entity_id: int = Field(..., ge=1, description="Entity ID")


class CreateIssueResourceLinkRequest(RequestModel):
    """Request to link a resource to an issue."""

    resource_type: str = Field(
        ..., min_length=1, max_length=50, description="Resource type"
    )
    resource_id: int = Field(..., ge=1, description="Resource ID")


class LinkIssueToProjectRequest(RequestModel):
    """Request to link an issue to a project."""

    project_id: int = Field(..., ge=1, description="Project ID")


class LinkIssueToMilestoneRequest(RequestModel):
    """Request to link an issue to a milestone."""

    milestone_id: int = Field(..., ge=1, description="Milestone ID")


@bp.route("", methods=["GET"])
@login_required
@require_scope("issues:read")
async def list_issues():
    """
    List issues with optional filtering.

    Query Parameters:
        - organization_id: Filter by organization
        - status: Filter by status (open/in_progress/closed/resolved)
        - priority: Filter by priority (low/medium/high/critical)
        - assignee_id: Filter by assignee
        - reporter_id: Filter by creator
        - page: Page number (default: 1)
        - per_page: Items per page (default: 50)

    Returns:
        200: List of issues with pagination
        400: Invalid parameters
        403: License required

    Example:
        GET /api/v1/issues?organization_id=1&status=open
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    # Get pagination params
    pagination = PaginationParams.from_request()

    # Build query
    def get_issues():
        query = db.issues.tenant_id == tenant_id

        # Apply filters
        # Note: organization_id is not a column in issues table (removed)
        # if request.args.get("organization_id"):
        #     org_id = request.args.get("organization_id", type=int)
        #     query &= db.issues.organization_id == org_id

        if request.args.get("status"):
            query &= db.issues.status == request.args.get("status").upper()

        if request.args.get("priority"):
            query &= db.issues.priority == request.args.get("priority").upper()

        if request.args.get("assignee_id"):
            assignee_id = request.args.get("assignee_id", type=int)
            query &= db.issues.assignee_id == assignee_id

        if request.args.get("reporter_id"):
            reporter_id = request.args.get("reporter_id", type=int)
            query &= db.issues.reporter_id == reporter_id

        # Get count and rows
        total = db(query).count()
        rows = db(query).select(
            orderby=~db.issues.created_at,
            limitby=(pagination.offset, pagination.offset + pagination.per_page),
        )

        return total, rows

    total, rows = await run_in_threadpool(get_issues)

    # Calculate total pages
    pages = pagination.calculate_pages(total)

    # Convert to DTOs and normalize casing
    items = from_pydal_rows(rows, IssueDTO)
    items = [_lowercase_issue_casing(item) for item in items]

    # Create paginated response
    response = PaginatedResponse(
        items=[asdict(item) for item in items],
        total=total,
        page=pagination.page,
        per_page=pagination.per_page,
        pages=pages,
    )

    return jsonify(asdict(response)), 200


@bp.route("", methods=["POST"])
@login_required
@require_scope("issues:write")
@validated_request(body_model=CreateIssueRequest)
async def create_issue(body: CreateIssueRequest):
    """
    Create a new issue.

    Requires viewer role on the resource.

    Request Body:
        {
            "title": "Server not responding",
            "description": "The web server is returning 500 errors",
            "priority": "high",
            "assignee_id": 5,
            "organization_id": 1
        }

    Returns:
        201: Issue created
        400: Invalid request
        403: License required or insufficient permissions

    Example:
        POST /api/v1/issues
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    blocked = await check_limit("object", tenant_id)
    if blocked is not None:
        return blocked

    # Get organization, scoped to the caller's own tenant (gh-237) --
    # treats a foreign-tenant org as not-found (matches documents.py:91,
    # streams.py:62,108) rather than leaking its existence via a distinct
    # error.
    def get_org():
        return get_tenant_scoped(db, db.organizations, body.organization_id, tenant_id)

    org = await run_in_threadpool(get_org)
    if not org:
        return jsonify({"error": "Organization not found"}), 404

    # Resolve + validate the polymorphic assignee (IDOR guard: target must be
    # in the caller's tenant) before persisting.
    if body.assignee_id is not None:
        assignee_type_resolved, assignee_ok = await run_in_threadpool(
            lambda: _resolve_assignee_type(
                db, tenant_id, body.assignee_id, body.assignee_type
            )
        )
        if not assignee_ok:
            return jsonify({"error": "Assignee not found in tenant"}), 404
    elif body.assignee_type is not None:
        return jsonify({"error": "assignee_type requires assignee_id"}), 400
    else:
        assignee_type_resolved = None

    # Capture current_user and redis_client before thread pool (Flask g doesn't propagate to threads)
    current_user_id = g.current_user.id
    redis_client = getattr(current_app, "redis_client", None)

    norm_start = _to_utc(body.start_date)
    norm_end = _to_utc(body.end_date)
    if norm_start is not None and norm_end is not None and norm_end < norm_start:
        return jsonify({"error": "end_date must be on or after start_date"}), 400

    def create():
        # Create issue
        now = datetime.now(UTC)
        issue_id = db.issues.insert(
            title=body.title,
            description=body.description,
            status=(body.status or "open").upper(),
            priority=(body.priority or "medium").upper(),
            issue_type=(body.issue_type or "other").upper(),
            reporter_id=current_user_id,
            assignee_id=body.assignee_id,
            assignee_type=assignee_type_resolved,
            resource_type="organization",
            resource_id=body.organization_id,
            is_incident=body.is_incident,
            channel=body.channel,
            category=body.category,
            metadata=body.metadata,
            parent_issue_id=body.parent_issue_id,
            start_date=norm_start,
            end_date=norm_end,
            tenant_id=tenant_id,
            village_id=_mint_village_id(tenant_id, redis_client),
            created_at=now,
            updated_at=now,
        )
        db.commit()

        # Explicitly select the row to get all fields
        return db(db.issues.id == issue_id).select().first()

    issue = await run_in_threadpool(create)

    # Send issue created webhooks asynchronously (fire and forget)
    if issue.resource_id and issue.resource_type == "organization":
        # schedule_background keeps a strong reference (a bare create_task
        # can be garbage-collected mid-flight) and logs a crashed task.
        schedule_background(
            send_issue_created_webhooks(
                db=db,
                issue_id=issue.id,
                issue_title=issue.title,
                issue_type=issue.issue_type,
                is_incident=issue.is_incident if hasattr(issue, "is_incident") else 0,
                organization_id=issue.resource_id,
                web_url_base=current_app.config.get("WEB_URL", "http://localhost:3000"),
            ),
            name="webhook-issue-created",
            # Counted against this tenant's pending cap; when the cap is hit
            # the delivery is shed (logged + metered) and creation proceeds.
            tenant=tenant_ref_nowait(tenant_id),
        )

    # Send issue.assigned webhooks asynchronously (fire and forget) when the
    # issue was created with an assignee already set. This must never delay
    # or fail issue creation. send_issue_assigned_webhooks itself is
    # fire-and-forget-safe internally, but building AssignmentEvent and
    # scheduling the task both happen eagerly on the request path (before
    # the task is handed off), so both are guarded here too:
    # `getattr` covers issues.village_id being absent from the physical
    # table on DBs built by `alembic upgrade head` (no migration adds it,
    # only the ORM model declares it via VillageIDMixin — PyDAL raises
    # AttributeError for a physically-missing column, not None), and the
    # try/except is belt-and-suspenders against any other unexpected
    # failure in event construction or scheduling.
    if issue.assignee_id is not None:
        try:
            schedule_issue_assigned_webhooks(
                db,
                AssignmentEvent(
                    issue_id=issue.id,
                    village_id=getattr(issue, "village_id", None),
                    issue_type=issue.issue_type,
                    status=issue.status,
                    assignee_type=issue.assignee_type,
                    assignee_id=issue.assignee_id,
                    tenant_id=tenant_id,
                    actor_id=current_user_id,
                ),
            )
        except (
            Exception
        ) as exc:  # pragma: no cover - defensive; must never fail create_issue
            logger.warning(
                "issue_assigned_webhook_schedule_failed",
                extra={"issue_id": issue.id, "error": str(exc)[:200]},
            )

    issue_dto = from_pydal_row(issue, IssueDTO)
    issue_dto = _lowercase_issue_casing(issue_dto)
    # Ensure village_id is included in response (may be missing from physical
    # table on alembic-built DBs; getattr handles the missing-column case)
    if issue_dto.village_id is None:
        issue_dto = replace(issue_dto, village_id=getattr(issue, "village_id", None))
    return jsonify(asdict(issue_dto)), 201


@bp.route("/<int:id>", methods=["GET"])
@login_required
@require_scope("issues:read")
async def get_issue(id: int):
    """
    Get a single issue by ID.

    Path Parameters:
        - id: Issue ID

    Returns:
        200: Issue details
        403: License required
        404: Issue not found

    Example:
        GET /api/v1/issues/1
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    issue = await run_in_threadpool(
        lambda: (
            db((db.issues.id == id) & (db.issues.tenant_id == tenant_id))
            .select()
            .first()
        )
    )

    if not issue:
        return jsonify({"error": "Issue not found"}), 404

    issue_dto = from_pydal_row(issue, IssueDTO)
    issue_dto = _lowercase_issue_casing(issue_dto)
    return jsonify(asdict(issue_dto)), 200


@bp.route("/<int:id>", methods=["PATCH"])
@login_required
@require_scope("issues:write")
@validated_request(body_model=UpdateIssueRequest)
async def update_issue(id: int, body: UpdateIssueRequest):
    """
    Update an issue.

    Requires operator role to close issue.
    Requires maintainer role to edit other fields.

    Path Parameters:
        - id: Issue ID

    Request Body:
        {
            "title": "Updated title",
            "description": "Updated description",
            "status": "closed",
            "priority": "critical",
            "assignee_id": 10
        }

    Returns:
        200: Issue updated
        400: Invalid request
        403: License required or insufficient permissions
        404: Issue not found

    Example:
        PATCH /api/v1/issues/1
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    # Capture current_user before thread pool (Flask/Quart g doesn't
    # propagate to threads) so it is available for the assignee-changed
    # webhook actor_id below.
    current_user_id = g.current_user.id

    # If organization is being changed, validate it exists and belongs to
    # the caller's own tenant before persisting.
    if body.organization_id:
        # gh-237: treat a foreign-tenant org as not-found (matches
        # documents.py:91, streams.py:62,108).
        def get_org():
            return get_tenant_scoped(
                db, db.organizations, body.organization_id, tenant_id
            )

        org = await run_in_threadpool(get_org)
        if not org:
            return jsonify({"error": "Organization not found"}), 404

    # Resolve + validate the polymorphic assignee (IDOR guard: target must be
    # in the caller's tenant) before persisting.
    if body.assignee_id is not None:
        assignee_type_resolved, assignee_ok = await run_in_threadpool(
            lambda: _resolve_assignee_type(
                db, tenant_id, body.assignee_id, body.assignee_type
            )
        )
        if not assignee_ok:
            return jsonify({"error": "Assignee not found in tenant"}), 404
    elif body.assignee_type is not None:
        return jsonify({"error": "assignee_type requires assignee_id"}), 400
    else:
        assignee_type_resolved = None

    def update():
        # Check if issue exists and belongs to caller's tenant
        issue = (
            db((db.issues.id == id) & (db.issues.tenant_id == tenant_id))
            .select()
            .first()
        )
        if not issue:
            return None, "Issue not found", 404, False

        # Snapshot the pre-update assignee so the post-update diff below can
        # tell an actual assignee change apart from a same-value resend or a
        # PATCH that never touched assignment at all.
        old_assignee_id = issue.assignee_id
        old_assignee_type = issue.assignee_type

        # Build update fields
        update_fields = {}

        if body.title is not None:
            update_fields["title"] = body.title
        if body.description is not None:
            update_fields["description"] = body.description
        if body.status is not None:
            update_fields["status"] = body.status.upper()
            # Set closed_at if closing
            if body.status.upper() in ("CLOSED", "RESOLVED"):
                update_fields["closed_at"] = datetime.now(UTC)
        if body.priority is not None:
            update_fields["priority"] = body.priority.upper()
        if body.issue_type is not None:
            update_fields["issue_type"] = body.issue_type.upper()
        if body.assignee_id is not None:
            update_fields["assignee_id"] = body.assignee_id
            update_fields["assignee_type"] = assignee_type_resolved
        if body.organization_id is not None:
            update_fields["resource_id"] = body.organization_id
            update_fields["resource_type"] = "organization"
        if body.is_incident is not None:
            update_fields["is_incident"] = body.is_incident
        if body.channel is not None:
            update_fields["channel"] = body.channel
        if body.category is not None:
            update_fields["category"] = body.category
        if body.metadata is not None:
            update_fields["metadata"] = body.metadata
        if body.parent_issue_id is not None:
            update_fields["parent_issue_id"] = body.parent_issue_id
        if "start_date" in body.model_fields_set:
            update_fields["start_date"] = _to_utc(body.start_date)
        if "end_date" in body.model_fields_set:
            update_fields["end_date"] = _to_utc(body.end_date)

        effective_start = _to_utc(
            update_fields["start_date"]
            if "start_date" in update_fields
            else getattr(issue, "start_date", None)
        )
        effective_end = _to_utc(
            update_fields["end_date"]
            if "end_date" in update_fields
            else getattr(issue, "end_date", None)
        )
        if (
            effective_start is not None
            and effective_end is not None
            and effective_end < effective_start
        ):
            return None, "end_date must be on or after start_date", 400, False

        # Update issue (re-scoped to tenant for defense-in-depth). Guard the
        # empty-body case: penguin-dal's .update() with no kwargs emits an
        # `UPDATE issues SET  WHERE ...` (no SET clause) that raises at the DB
        # layer and surfaces as an unhandled 500. A PATCH that supplies no
        # updatable fields is a valid no-op — skip the write and return the
        # unchanged row (200).
        if update_fields:
            db((db.issues.id == id) & (db.issues.tenant_id == tenant_id)).update(
                **update_fields
            )
            db.commit()

        # Only a request that actually supplies a new assignee_id can change
        # assignment: assignee_id is never cleared by this endpoint (the
        # schema has no way to distinguish "field absent" from "explicit
        # null", and update_fields above only ever sets assignee_id, never
        # unsets it), so `body.assignee_id is not None` alone already covers
        # "assignee_id absent from the body" (does not fire). Re-sending the
        # same (assignee_id, assignee_type) pair is also not a change.
        assignee_changed = body.assignee_id is not None and (
            old_assignee_id != body.assignee_id
            or old_assignee_type != assignee_type_resolved
        )

        return get_tenant_scoped_issue(db, id, tenant_id), None, None, assignee_changed

    result, error, status, assignee_changed = await run_in_threadpool(update)

    if error:
        return jsonify({"error": error}), status

    # Send issue.assigned webhooks asynchronously (fire and forget) when this
    # PATCH actually changed the assignee. Must never delay or fail the
    # update response: building AssignmentEvent and scheduling the task both
    # happen eagerly on the request path (before the task hands
    # off), so both are guarded here, mirroring create_issue above.
    # `getattr` covers issues.village_id being absent from the physical
    # table on DBs built by `alembic upgrade head` (no migration adds it,
    # only the ORM model declares it via VillageIDMixin — PyDAL raises
    # AttributeError for a physically-missing column, not None), and the
    # try/except is belt-and-suspenders against any other unexpected failure
    # in event construction or scheduling. This must not wrap the DB
    # update/commit above or the response below.
    if assignee_changed:
        try:
            schedule_issue_assigned_webhooks(
                db,
                AssignmentEvent(
                    issue_id=result.id,
                    village_id=getattr(result, "village_id", None),
                    issue_type=result.issue_type,
                    status=result.status,
                    assignee_type=result.assignee_type,
                    assignee_id=result.assignee_id,
                    tenant_id=tenant_id,
                    actor_id=current_user_id,
                ),
            )
        except (
            Exception
        ) as exc:  # pragma: no cover - defensive; must never fail update_issue
            logger.warning(
                "issue_assigned_webhook_schedule_failed",
                extra={"issue_id": result.id, "error": str(exc)[:200]},
            )

    issue_dto = from_pydal_row(result, IssueDTO)
    issue_dto = _lowercase_issue_casing(issue_dto)
    return jsonify(asdict(issue_dto)), 200


@bp.route("/<int:id>", methods=["DELETE"])
@login_required
@require_scope("issues:write")
async def delete_issue(id: int):
    """
    Delete an issue.

    Requires maintainer role on the resource.

    Path Parameters:
        - id: Issue ID

    Returns:
        204: Issue deleted
        403: License required or insufficient permissions
        404: Issue not found

    Example:
        DELETE /api/v1/issues/1
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def delete():
        issue = (
            db((db.issues.id == id) & (db.issues.tenant_id == tenant_id))
            .select()
            .first()
        )
        if not issue:
            return None, "Issue not found", 404

        # Delete issue (cascade deletes comments, labels, links); re-scoped
        # to tenant for defense-in-depth.
        db((db.issues.id == id) & (db.issues.tenant_id == tenant_id)).delete()
        db.commit()

        return True, None, None

    result, error, status = await run_in_threadpool(delete)

    if error:
        return jsonify({"error": error}), status

    return "", 204


# ============================================================================
# Issue Comments Endpoints
# ============================================================================


@bp.route("/<int:id>/comments", methods=["GET"])
@login_required
@require_scope("issues:read")
async def list_issue_comments(id: int):
    """
    List comments for an issue.

    Path Parameters:
        - id: Issue ID

    Returns:
        200: List of comments
        403: License required
        404: Issue not found

    Example:
        GET /api/v1/issues/1/comments
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def get_comments():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Get comments
        comments = db(db.issue_comments.issue_id == id).select(
            orderby=db.issue_comments.created_at
        )

        return comments, None, None

    result, error, status = await run_in_threadpool(get_comments)

    if error:
        return jsonify({"error": error}), status

    # Convert to DTOs
    items = from_pydal_rows(result, IssueCommentDTO)

    return (
        jsonify({"items": [asdict(item) for item in items], "total": len(items)}),
        200,
    )


@bp.route("/<int:id>/comments", methods=["POST"])
@login_required
@require_scope("issues:write")
@validated_request(body_model=CreateIssueCommentRequest)
async def create_issue_comment(id: int, body: CreateIssueCommentRequest):
    """
    Add a comment to an issue.

    Path Parameters:
        - id: Issue ID

    Request Body:
        {
            "content": "This has been fixed"
        }

    Returns:
        201: Comment created
        400: Invalid request
        403: License required
        404: Issue not found

    Example:
        POST /api/v1/issues/1/comments
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    redis_client = getattr(current_app, "redis_client", None)

    def create():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Create comment
        now = datetime.now(UTC)
        village_id = mint_village_id(issue.tenant_id, redis_client)
        comment_id = db.issue_comments.insert(
            issue_id=id,
            author_id=g.current_user.id,
            content=body.content,
            tenant_id=issue.tenant_id,
            village_id=village_id,
            created_at=now,
            updated_at=now,
        )
        db.commit()

        comment = db.issue_comments[comment_id]  # tenant-scope-exempt
        return (comment, None, None)

    result, error, status = await run_in_threadpool(create)

    if error:
        return jsonify({"error": error}), status

    comment_dto = from_pydal_row(result, IssueCommentDTO)
    return jsonify(asdict(comment_dto)), 201


@bp.route("/<int:id>/comments/<int:comment_id>", methods=["DELETE"])
@login_required
@require_scope("issues:write")
async def delete_issue_comment(id: int, comment_id: int):
    """
    Delete a comment from an issue.

    Path Parameters:
        - id: Issue ID
        - comment_id: Comment ID

    Returns:
        204: Comment deleted
        403: License required or not comment author
        404: Issue or comment not found

    Example:
        DELETE /api/v1/issues/1/comments/5
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def delete():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Get comment: issue_id checked against `id` below, which is the
        # already tenant-verified issue above
        comment = db.issue_comments[comment_id]  # tenant-scope-exempt: see above
        if not comment or comment.issue_id != id:
            return None, "Comment not found", 404

        # Check if user is author or superuser
        if comment.author_id != g.current_user.id and not g.current_user.is_superuser:
            return None, "Only comment author can delete comments", 403

        # Delete comment
        db(db.issue_comments.id == comment_id).delete()
        db.commit()

        return True, None, None

    result, error, status = await run_in_threadpool(delete)

    if error:
        return jsonify({"error": error}), status

    return "", 204


# ============================================================================
# Issue Labels Endpoints
# ============================================================================


@bp.route("/labels", methods=["GET"])
@login_required
@require_scope("issues:read")
async def list_issue_labels():
    """
    List all available issue labels.

    Returns:
        200: List of labels
        403: License required

    Example:
        GET /api/v1/issues/labels
    """
    db = current_app.db

    labels = await run_in_threadpool(
        lambda: db(db.issue_labels.id > 0).select(orderby=db.issue_labels.name)
    )

    # Convert to DTOs
    items = from_pydal_rows(labels, IssueLabelDTO)

    return (
        jsonify({"items": [asdict(item) for item in items], "total": len(items)}),
        200,
    )


@bp.route("/labels", methods=["POST"])
@login_required
@require_scope("issues:write")
@validated_request(body_model=CreateIssueLabelRequest)
async def create_issue_label(body: CreateIssueLabelRequest):
    """
    Create a new issue label.

    Request Body:
        {
            "name": "security",
            "color": "#ff0000",
            "description": "Security related issues"
        }

    Returns:
        201: Label created
        400: Invalid request
        403: License required

    Example:
        POST /api/v1/issues/labels
    """
    db = current_app.db
    tenant_id = _tenant_id() or 1
    redis_client = getattr(current_app, "redis_client", None)

    def create():
        # Check if label exists
        existing = db(db.issue_labels.name == body.name).select().first()
        if existing:
            return None, "Label already exists", 409

        # Create label
        now = datetime.now(UTC)
        label_id = db.issue_labels.insert(
            name=body.name,
            color=body.color,
            description=body.description,
            village_id=mint_village_id(tenant_id, redis_client),
            created_at=now,
            updated_at=now,
        )
        db.commit()

        label = db.issue_labels[label_id]  # tenant-scope-exempt: global
        return (label, None, None)

    result, error, status = await run_in_threadpool(create)

    if error:
        return jsonify({"error": error}), status

    label_dto = from_pydal_row(result, IssueLabelDTO)
    return jsonify(asdict(label_dto)), 201


@bp.route("/<int:id>/labels", methods=["GET"])
@login_required
@require_scope("issues:read")
async def list_issue_labels_for_issue(id: int):
    """
    List all labels assigned to a specific issue.

    Path Parameters:
        - id: Issue ID

    Returns:
        200: List of labels assigned to the issue
        403: License required
        404: Issue not found

    Example:
        GET /api/v1/issues/1/labels
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def get_labels():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        assignments = db(db.issue_label_assignments.issue_id == id).select()
        label_ids = list({a.label_id for a in assignments if a.label_id is not None})
        rows = db(db.issue_labels.id.belongs(label_ids)).select() if label_ids else []

        items = from_pydal_rows(rows, IssueLabelDTO)
        return items, None, None

    result, error, status = await run_in_threadpool(get_labels)

    if error:
        return jsonify({"error": error}), status

    return (
        jsonify({"items": [asdict(item) for item in result], "total": len(result)}),
        200,
    )


@bp.route("/<int:id>/labels", methods=["POST"])
@login_required
@require_scope("issues:write")
@validated_request(body_model=AddIssueLabelRequest)
async def add_issue_label(id: int, body: AddIssueLabelRequest):
    """
    Add a label to an issue.

    Path Parameters:
        - id: Issue ID

    Request Body:
        {
            "label_id": 3
        }

    Returns:
        200: Label added
        400: Invalid request
        403: License required
        404: Issue or label not found
        409: Label already assigned

    Example:
        POST /api/v1/issues/1/labels
    """
    db = current_app.db

    label_id = body.label_id

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def add_label():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Verify label exists
        label = db.issue_labels[label_id]  # tenant-scope-exempt: issue_labels is global
        if not label:
            return None, "Label not found", 404

        # Check if already assigned
        existing = (
            db(
                (db.issue_label_assignments.issue_id == id)
                & (db.issue_label_assignments.label_id == label_id)
            )
            .select()
            .first()
        )

        if existing:
            return None, "Label already assigned to this issue", 409

        # Add label assignment
        db.issue_label_assignments.insert(
            issue_id=id,
            label_id=label_id,
        )
        db.commit()

        return {"message": "Label added successfully"}, None, None

    result, error, status = await run_in_threadpool(add_label)

    if error:
        return jsonify({"error": error}), status

    return jsonify(result), 200


@bp.route("/<int:id>/labels/<int:label_id>", methods=["DELETE"])
@login_required
@require_scope("issues:write")
async def remove_issue_label(id: int, label_id: int):
    """
    Remove a label from an issue.

    Path Parameters:
        - id: Issue ID
        - label_id: Label ID

    Returns:
        204: Label removed
        403: License required
        404: Issue, label, or assignment not found

    Example:
        DELETE /api/v1/issues/1/labels/3
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def remove_label():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Remove label assignment
        deleted = db(
            (db.issue_label_assignments.issue_id == id)
            & (db.issue_label_assignments.label_id == label_id)
        ).delete()

        db.commit()

        if deleted == 0:
            return None, "Label not assigned to this issue", 404

        return True, None, None

    result, error, status = await run_in_threadpool(remove_label)

    if error:
        return jsonify({"error": error}), status

    return "", 204


# ============================================================================
# Issue Entity Links Endpoints
# ============================================================================


@bp.route("/<int:id>/links", methods=["GET"])
@login_required
@require_scope("issues:read")
async def list_issue_entity_links(id: int):
    """
    List entity links for an issue.

    Path Parameters:
        - id: Issue ID

    Returns:
        200: List of entity links
        403: License required
        404: Issue not found

    Example:
        GET /api/v1/issues/1/links
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def get_links():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Get links
        links = db(db.issue_entity_links.issue_id == id).select()

        # Convert to list of dicts with entity info. link.entity_id is only
        # ever set by create_issue_entity_link, which tenant-verifies the
        # entity before linking.
        link_list = []
        for link in links:
            entity = db.entities[link.entity_id]  # tenant-scope-exempt: see above
            link_list.append(
                {
                    "id": link.id,
                    "entity_id": link.entity_id,
                    "entity_name": entity.name if entity else None,
                    "created_at": link.created_at,
                }
            )

        return link_list, None, None

    result, error, status = await run_in_threadpool(get_links)

    if error:
        return jsonify({"error": error}), status

    return jsonify({"items": result, "total": len(result)}), 200


@bp.route("/<int:id>/links", methods=["POST"])
@login_required
@require_scope("issues:write")
@validated_request(body_model=CreateIssueEntityLinkRequest)
async def create_issue_entity_link(id: int, body: CreateIssueEntityLinkRequest):
    """
    Link an entity to an issue.

    Path Parameters:
        - id: Issue ID

    Request Body:
        {
            "entity_id": 42
        }

    Returns:
        201: Link created
        400: Invalid request
        403: License required
        404: Issue or entity not found
        409: Link already exists

    Example:
        POST /api/v1/issues/1/links
    """
    db = current_app.db

    entity_id = body.entity_id

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def create_link():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Verify entity exists and belongs to caller's tenant (gh-237) --
        # otherwise an issue could be linked to another tenant's entity,
        # leaking its name via list_issue_entity_links.
        entity = get_tenant_scoped(
            db, db.entities, entity_id, tenant_id, org_fk="organization_id"
        )
        if not entity:
            return None, "Entity not found", 404

        # Check if link already exists
        existing = (
            db(
                (db.issue_entity_links.issue_id == id)
                & (db.issue_entity_links.entity_id == entity_id)
            )
            .select()
            .first()
        )

        if existing:
            return None, "Entity already linked to this issue", 409

        # Create link
        link_id = db.issue_entity_links.insert(
            issue_id=id,
            entity_id=entity_id,
        )
        db.commit()

        link = db.issue_entity_links[link_id]  # tenant-scope-exempt

        return (
            {
                "id": link.id,
                "entity_id": link.entity_id,
                "entity_name": entity.name,
                "created_at": link.created_at,
            },
            None,
            None,
        )

    result, error, status = await run_in_threadpool(create_link)

    if error:
        return jsonify({"error": error}), status

    return jsonify(result), 201


@bp.route("/<int:id>/links/<int:link_id>", methods=["DELETE"])
@login_required
@require_scope("issues:write")
async def delete_issue_entity_link(id: int, link_id: int):
    """
    Remove an entity link from an issue.

    Path Parameters:
        - id: Issue ID
        - link_id: Link ID

    Returns:
        204: Link removed
        403: License required
        404: Issue or link not found

    Example:
        DELETE /api/v1/issues/1/links/10
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def delete_link():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Get link: issue_id checked against `id` below, which is the
        # already tenant-verified issue above
        link = db.issue_entity_links[link_id]  # tenant-scope-exempt: see above
        if not link or link.issue_id != id:
            return None, "Link not found", 404

        # Delete link
        db(db.issue_entity_links.id == link_id).delete()
        db.commit()

        return True, None, None

    result, error, status = await run_in_threadpool(delete_link)

    if error:
        return jsonify({"error": error}), status

    return "", 204


@bp.route("/<int:id>/links/by-entity/<int:entity_id>", methods=["DELETE"])
@login_required
@require_scope("issues:write")
async def delete_issue_entity_link_by_entity(id: int, entity_id: int):
    """
    Remove an entity link from an issue by entity ID.

    Path Parameters:
        - id: Issue ID
        - entity_id: Entity ID

    Returns:
        204: Link removed
        403: License required
        404: Issue or link not found

    Example:
        DELETE /api/v1/issues/1/links/by-entity/42
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def delete_link():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Get link by issue_id + entity_id
        link = (
            db(
                (db.issue_entity_links.issue_id == id)
                & (db.issue_entity_links.entity_id == entity_id)
            )
            .select()
            .first()
        )
        if not link:
            return None, "Link not found", 404

        db(db.issue_entity_links.id == link.id).delete()
        db.commit()

        return True, None, None

    result, error, status = await run_in_threadpool(delete_link)

    if error:
        return jsonify({"error": error}), status

    return "", 204


# ============================================================================
# Issue Resource Link Endpoints
# ============================================================================


@bp.route("/<int:id>/resources", methods=["GET"])
@login_required
@require_scope("issues:read")
async def list_issue_resource_links(id: int):
    """
    List resource links for an issue.

    Path Parameters:
        - id: Issue ID

    Returns:
        200: List of resource links
        403: Tenant not found
        404: Issue not found
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def get_resources():
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        links = db(db.issue_resource_links.issue_id == id).select()
        return [dict(row) for row in links], None, None

    result, error, status = await run_in_threadpool(get_resources)

    if error:
        return jsonify({"error": error}), status

    return jsonify({"resources": result}), 200


@bp.route("/<int:id>/resources", methods=["POST"])
@login_required
@require_scope("issues:write")
@validated_request(body_model=CreateIssueResourceLinkRequest)
async def create_issue_resource_link(id: int, body: CreateIssueResourceLinkRequest):
    """
    Link a generic resource to an issue.

    Path Parameters:
        - id: Issue ID

    Request Body:
        {
            "resource_type": "device",
            "resource_id": 42
        }

    Returns:
        200: Resource already linked
        201: Resource link created
        400: Invalid request
        403: Tenant not found
        404: Issue not found
    """
    db = current_app.db

    resource_type = body.resource_type.strip()
    if not resource_type:
        return jsonify({"error": "resource_type must be a non-empty string"}), 400

    resource_id = body.resource_id

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def create_resource_link():
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404, None

        existing = (
            db(
                (db.issue_resource_links.issue_id == id)
                & (db.issue_resource_links.resource_type == resource_type)
                & (db.issue_resource_links.resource_id == resource_id)
            )
            .select()
            .first()
        )
        if existing:
            return dict(existing), None, None, 200

        link_id = db.issue_resource_links.insert(
            issue_id=id,
            resource_type=resource_type,
            resource_id=resource_id,
        )
        db.commit()

        link = db.issue_resource_links[link_id]  # tenant-scope-exempt
        return dict(link), None, None, 201

    result, error, status, code = await run_in_threadpool(create_resource_link)

    if error:
        return jsonify({"error": error}), status

    return jsonify(result), code


@bp.route("/<int:id>/resources/<int:link_id>", methods=["DELETE"])
@login_required
@require_scope("issues:write")
async def delete_issue_resource_link(id: int, link_id: int):
    """
    Remove a resource link from an issue.

    Path Parameters:
        - id: Issue ID
        - link_id: Link ID

    Returns:
        204: Link removed
        403: Tenant not found
        404: Issue or link not found
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def delete_resource_link():
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        link = db.issue_resource_links[link_id]  # tenant-scope-exempt: see above
        if not link or link.issue_id != id:
            return None, "Link not found", 404

        db(db.issue_resource_links.id == link_id).delete()
        db.commit()

        return True, None, None

    result, error, status = await run_in_threadpool(delete_resource_link)

    if error:
        return jsonify({"error": error}), status

    return "", 204


# ==========================================
# Issue-Project Linking Endpoints
# ==========================================


@bp.route("/<int:id>/projects", methods=["POST"])
@login_required
@require_scope("issues:write")
@validated_request(body_model=LinkIssueToProjectRequest)
async def link_issue_to_project(id: int, body: LinkIssueToProjectRequest):
    """
    Link an issue to a project.

    Path Parameters:
        - id: Issue ID

    Request Body:
        - project_id: Project ID to link

    Returns:
        201: Link created
        400: Invalid request
        404: Issue or project not found

    Example:
        POST /api/v1/issues/1/projects
        {"project_id": 5}
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def create_link():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Verify project exists and belongs to caller's tenant
        project = (
            db(
                (db.projects.id == body.project_id)
                & (db.projects.tenant_id == tenant_id)
            )
            .select()
            .first()
        )
        if not project:
            return None, "Project not found", 404

        # Check if link already exists
        existing = (
            db(
                (db.issue_project_links.issue_id == id)
                & (db.issue_project_links.project_id == body.project_id)
            )
            .select()
            .first()
        )

        if existing:
            return None, "Issue is already linked to this project", 400

        # Create link
        link_id = db.issue_project_links.insert(issue_id=id, project_id=body.project_id)
        db.commit()

        link = db.issue_project_links[link_id]  # tenant-scope-exempt
        return link, None, None

    link, error, status = await run_in_threadpool(create_link)

    if error:
        return jsonify({"error": error}), status

    return (
        jsonify(
            {"id": link.id, "issue_id": link.issue_id, "project_id": link.project_id}
        ),
        201,
    )


@bp.route("/<int:id>/projects/<int:project_id>", methods=["DELETE"])
@login_required
@require_scope("issues:write")
async def unlink_issue_from_project(id: int, project_id: int):
    """
    Remove a project link from an issue.

    Path Parameters:
        - id: Issue ID
        - project_id: Project ID

    Returns:
        204: Link removed
        404: Issue or link not found

    Example:
        DELETE /api/v1/issues/1/projects/5
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def delete_link():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Find and delete link
        deleted = db(
            (db.issue_project_links.issue_id == id)
            & (db.issue_project_links.project_id == project_id)
        ).delete()

        if not deleted:
            return None, "Link not found", 404

        db.commit()
        return True, None, None

    result, error, status = await run_in_threadpool(delete_link)

    if error:
        return jsonify({"error": error}), status

    return "", 204


# ==========================================
# Issue-Milestone Linking Endpoints
# ==========================================


@bp.route("/<int:id>/milestones", methods=["POST"])
@login_required
@require_scope("issues:write")
@validated_request(body_model=LinkIssueToMilestoneRequest)
async def link_issue_to_milestone(id: int, body: LinkIssueToMilestoneRequest):
    """
    Link an issue to a milestone.

    Path Parameters:
        - id: Issue ID

    Request Body:
        - milestone_id: Milestone ID to link

    Returns:
        201: Link created
        400: Invalid request
        404: Issue or milestone not found

    Example:
        POST /api/v1/issues/1/milestones
        {"milestone_id": 3}
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def create_link():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Verify milestone exists and belongs to caller's tenant
        milestone = (
            db(
                (db.milestones.id == body.milestone_id)
                & (db.milestones.tenant_id == tenant_id)
            )
            .select()
            .first()
        )
        if not milestone:
            return None, "Milestone not found", 404

        # Check if link already exists
        existing = (
            db(
                (db.issue_milestone_links.issue_id == id)
                & (db.issue_milestone_links.milestone_id == body.milestone_id)
            )
            .select()
            .first()
        )

        if existing:
            return None, "Issue is already linked to this milestone", 400

        # Create link
        link_id = db.issue_milestone_links.insert(
            issue_id=id, milestone_id=body.milestone_id
        )
        db.commit()

        link = db.issue_milestone_links[link_id]  # tenant-scope-exempt
        return link, None, None

    link, error, status = await run_in_threadpool(create_link)

    if error:
        return jsonify({"error": error}), status

    return (
        jsonify(
            {
                "id": link.id,
                "issue_id": link.issue_id,
                "milestone_id": link.milestone_id,
            }
        ),
        201,
    )


@bp.route("/<int:id>/milestones/<int:milestone_id>", methods=["DELETE"])
@login_required
@require_scope("issues:write")
async def unlink_issue_from_milestone(id: int, milestone_id: int):
    """
    Remove a milestone link from an issue.

    Path Parameters:
        - id: Issue ID
        - milestone_id: Milestone ID

    Returns:
        204: Link removed
        404: Issue or link not found

    Example:
        DELETE /api/v1/issues/1/milestones/3
    """
    db = current_app.db

    tenant_id = _tenant_id()
    if not tenant_id:
        return jsonify({"error": "Tenant not found"}), 403

    def delete_link():
        # Verify issue exists and belongs to caller's tenant
        issue = get_tenant_scoped_issue(db, id, tenant_id)
        if not issue:
            return None, "Issue not found", 404

        # Find and delete link
        deleted = db(
            (db.issue_milestone_links.issue_id == id)
            & (db.issue_milestone_links.milestone_id == milestone_id)
        ).delete()

        if not deleted:
            return None, "Link not found", 404

        db.commit()
        return True, None, None

    result, error, status = await run_in_threadpool(delete_link)

    if error:
        return jsonify({"error": error}), status

    return "", 204
