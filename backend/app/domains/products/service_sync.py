"""
Catalog Synchronization Service - Idempotent sync for Shopify and external platforms.
Handles webhook payloads, variant mapping, and stale event rejection.
"""

from decimal import Decimal
from typing import Dict, Any, List, Optional
from uuid import UUID
from datetime import datetime, timezone
import structlog
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_
from sqlalchemy.exc import IntegrityError

from app.domains.products.models import Product, ProductVariant
from app.domains.products.repository_catalog import CatalogRepository
from app.domains.products.schemas_catalog import ProductCatalogCreate, VariantCreateSchema

logger = structlog.get_logger(__name__)


class CatalogSyncService:
    """Synchronizes external e-commerce catalogs into the authoritative Automio store."""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = CatalogRepository(session)

    async def ingest_shopify_product(
        self,
        project_id: UUID,
        payload: Dict[str, Any],
        event_time: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """
        Idempotently creates or updates a product and its variants from Shopify.
        Rejects stale updates if existing record has a newer updated_at timestamp.
        """
        ext_id = str(payload.get("id"))
        title = payload.get("title", "Untitled Product")
        description = payload.get("body_html") or payload.get("description", "")
        vendor = payload.get("vendor")
        product_type = payload.get("product_type")
        raw_variants = payload.get("variants", [])
        images = [{"url": img.get("src")} for img in payload.get("images", []) if img.get("src")]
        tags = [t.strip() for t in payload.get("tags", "").split(",") if t.strip()]

        # Parse Shopify timestamp for stale event detection
        updated_at_str = payload.get("updated_at")
        payload_time = None
        if updated_at_str:
            try:
                payload_time = datetime.fromisoformat(updated_at_str.replace("Z", "+00:00"))
            except ValueError:
                payload_time = None
        event_timestamp = payload_time or event_time or datetime.now(timezone.utc)
        if event_timestamp.tzinfo is None:
            event_timestamp = event_timestamp.replace(tzinfo=timezone.utc)

        # Check existing product by external_id or legacy shopify_product_id within tenant
        stmt = (
            select(Product)
            .where(
                Product.project_id == project_id,
                or_(
                    Product.external_id == ext_id,
                    Product.extra_data["shopify_product_id"].astext == ext_id
                )
            )
            .with_for_update()
        )
        res = await self.session.execute(stmt)
        existing = res.scalar_one_or_none()

        if existing:
            # Stale event guard: reject if existing record was updated after this webhook was generated
            rec_time = existing.updated_at or existing.created_at
            if rec_time:
                if rec_time.tzinfo is None:
                    rec_time = rec_time.replace(tzinfo=timezone.utc)
                if rec_time > event_timestamp:
                    logger.info("Skipping stale Shopify sync event", product_id=str(existing.id), event_time=event_timestamp)
                    return {"status": "skipped", "reason": "stale_event", "product_id": str(existing.id)}

            # Update existing product
            existing.name = title
            existing.description = description
            existing.brand = vendor
            existing.product_type = product_type
            existing.images = images
            existing.tags = tags
            existing.external_id = ext_id
            existing.updated_at = event_timestamp
            await self.session.flush()
            product_record = existing
        else:
            # Create new product with conflict-safe savepoint
            first_v = raw_variants[0] if raw_variants else {}
            base_price = Decimal(str(first_v.get("price", "0.00")))
            base_sku = first_v.get("sku") or f"SP-{ext_id[:8]}"

            product_record = Product(
                project_id=project_id,
                name=title,
                description=description,
                brand=vendor,
                product_type=product_type,
                sku=base_sku,
                price=base_price,
                currency="USD",
                stock_quantity=sum(v.get("inventory_quantity", 0) for v in raw_variants),
                in_stock=any(v.get("inventory_quantity", 0) > 0 for v in raw_variants),
                images=images,
                tags=tags,
                external_id=ext_id,
                extra_data={"shopify_product_id": ext_id},
                updated_at=event_timestamp
            )
            try:
                self.session.add(product_record)
                await self.session.flush()
            except IntegrityError:
                # Concurrent delivery created product simultaneously; reload existing
                res = await self.session.execute(stmt)
                product_record = res.scalar_one()

        # Synchronize child variants
        for v in raw_variants:
            v_ext_id = str(v.get("id"))
            v_sku = v.get("sku") or f"{product_record.sku}-{v_ext_id[:6]}"
            v_price = Decimal(str(v.get("price", "0.00")))
            v_stock = int(v.get("inventory_quantity", 0))

            options = {}
            for idx in [1, 2, 3]:
                val = v.get(f"option{idx}")
                if val and val != "Default Title":
                    options[f"option_{idx}"] = str(val)

            var_stmt = (
                select(ProductVariant)
                .where(
                    ProductVariant.project_id == project_id,
                    ProductVariant.external_id == v_ext_id
                )
                .with_for_update()
            )
            v_res = await self.session.execute(var_stmt)
            existing_var = v_res.scalar_one_or_none()

            if existing_var:
                existing_var.title = v.get("title", "Default")
                existing_var.sku = v_sku
                existing_var.price = v_price
                existing_var.stock_quantity = v_stock
                existing_var.in_stock = v_stock > 0
                existing_var.options = options
            else:
                new_var = ProductVariant(
                    product_id=product_record.id,
                    project_id=project_id,
                    title=v.get("title", "Default"),
                    sku=v_sku,
                    price=v_price,
                    stock_quantity=v_stock,
                    in_stock=v_stock > 0,
                    options=options,
                    external_id=v_ext_id
                )
                try:
                    self.session.add(new_var)
                    await self.session.flush()
                except IntegrityError:
                    # Concurrent variant creation race: reload and update
                    v_res = await self.session.execute(var_stmt)
                    existing_var = v_res.scalar_one_or_none()
                    if existing_var:
                        existing_var.price = v_price
                        existing_var.stock_quantity = v_stock

        await self.session.flush()
        return {"status": "success", "product_id": str(product_record.id), "variants_synced": len(raw_variants)}
