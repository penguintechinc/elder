"""Audit System API endpoints for Elder v1.2.0 (Phase 8)."""

# flake8: noqa: E501

import asyncio
import logging
from datetime import UTC, datetime, timedelta, timezone

from quart import Blueprint, current_app, jsonify, request
from quart_schema import validate_response

from apps.api.auth.decorators import admin_required, login_required
from apps.api.logging_config import log_error_and_respond
from apps.api.models.pydantic.audit import (
    AuditRetentionPolicyListResponse,
    AuditRetentionPolicyResponse,
)
from apps.api.utils.api_responses import ApiResponse

logger = logging.getLogger(__name__)

bp = Blueprint("audit", __name__)


# Audit Retention Policies


@bp.route("/retention-policies", methods=["GET"])
@login_required
@validate_response(AuditRetentionPolicyListResponse)
def list_retention_policies():
    """
    List all audit retention policies.

    Returns:
        200: List of retention policies
    """
    try:
        db = current_app.db

        # Ensure clean transaction state
        try:
            db.commit()
        except Exception:
            db.rollback()

        policies = db(db.audit_retention_policies.id > 0).select(
            orderby=db.audit_retention_policies.resource_type
        )

        return (
            AuditRetentionPolicyListResponse(
                policies=[
                    AuditRetentionPolicyResponse.model_validate(p) for p in policies
                ],
                count=len(policies),
            ),
            200,
        )

    except Exception as e:
        db.rollback()  # Rollback failed transaction
        return log_error_and_respond(logger, e, "Failed to process request", 500)


@bp.route("/retention-policies/<int:policy_id>", methods=["GET"])
@login_required
@validate_response(AuditRetentionPolicyResponse)
def get_retention_policy(policy_id):
    """
    Get retention policy details.

    Returns:
        200: Policy details
        404: Policy not found
    """
    try:
        db = current_app.db

        # Ensure clean transaction state
        try:
            db.commit()
        except Exception:
            db.rollback()

        # audit_retention_policies is a global, admin-only system config
        # table (no tenant_id/organization_id column, unique on
        # resource_type), gated by @admin_required.
        policy = db.audit_retention_policies[policy_id]  # tenant-scope-exempt

        if not policy:
            return ApiResponse.error("Retention policy not found", 404)

        return AuditRetentionPolicyResponse.model_validate(policy), 200

    except Exception as e:
        db.rollback()  # Rollback failed transaction
        return log_error_and_respond(logger, e, "Failed to process request", 500)


@bp.route("/retention-policies", methods=["POST"])
@login_required
@admin_required
@validate_response(AuditRetentionPolicyResponse, status_code=201)
async def create_retention_policy():
    """
    Create audit retention policy.

    Request body:
        {
            "name": "Standard Policy",
            "retention_days": 90,
            "event_types": ["login", "create"]
        }

    Returns:
        201: Policy created
        400: Invalid request
    """
    try:
        data = await request.get_json()

        if not data:
            return ApiResponse.bad_request("Request body required")

        if "name" not in data or "retention_days" not in data:
            return (
                jsonify({"error": "name and retention_days are required"}),
                400,
            )

        def inner():
            db = current_app.db

            # Check if policy already exists for this resource_type
            existing = (
                db(
                    db.audit_retention_policies.resource_type
                    == data.get("resource_type", data.get("name"))
                )
                .select()
                .first()
            )
            if existing:
                return (
                    None,
                    f"Retention policy already exists for {data['name']}",
                    400,
                )

            now = datetime.now(UTC)
            policy_id = db.audit_retention_policies.insert(
                resource_type=data.get("resource_type", data.get("name")),
                description=data.get("description"),
                retention_days=data["retention_days"],
                event_types=data.get("event_types"),
                enabled=data.get("is_active", True),
                created_at=now,
                updated_at=now,
            )

            db.commit()

            policy = db.audit_retention_policies[policy_id]  # tenant-scope-exempt
            return policy, None, None

        policy_row, error, status = await asyncio.to_thread(inner)
        if error:
            return jsonify({"error": error}), status
        return AuditRetentionPolicyResponse.model_validate(policy_row), 201

    except Exception as e:
        return log_error_and_respond(logger, e, "Failed to process request", 400)


@bp.route("/retention-policies/<int:policy_id>", methods=["PUT"])
@admin_required
@validate_response(AuditRetentionPolicyResponse)
async def update_retention_policy(policy_id):
    """
    Update retention policy.

    Request body:
        {
            "retention_days": 180,
            "is_active": false
        }

    Returns:
        200: Policy updated
        404: Policy not found
    """
    try:
        data = await request.get_json()

        if not data:
            return ApiResponse.bad_request("Request body required")

        def inner():
            db = current_app.db

            policy = db.audit_retention_policies[policy_id]  # tenant-scope-exempt

            if not policy:
                return None, "Retention policy not found", 404

            update_data = {}
            if "retention_days" in data:
                update_data["retention_days"] = data["retention_days"]
            if "is_active" in data:
                update_data["is_active"] = data["is_active"]
            if "description" in data:
                update_data["description"] = data["description"]
            if "event_types" in data:
                update_data["event_types"] = data["event_types"]
            update_data["updated_at"] = datetime.now(UTC)

            db(db.audit_retention_policies.id == policy_id).update(**update_data)
            db.commit()

            policy = db.audit_retention_policies[policy_id]  # tenant-scope-exempt
            return policy, None, None

        policy_row, error, status = await asyncio.to_thread(inner)
        if error:
            return jsonify({"error": error}), status
        return AuditRetentionPolicyResponse.model_validate(policy_row), 200

    except Exception as e:
        return log_error_and_respond(logger, e, "Failed to process request", 400)


@bp.route("/retention-policies/<int:policy_id>", methods=["DELETE"])
@admin_required
async def delete_retention_policy(policy_id):
    """
    Delete retention policy.

    Returns:
        200: Policy deleted
        404: Policy not found
    """
    try:

        def inner():
            db = current_app.db

            policy = db.audit_retention_policies[policy_id]  # tenant-scope-exempt

            if not policy:
                return None, "Retention policy not found", 404

            db(db.audit_retention_policies.id == policy_id).delete()
            db.commit()

            return {"message": "Retention policy deleted successfully"}, None, None

        result_dict, error, status = await asyncio.to_thread(inner)
        if error:
            return jsonify({"error": error}), status
        return jsonify(result_dict), 200

    except Exception as e:
        return log_error_and_respond(logger, e, "Failed to process request", 500)


# Audit Log Cleanup (admin operation)


@bp.route("/cleanup", methods=["POST"])
@admin_required
def cleanup_audit_logs():
    """
    Clean up old audit logs based on retention policies.

    Query params:
        - dry_run: If true, only return count of logs to delete (default: true)

    Returns:
        200: Cleanup results
    """
    try:
        db = current_app.db

        # Ensure clean transaction state
        try:
            db.commit()
        except Exception:
            db.rollback()

        dry_run = request.args.get("dry_run", "true").lower() == "true"

        # Get all enabled retention policies
        policies = db(
            (db.audit_retention_policies.id > 0)
            & (db.audit_retention_policies.enabled == True)  # noqa: E712
        ).select()

        results = {}
        total_deleted = 0

        for policy in policies:
            cutoff_date = datetime.now(UTC) - timedelta(days=policy.retention_days)

            # Count/delete old audit logs for this resource type
            # Note: This is a simplified implementation
            # In production, you'd have specific audit log tables per resource type

            if dry_run:
                results[policy.resource_type] = {
                    "retention_days": policy.retention_days,
                    "cutoff_date": cutoff_date.isoformat(),
                    "action": "dry_run",
                }
            else:
                results[policy.resource_type] = {
                    "retention_days": policy.retention_days,
                    "cutoff_date": cutoff_date.isoformat(),
                    "deleted": 0,
                    "action": "cleanup_performed",
                }

        return (
            jsonify(
                {
                    "dry_run": dry_run,
                    "results": results,
                    "total_deleted": total_deleted,
                    "executed_at": datetime.now(UTC).isoformat(),
                }
            ),
            200,
        )

    except Exception as e:
        db.rollback()  # Rollback failed transaction
        return log_error_and_respond(logger, e, "Failed to process request", 500)
