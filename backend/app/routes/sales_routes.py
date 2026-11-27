"""Sales management routes for branch-level transactions."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from http import HTTPStatus

from flask import Blueprint, jsonify, request, g, current_app
from sqlalchemy.orm import joinedload

from ..extensions import db
from ..models import (
    Branch,
    Product,
    Sale,
    SaleItem,
    SaleStatus,
)
from ..services.inventory_service import deduct_ingredients_for_sale, get_transaction_type_id, InsufficientStockError
from ..utils.db_helpers import serialize_dt
from ..utils.security import token_required
from ..utils.branch_helpers import resolve_branch_id_from_request

sales_bp = Blueprint("sales", __name__, url_prefix="/api/sales")

def _parse_datetime(value: object) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise ValueError("sale_date must be ISO formatted.")
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt

def _parse_quantity(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError("quantity must be an integer.")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("quantity must be an integer.")
    try:
        quantity = int(value)
    except (TypeError, ValueError):
        raise ValueError("quantity must be an integer.")
    if quantity <= 0:
        raise ValueError("quantity must be greater than zero.")
    return quantity

def _serialize_sale(sale: Sale) -> dict[str, object]:
    return {
        "sale_id": sale.sale_id,
        "branch_id": sale.branch_id,
        "total_amount": float(sale.total_amount),
        "sale_datetime": serialize_dt(sale.sale_datetime),
        "status_id": sale.status_id,
        "payment_mode": sale.payment_mode,
        "items": [
            {
                "sale_item_id": item.sale_item_id,
                "product_id": item.product_id,
                "product_name": item.product.name if item.product else None,
                "quantity": item.quantity,
                "unit_price": float(item.unit_price),
                "line_total": float(item.line_total),
            }
            for item in sale.items
        ],
    }

def _sale_status_paid_id() -> int | tuple[dict[str, object], int]:
    status = SaleStatus.query.filter_by(status_name="PAID").first()
    if not status:
        return jsonify(
            {"error": "Sale status 'PAID' is not configured."}
        ), HTTPStatus.INTERNAL_SERVER_ERROR
    return status.sale_status_id

@sales_bp.route("", methods=["POST"])
@token_required({"BRANCH_OWNER", "MANAGER", "STAFF"})
def create_sale() -> tuple[dict[str, object], int]:
    payload = request.get_json(silent=True) or {}

    branch_id_param = request.args.get("branch_id", type=int) or payload.get(
        "branch_id"
    )
    if branch_id_param is not None:
        try:
            branch_id_param = int(branch_id_param)
        except (TypeError, ValueError):
            return jsonify(
                {"error": "branch_id must be numeric."}
            ), HTTPStatus.BAD_REQUEST

    try:
        branch_id_result = resolve_branch_id_from_request(branch_id_param)
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), HTTPStatus.FORBIDDEN
    except ValueError as exc:
        return jsonify({"error": str(exc)}), HTTPStatus.BAD_REQUEST

    branch = db.session.get(
        Branch, branch_id_result,
        options=[joinedload(Branch.franchise), joinedload(Branch.status)]
    )
    if not branch:
        return jsonify({"error": "Branch not found."}), HTTPStatus.NOT_FOUND

    if branch.status and branch.status.status_name != "ACTIVE":
        return jsonify({"error": "Inactive branches cannot record sales."}), HTTPStatus.FORBIDDEN

    try:
        sale_datetime = _parse_datetime(payload.get("sale_date"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), HTTPStatus.BAD_REQUEST

    items_payload = payload.get("items")
    if not isinstance(items_payload, list) or not items_payload:
        return jsonify(
            {"error": "items must be a non-empty list."}
        ), HTTPStatus.BAD_REQUEST

    status_id = _sale_status_paid_id()
    if isinstance(status_id, tuple):
        return status_id

    current_user = getattr(g, "current_user", None)

    VALID_PAYMENT_MODES = {"Cash", "Card", "UPI", "Other"}
    payment_mode = payload.get("payment_mode", "Cash")
    if payment_mode not in VALID_PAYMENT_MODES:
        return jsonify({"error": "Invalid payment_mode."}), HTTPStatus.BAD_REQUEST

    validated_items: list[tuple[Product, int, Decimal, Decimal]] = []
    running_total = Decimal("0")

    for entry in items_payload:
        if not isinstance(entry, dict):
            return jsonify({"error": "Each sale item must be an object."}), HTTPStatus.BAD_REQUEST

        product_id_raw = entry.get("product_id")
        quantity_raw = entry.get("quantity")

        if product_id_raw is None:
            return jsonify(
                {"error": "Each item requires a product_id."}
            ), HTTPStatus.BAD_REQUEST

        try:
            product_id = int(product_id_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "product_id must be numeric."}), HTTPStatus.BAD_REQUEST

        product = db.session.get(Product, product_id)
        if not product or product.franchise_id != branch.franchise_id or not product.is_active:
            return jsonify(
                {"error": f"Product {product_id} is not available for this branch."}
            ), HTTPStatus.BAD_REQUEST

        try:
            quantity = _parse_quantity(quantity_raw)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), HTTPStatus.BAD_REQUEST

        unit_price = product.base_price
        line_total = unit_price * quantity
        running_total += line_total
        validated_items.append((product, quantity, unit_price, line_total))

    sale = Sale(
        branch_id=branch.branch_id,
        sale_datetime=sale_datetime,
        total_amount=running_total,
        status_id=status_id,
        payment_mode=payment_mode,
        sold_by_user_id=current_user.user_id if current_user else None,
    )
    db.session.add(sale)
    db.session.flush()

    sale_item_records: list[tuple[SaleItem, Product, int]] = []
    for product, quantity, unit_price, line_total in validated_items:
        sale_item = SaleItem(
            sale_id=sale.sale_id,
            product_id=product.product_id,
            quantity=quantity,
            unit_price=unit_price,
            line_total=line_total,
        )
        db.session.add(sale_item)
        db.session.flush()
        sale_item_records.append((sale_item, product, quantity))

    try:
        transaction_type_out_id = get_transaction_type_id("OUT")
    except LookupError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), HTTPStatus.INTERNAL_SERVER_ERROR

    try:
        deduct_ingredients_for_sale(
            branch_id=branch.branch_id,
            sale_items=sale_item_records,
            transaction_type_out_id=transaction_type_out_id,
            created_by_user_id=current_user.user_id if current_user else None,
            sale_id=sale.sale_id,
        )
    except InsufficientStockError as exc:
        db.session.rollback()
        return jsonify({"error": f"Insufficient stock for {exc.stock_item_name}."}), HTTPStatus.BAD_REQUEST

    sale.total_amount = running_total

    db.session.commit()

    # Best-effort royalty recording — uses a savepoint so the sale stays committed
    try:
        from ..services.royalty_service import (
            get_active_royalty_config,
            calculate_royalty_split,
            record_sale_royalty,
        )
        royalty_config = get_active_royalty_config(branch.franchise_id)
        if royalty_config:
            with db.session.begin_nested():
                franchisor_amount, branch_owner_amount = calculate_royalty_split(
                    sale.total_amount, royalty_config
                )
                record_sale_royalty(
                    sale_id=sale.sale_id,
                    config=royalty_config,
                    franchisor_amount=franchisor_amount,
                    branch_owner_amount=branch_owner_amount,
                )
    except Exception as exc:
        current_app.logger.error(
            "Royalty recording failed for sale %s: %s", sale.sale_id, exc
        )
    finally:
        db.session.commit()

    sale = db.session.get(
        Sale, sale.sale_id,
        options=[joinedload(Sale.items).joinedload(SaleItem.product)]
    )
    return jsonify(_serialize_sale(sale)), HTTPStatus.CREATED

@sales_bp.route("", methods=["GET"])
@token_required({"FRANCHISOR", "BRANCH_OWNER", "MANAGER", "STAFF"})
def list_sales() -> tuple[list[dict[str, object]], int]:
    branch_id_param = request.args.get("branch_id", type=int)

    query = Sale.query.options(
        joinedload(Sale.items).joinedload(SaleItem.product)
    ).order_by(Sale.sale_datetime.desc())

    try:
        branch_result = resolve_branch_id_from_request(branch_id_param)
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), HTTPStatus.FORBIDDEN
    except ValueError as exc:
        return jsonify({"error": str(exc)}), HTTPStatus.BAD_REQUEST
    query = query.filter(Sale.branch_id == branch_result)

    records = query.all()
    return jsonify([_serialize_sale(record) for record in records]), HTTPStatus.OK

@sales_bp.route("/products", methods=["GET"])
@token_required({"FRANCHISOR", "BRANCH_OWNER", "MANAGER", "STAFF"})
def list_products() -> tuple[list[dict[str, object]], int]:
    branch_id_param = request.args.get("branch_id", type=int)
    try:
        branch_result = resolve_branch_id_from_request(branch_id_param)
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), HTTPStatus.FORBIDDEN
    except ValueError as exc:
        return jsonify({"error": str(exc)}), HTTPStatus.BAD_REQUEST

    branch = db.session.get(Branch, branch_result)
    if not branch:
        return jsonify({"error": "Branch not found."}), HTTPStatus.NOT_FOUND

    products = (
        Product.query.filter_by(franchise_id=branch.franchise_id, is_active=True)
        .order_by(Product.name.asc())
        .all()
    )

    payload = [
        {
            "product_id": product.product_id,
            "product_name": product.name,
            "base_price": float(product.base_price),
        }
        for product in products
    ]

    return jsonify(payload), HTTPStatus.OK
