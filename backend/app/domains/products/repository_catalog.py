"""
Catalog Repository - Multi-tenant, variant-aware database access layer.
Provides atomic stock mutations and option-based variant resolution.
"""

from typing import Optional, List, Dict, Any, Tuple
from uuid import UUID
from datetime import datetime
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, and_, or_, func
from sqlalchemy.orm import selectinload

from app.domains.products.models import (
    Product, ProductVariant, ProductStatus, InventoryStatus, ShopifyWebhookDelivery
)
from app.domains.products.schemas_catalog import ProductCatalogCreate, VariantCreateSchema


class CatalogRepository:
    """Multi-tenant data access for Products, Variants, and Atomic Inventory."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_product(self, project_id: UUID, product_id: UUID, include_deleted: bool = False) -> Optional[Product]:
        """Fetch product scoped strictly to tenant project_id with variants loaded."""
        stmt = (
            select(Product)
            .options(selectinload(Product.variants))
            .where(Product.id == product_id, Product.project_id == project_id)
        )
        if not include_deleted:
            stmt = stmt.where(Product.deleted_at.is_(None))

        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def list_products(
        self,
        project_id: UUID,
        category: Optional[str] = None,
        search: Optional[str] = None,
        in_stock_only: bool = False,
        limit: int = 50,
        offset: int = 0
    ) -> Tuple[List[Product], int]:
        """List active non-deleted products with filtering and total count."""
        base_filters = [
            Product.project_id == project_id,
            Product.deleted_at.is_(None),
            Product.status == ProductStatus.ACTIVE.value
        ]
        if category:
            base_filters.append(Product.category == category)
        if in_stock_only:
            base_filters.append(Product.in_stock.is_(True))
        if search:
            s = f"%{search}%"
            base_filters.append(or_(Product.name.ilike(s), Product.sku.ilike(s), Product.description.ilike(s)))

        count_stmt = select(func.count(Product.id)).where(and_(*base_filters))
        total = (await self.session.execute(count_stmt)).scalar() or 0

        query_stmt = (
            select(Product)
            .options(selectinload(Product.variants))
            .where(and_(*base_filters))
            .order_by(Product.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
        products = list((await self.session.execute(query_stmt)).scalars().all())
        return products, total

    async def create_product(self, project_id: UUID, data: ProductCatalogCreate) -> Product:
        """Create a new product and its initial child variants in a single transaction."""
        product = Product(
            project_id=project_id,
            name=data.name,
            description=data.description,
            sku=data.sku,
            brand=data.brand,
            product_type=data.product_type,
            category=data.category,
            status=data.status,
            price=data.price,
            compare_at_price=data.compare_at_price,
            currency=data.currency,
            stock_quantity=data.stock_quantity,
            inventory_tracking=data.inventory_tracking,
            in_stock=data.in_stock and data.stock_quantity > 0,
            images=data.images,
            tags=data.tags,
            specifications=data.specifications,
            keywords=data.keywords
        )
        self.session.add(product)
        await self.session.flush()

        for v_data in data.variants:
            variant = ProductVariant(
                product_id=product.id,
                project_id=project_id,
                title=v_data.title,
                sku=v_data.sku,
                price=v_data.price,
                compare_at_price=v_data.compare_at_price,
                currency=v_data.currency,
                stock_quantity=v_data.stock_quantity,
                inventory_tracking=v_data.inventory_tracking,
                in_stock=v_data.in_stock and v_data.stock_quantity > 0,
                options=v_data.options,
                status=v_data.status,
                external_id=v_data.external_id
            )
            self.session.add(variant)

        await self.session.flush()
        return await self.get_product(project_id, product.id)

    async def resolve_variant(self, project_id: UUID, product_id: UUID, options: Dict[str, str]) -> Optional[ProductVariant]:
        """Resolve a variant matching option attributes (e.g. size, color)."""
        stmt = (
            select(ProductVariant)
            .where(
                ProductVariant.project_id == project_id,
                ProductVariant.product_id == product_id,
                ProductVariant.deleted_at.is_(None)
            )
        )
        variants = list((await self.session.execute(stmt)).scalars().all())
        normalized_target = {k.lower().strip(): v.lower().strip() for k, v in options.items()}
        for v in variants:
            v_opts = {k.lower().strip(): str(val).lower().strip() for k, val in (v.options or {}).items()}
            if all(v_opts.get(k) == target_val for k, target_val in normalized_target.items()):
                return v
        return None

    async def atomic_deduct(
        self,
        project_id: UUID,
        product_id: UUID,
        variant_id: Optional[UUID],
        qty: int,
        allow_untracked: bool = False
    ) -> Tuple[bool, int, str]:
        """Atomic stock deduction enforcing: stock_quantity - reserved_quantity >= qty."""
        if qty <= 0:
            return False, 0, "Invalid quantity: requested quantity must be positive"

        model = ProductVariant if variant_id else Product
        target_id = variant_id or product_id
        filters = [model.id == target_id, model.project_id == project_id, model.deleted_at.is_(None)]
        if variant_id:
            filters.append(ProductVariant.product_id == product_id)

        target = (await self.session.execute(select(model).where(and_(*filters)))).scalar_one_or_none()
        if not target:
            return False, 0, f"{model.__name__} not found in catalog"

        if not target.inventory_tracking:
            if not allow_untracked:
                return False, target.stock_quantity, "Inventory tracking is disabled - stock cannot be verified"
            return True, target.stock_quantity, "Untracked item processed without stock deduction"

        on_hand = target.stock_quantity or 0
        reserved = target.reserved_quantity or 0
        if reserved > on_hand:
            return False, on_hand, "Inventory corrupted: reserved exceeds on-hand stock"

        avail = on_hand - reserved
        if avail < qty:
            return False, avail, f"Insufficient available stock: {avail} available, {qty} requested"

        stmt = (
            update(model)
            .where(
                and_(*filters),
                model.stock_quantity >= (func.coalesce(model.reserved_quantity, 0) + qty)
            )
            .values(
                stock_quantity=model.stock_quantity - qty,
                in_stock=(model.stock_quantity - qty) > 0
            )
            .returning(model.stock_quantity)
        )
        rem = (await self.session.execute(stmt)).scalar()
        if rem is not None:
            return True, rem, f"Stock successfully deducted from {model.__name__}"
        return False, 0, "Insufficient available inventory (reservation protected)"

    async def soft_delete(self, project_id: UUID, product_id: UUID) -> bool:
        """Soft delete a product and cascade to its variants."""
        now = datetime.utcnow()
        stmt = (
            update(Product)
            .where(Product.id == product_id, Product.project_id == project_id)
            .values(deleted_at=now, is_active=False)
        )
        res = await self.session.execute(stmt)
        if res.rowcount == 0:
            return False

        # Soft delete child variants
        await self.session.execute(
            update(ProductVariant)
            .where(ProductVariant.product_id == product_id, ProductVariant.project_id == project_id)
            .values(deleted_at=now)
        )
        return True

    async def record_delivery_id(self, project_id: UUID, delivery_id: str, topic: Optional[str] = None) -> bool:
        """Record an inbound webhook delivery ID. Returns True if recorded, False if already exists."""
        stmt = select(ShopifyWebhookDelivery).where(
            ShopifyWebhookDelivery.project_id == project_id,
            ShopifyWebhookDelivery.delivery_id == delivery_id
        )
        if (await self.session.execute(stmt)).scalars().first():
            return False
        try:
            self.session.add(ShopifyWebhookDelivery(project_id=project_id, delivery_id=delivery_id, topic=topic))
            await self.session.flush()
            return True
        except Exception:
            return False
