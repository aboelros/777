"""
Catalog API Router - REST endpoints for products, variants, pricing, and atomic inventory.
Enforces TenantContext authorization on all operations.
"""

from typing import Any, List, Optional
from uuid import UUID
from datetime import datetime, timezone
import json
import hmac
import hashlib
import base64
import re
from fastapi import APIRouter, Depends, status, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.tenant_session import TenantSession
from app.api.dependencies.tenant import get_tenant_context, TenantContext
from app.domains.integrations.models import Integration, IntegrationStatus
from app.domains.products.repository_catalog import CatalogRepository
from app.domains.products.schemas_catalog import (
    ProductCatalogCreate, ProductCatalogResponse, PriceResolutionSchema,
    StockDeductionRequest, StockDeductionResult,
)
from app.domains.products.service_pricing import PricingService
from app.domains.products.service_inventory import InventoryService
from app.domains.products.service_sync import CatalogSyncService

router = APIRouter()
_SHOPIFY_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")


def _canonical_shopify_domain(raw: str) -> Optional[str]:
    """Canonicalize and validate a Shopify store domain; return None if invalid."""
    d = re.sub(r"^https?://", "", raw.strip(), flags=re.IGNORECASE).rstrip("/.").lower()
    return d if d and _SHOPIFY_DOMAIN_RE.fullmatch(d) else None


@router.post("/{project_id}/products", response_model=ProductCatalogResponse, status_code=status.HTTP_201_CREATED)
async def create_product(
    project_id: UUID,
    product_in: ProductCatalogCreate,
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Create a new product and child variants scoped to tenant."""
    if tenant.role not in ["owner", "moderator", "admin"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    repo = CatalogRepository(db)
    product = await repo.create_product(tenant.project_id, product_in)
    await db.commit()
    return product


@router.get("/{project_id}/products", response_model=List[ProductCatalogResponse])
async def list_products(
    project_id: UUID,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    category: Optional[str] = None,
    search: Optional[str] = None,
    in_stock_only: bool = False,
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """List tenant products with child variants."""
    repo = CatalogRepository(db)
    products, _ = await repo.list_products(
        project_id=tenant.project_id,
        category=category,
        search=search,
        in_stock_only=in_stock_only,
        limit=limit,
        offset=skip
    )
    return products


@router.get("/{project_id}/products/{product_id}", response_model=ProductCatalogResponse)
async def get_product(
    project_id: UUID,
    product_id: UUID,
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Fetch product by ID within tenant."""
    repo = CatalogRepository(db)
    product = await repo.get_product(tenant.project_id, product_id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found or access denied.")
    return product


@router.delete("/{project_id}/products/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_product(
    project_id: UUID,
    product_id: UUID,
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> None:
    """Soft delete product and its variants."""
    if tenant.role not in ["owner", "moderator", "admin"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    repo = CatalogRepository(db)
    success = await repo.soft_delete(tenant.project_id, product_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found or access denied.")
    await db.commit()


@router.get("/{project_id}/price", response_model=PriceResolutionSchema)
async def get_price(
    project_id: UUID,
    product_id: UUID,
    variant_id: Optional[UUID] = None,
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Resolve authoritative price with Decimal accuracy and discount validation."""
    repo = CatalogRepository(db)
    product = await repo.get_product(tenant.project_id, product_id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found.")

    variant = None
    if variant_id:
        variant = next((v for v in product.variants if v.id == variant_id), None)
        if not variant:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Variant not found.")

    pricing_service = PricingService()
    return pricing_service.resolve_price(product, variant)


@router.post("/{project_id}/inventory/deduct", response_model=StockDeductionResult)
async def deduct_inventory(
    project_id: UUID,
    req: StockDeductionRequest,
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Execute atomic, race-safe stock deduction."""
    if tenant.role not in ["owner", "moderator", "admin"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    inv_service = InventoryService(db)
    result = await inv_service.execute_atomic_deduction(tenant.project_id, req)
    if not result.success:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=result.message)
    await db.commit()
    return result


@router.post("/{project_id}/sync/shopify")
async def sync_shopify_catalog(
    project_id: UUID,
    request: Request,
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_db)
) -> Any:
    """Hardened store-specific Shopify webhook ingress with store secret, rotation & deduplication."""
    if tenant.role not in ["owner", "moderator", "admin"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")
    if tenant.project_id != project_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    raw_body = await request.body()
    signature = request.headers.get("X-Shopify-Hmac-Sha256")
    if not signature:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing Shopify HMAC signature header")

    tenant_db = TenantSession(db, tenant.project_id)

    # 1. Resolve registered store-specific integration
    stmt = select(Integration).where(
        Integration.project_id == tenant.project_id,
        Integration.provider == "shopify"
    )
    integ = (await tenant_db.execute(stmt)).scalars().first()
    if not integ or not integ.config:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No Shopify integration found for project.")

    # 2. Verify store domain header if present
    shop_domain_header = request.headers.get("X-Shopify-Shop-Domain")
    if shop_domain_header:
        req_domain = _canonical_shopify_domain(shop_domain_header)
        exp_domain = _canonical_shopify_domain(str(integ.config.get("shop_url") or integ.config.get("shop_domain") or ""))
        if not req_domain or (exp_domain and req_domain != exp_domain):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Shopify store domain mismatch.")

    # 3. Resolve store-specific secrets (no global fallback allowed)
    primary_sec = integ.config.get("webhook_secret") or integ.config.get("api_secret")
    prev_sec = integ.config.get("previous_webhook_secret") or integ.config.get("previous_api_secret")
    if not primary_sec and not prev_sec:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing store-specific Shopify secret.")

    def _check(sec: Optional[str]) -> bool:
        if not sec:
            return False
        exp = base64.b64encode(hmac.new(sec.encode("utf-8"), raw_body, hashlib.sha256).digest()).decode("utf-8")
        return hmac.compare_digest(exp, signature)

    if not (_check(primary_sec) or _check(prev_sec)):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Shopify HMAC signature")

    # 4. Validate delivery identifier
    raw_delivery_id = (
        request.headers.get("X-Shopify-Webhook-Id")
        or request.headers.get("X-Shopify-Delivery-Id")
        or request.headers.get("X-Shopify-Event-Id")
    )
    if raw_delivery_id is not None and (not raw_delivery_id.strip() or len(raw_delivery_id.strip()) > 255):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Malformed Shopify delivery identifier.")
    delivery_id = raw_delivery_id.strip() if raw_delivery_id else None

    # 5. Stale-event protection (reject events older than 48 hours)
    trig_header = request.headers.get("X-Shopify-Triggered-At")
    if trig_header:
        try:
            trig_time = datetime.fromisoformat(trig_header.replace("Z", "+00:00"))
            if (datetime.now(timezone.utc) - trig_time).total_seconds() > 172800:
                return {"status": "skipped", "reason": "stale_event_expired", "delivery_id": delivery_id}
        except Exception:
            pass

    # 6. Durable delivery ID deduplication (after HMAC authentication)
    repo = CatalogRepository(tenant_db)
    if delivery_id:
        is_new = await repo.record_delivery_id(tenant.project_id, delivery_id, topic=request.headers.get("X-Shopify-Topic"))
        if not is_new:
            return {"status": "duplicate_ignored", "delivery_id": delivery_id, "message": "Webhook already processed"}

    # 7. Parse payload and ingest
    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload")

    sync_service = CatalogSyncService(tenant_db)
    result = await sync_service.ingest_shopify_product(tenant.project_id, payload)
    if isinstance(result, dict):
        result["delivery_id"] = delivery_id
    await tenant_db.commit()
    return result
