"""Regression tests for security fixes, multi-item stock validation, and hosting endpoints."""

from decimal import Decimal

from app.models import (
    BranchInventory,
    FileBlob,
    Franchise,
    FranchiseApplication,
    Franchisor,
    Product,
    ProductCategory,
    ProductIngredient,
    StockItem,
    Unit,
    User,
)
from app.utils.security import generate_token, hash_password


def test_health_check_endpoint(client):
    """Health check endpoint returns 200 OK for hosting providers."""
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}


def test_cross_franchisor_cannot_reject_application(client, db_session):
    """A franchisor cannot reject another franchisor's pending application."""
    f1 = Franchisor(
        organization_name="Brand One",
        contact_person="Owner One",
        email="brand1@org.com",
        phone="9111111111",
        password_hash=hash_password("Password123!"),
    )
    f2 = Franchisor(
        organization_name="Brand Two",
        contact_person="Owner Two",
        email="brand2@org.com",
        phone="9222222222",
        password_hash=hash_password("Password123!"),
    )
    db_session.add_all([f1, f2])
    db_session.flush()

    franchise1 = Franchise(franchisor_id=f1.franchisor_id, name="Brand One Cafe")
    applicant = User(
        name="Applicant",
        email="app1@demo.com",
        phone="9333333333",
        password_hash=hash_password("Password123!"),
    )
    db_session.add_all([franchise1, applicant])
    db_session.flush()

    application = FranchiseApplication(
        franchise_id=franchise1.franchise_id,
        branch_owner_user_id=applicant.user_id,
        proposed_location="Mumbai, Maharashtra, India, 400001",
        investment_capacity=Decimal("500000"),
        status_id=1,
    )
    db_session.add(application)
    db_session.commit()

    f2_headers = {"Authorization": f"Bearer {generate_token(f2.franchisor_id, role='FRANCHISOR')}"}
    resp = client.put(
        f"/api/franchises/applications/{application.application_id}/reject",
        json={"notes": "Not authorized to reject this"},
        headers=f2_headers,
    )
    assert resp.status_code == 403


def test_file_serving_enforces_ownership(client, db_session):
    """Private application documents cannot be downloaded by unrelated franchisors."""
    f1 = Franchisor(
        organization_name="Doc Brand One",
        contact_person="Doc Owner",
        email="doc1@org.com",
        phone="9444444444",
        password_hash=hash_password("Password123!"),
    )
    f2 = Franchisor(
        organization_name="Doc Brand Two",
        contact_person="Other Owner",
        email="doc2@org.com",
        phone="9555555555",
        password_hash=hash_password("Password123!"),
    )
    db_session.add_all([f1, f2])
    db_session.flush()

    franchise1 = Franchise(franchisor_id=f1.franchisor_id, name="Doc Brand One")
    applicant = User(
        name="Doc Applicant",
        email="docapp@demo.com",
        phone="9666666666",
        password_hash=hash_password("Password123!"),
    )
    blob = FileBlob(
        original_filename="secret.pdf",
        mime_type="application/pdf",
        file_data=b"%PDF-1.4 test",
        file_size=13,
    )
    db_session.add_all([franchise1, applicant, blob])
    db_session.flush()

    application = FranchiseApplication(
        franchise_id=franchise1.franchise_id,
        branch_owner_user_id=applicant.user_id,
        proposed_location="Surat, Gujarat",
        investment_capacity=Decimal("300000"),
        document_blob_id=blob.blob_id,
        status_id=1,
    )
    db_session.add(application)
    db_session.commit()

    f2_headers = {"Authorization": f"Bearer {generate_token(f2.franchisor_id, role='FRANCHISOR')}"}
    denied = client.get(f"/api/files/{blob.blob_id}", headers=f2_headers)
    assert denied.status_code == 403

    f1_headers = {"Authorization": f"Bearer {generate_token(f1.franchisor_id, role='FRANCHISOR')}"}
    allowed = client.get(f"/api/files/{blob.blob_id}", headers=f1_headers)
    assert allowed.status_code == 200


def test_multi_product_sale_aggregates_shared_ingredient_stock(client, setup_franchise_branch, db_session):
    """Combined required stock across multiple items in one sale cannot oversell inventory."""
    f_id, b_id, branch_headers = setup_franchise_branch

    unit = Unit.query.first()
    cat = ProductCategory(franchise_id=f_id, name="Coffee")
    db_session.add(cat)
    db_session.flush()

    beans = StockItem(franchise_id=f_id, name="Coffee Beans", unit_id=unit.unit_id)
    p1 = Product(franchise_id=f_id, category_id=cat.category_id, name="Espresso", base_price=Decimal("100"))
    p2 = Product(franchise_id=f_id, category_id=cat.category_id, name="Latte", base_price=Decimal("150"))
    db_session.add_all([beans, p1, p2])
    db_session.flush()

    db_session.add_all([
        ProductIngredient(product_id=p1.product_id, stock_item_id=beans.stock_item_id, quantity_required=Decimal("6")),
        ProductIngredient(product_id=p2.product_id, stock_item_id=beans.stock_item_id, quantity_required=Decimal("6")),
        BranchInventory(branch_id=b_id, stock_item_id=beans.stock_item_id, quantity=Decimal("10")),
    ])
    db_session.commit()

    # Each product individually needs 6 <= 10, but combined they need 12 > 10
    resp = client.post(
        "/api/sales",
        json={
            "branch_id": b_id,
            "payment_mode": "Cash",
            "items": [
                {"product_id": p1.product_id, "quantity": 1},
                {"product_id": p2.product_id, "quantity": 1},
            ],
        },
        headers=branch_headers,
    )
    assert resp.status_code == 400
    assert "Insufficient stock" in resp.get_json()["error"]
