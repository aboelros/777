"""
Inventory Intelligence Service - Multi-tenant stock resolution and concurrency safety.
Authoritative calculation for on-hand, reserved, and available quantities.
"""

from typing import Optional, Dict, Any, Tuple
from uuid import UUID
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.products.models import Product, ProductVariant, InventoryStatus
from app.domains.products.repository_catalog import CatalogRepository
from app.domains.products.schemas_catalog import StockDeductionRequest, StockDeductionResult


class InventoryAvailability(BaseModel):
    product_id: Optional[UUID] = None
    variant_id: Optional[UUID] = None
    sku: Optional[str] = None
    on_hand: int
    reserved: int
    available: int
    is_tracked: bool
    status: InventoryStatus
    status_label: str  # Human/AI readable e.g., "In Stock", "Low Stock (2 left)", "Out of Stock"
    is_purchasable: bool
    is_corrupted: bool = False


class InventoryService:
    """Provides validated inventory status and executes atomic stock mutations."""

    LOW_STOCK_THRESHOLD = 5

    def __init__(self, session: AsyncSession):
        self.repo = CatalogRepository(session)

    def assess_availability(
        self,
        product: Product,
        variant: Optional[ProductVariant] = None,
        allow_untracked_purchases: bool = False
    ) -> InventoryAvailability:
        """
        Calculates authoritative available stock:
        available_quantity = on_hand_quantity - reserved_quantity
        Categorizes into verified status enum with explicit untracked and corruption handling.
        """
        target = variant if variant is not None else product
        is_tracked = getattr(target, "inventory_tracking", True)
        on_hand = getattr(target, "stock_quantity", 0) or 0
        reserved = getattr(target, "reserved_quantity", 0) or 0

        # Inconsistency detection: reserved quantity cannot exceed on-hand stock
        if reserved > on_hand:
            return InventoryAvailability(
                product_id=product.id,
                variant_id=variant.id if variant else None,
                sku=target.sku,
                on_hand=on_hand,
                reserved=reserved,
                available=0,
                is_tracked=is_tracked,
                status=InventoryStatus.UNKNOWN,
                status_label="Inventory Error: Reserved quantity exceeds on-hand stock",
                is_purchasable=False,
                is_corrupted=True
            )

        if not is_tracked:
            return InventoryAvailability(
                product_id=product.id,
                variant_id=variant.id if variant else None,
                sku=target.sku,
                on_hand=on_hand,
                reserved=reserved,
                available=0,
                is_tracked=False,
                status=InventoryStatus.UNTRACKED,
                status_label="Inventory untracked (availability unverified)",
                is_purchasable=allow_untracked_purchases,
                is_corrupted=False
            )

        available = on_hand - reserved

        if available <= 0:
            return InventoryAvailability(
                product_id=product.id,
                variant_id=variant.id if variant else None,
                sku=target.sku,
                on_hand=on_hand,
                reserved=reserved,
                available=0,
                is_tracked=True,
                status=InventoryStatus.OUT_OF_STOCK,
                status_label="Out of Stock",
                is_purchasable=False,
                is_corrupted=False
            )
        elif available <= self.LOW_STOCK_THRESHOLD:
            return InventoryAvailability(
                product_id=product.id,
                variant_id=variant.id if variant else None,
                sku=target.sku,
                on_hand=on_hand,
                reserved=reserved,
                available=available,
                is_tracked=True,
                status=InventoryStatus.LOW_STOCK,
                status_label=f"Low Stock ({available} remaining)",
                is_purchasable=True,
                is_corrupted=False
            )
        else:
            return InventoryAvailability(
                product_id=product.id,
                variant_id=variant.id if variant else None,
                sku=target.sku,
                on_hand=on_hand,
                reserved=reserved,
                available=available,
                is_tracked=True,
                status=InventoryStatus.IN_STOCK,
                status_label="In Stock",
                is_purchasable=True,
                is_corrupted=False
            )

    async def execute_atomic_deduction(
        self,
        project_id: UUID,
        request: StockDeductionRequest
    ) -> StockDeductionResult:
        """Executes race-condition safe inventory deduction at database engine level."""
        success, remaining, msg = await self.repo.atomic_deduct(
            project_id=project_id,
            product_id=request.product_id,
            variant_id=request.variant_id,
            qty=request.quantity,
            allow_untracked=request.allow_oversell
        )
        return StockDeductionResult(
            success=success,
            product_id=request.product_id,
            variant_id=request.variant_id,
            requested_quantity=request.quantity,
            remaining_stock=remaining,
            status="success" if success else "failed",
            message=msg
        )
