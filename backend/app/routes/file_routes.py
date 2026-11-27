"""File serving endpoint for database-stored blobs."""

from __future__ import annotations

from http import HTTPStatus

from flask import Blueprint, Response, g, jsonify

from ..extensions import db
from ..models import Branch, FileBlob, Franchise, FranchiseApplication
from ..utils.branch_helpers import _current_role, get_role_name
from ..utils.security import token_required

file_bp = Blueprint("files", __name__, url_prefix="/api/files")


def _can_access_blob(blob_id: int) -> bool:
    """Verify the authenticated caller is authorized to read this file blob."""
    role = _current_role()
    role_name = get_role_name(role)
    current_user = getattr(g, "current_user", None)

    franchise_menu = Franchise.query.filter_by(menu_blob_id=blob_id).first()
    if franchise_menu:
        if role_name == "FRANCHISOR":
            return getattr(current_user, "franchisor_id", None) == franchise_menu.franchisor_id
        if role and role.scope_type == "BRANCH" and role.scope_id:
            branch = db.session.get(Branch, role.scope_id)
            return bool(branch and branch.franchise_id == franchise_menu.franchise_id)
        return False

    application_doc = FranchiseApplication.query.filter_by(document_blob_id=blob_id).first()
    if application_doc:
        if role_name == "FRANCHISOR":
            franchise = db.session.get(Franchise, application_doc.franchise_id)
            return bool(
                franchise
                and getattr(current_user, "franchisor_id", None) == franchise.franchisor_id
            )
        if current_user is not None:
            return application_doc.branch_owner_user_id == getattr(current_user, "user_id", None)
        return False

    return False


@file_bp.route("/<int:blob_id>", methods=["GET"])
@token_required()
def serve_file(blob_id: int) -> Response:
    """Serve a file stored as a database blob after verifying ownership."""
    blob = db.session.get(FileBlob, blob_id)
    if not blob:
        return jsonify({"error": "File not found."}), HTTPStatus.NOT_FOUND

    if not _can_access_blob(blob_id):
        return jsonify({"error": "You do not have permission to access this file."}), HTTPStatus.FORBIDDEN

    return Response(
        blob.file_data,
        mimetype=blob.mime_type,
        headers={
            "Content-Disposition": f'inline; filename="{blob.original_filename}"',
            "Content-Length": str(len(blob.file_data)),
            "Cache-Control": "private, no-store",
        },
    )
