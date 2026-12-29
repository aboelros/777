"""
Catalog Grounding Service - AI Commercial Truth Enforcement.
Provides typed, unforgeable product, pricing, and stock facts to the AI orchestrator.
Overrides conflicting RAG content or customer memory.
"""

from decimal import Decimal
from typing import Optional, List, Dict, Any
from uuid import UUID
from datetime import datetime
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.ai.sales_turn import CatalogQuery
from app.domains.ai.tools.catalog_search import catalog_statement
from app.domains.products.models import Product, ProductVariant, InventoryStatus
from app.domains.products.repository_catalog import CatalogRepository
from app.domains.products.service_pricing import PricingService, DiscountRule
from app.domains.products.service_inventory import InventoryService


class CommercialGroundingFact(BaseModel):
    is_grounded: bool
    product_id: Optional[UUID] = None
    product_name: Optional[str] = None
    variant_id: Optional[UUID] = None
    variant_title: Optional[str] = None
    sku: Optional[str] = None
    matched_options: Dict[str, str] = Field(default_factory=dict)
    price: Optional[Decimal] = None
    currency: str = "USD"
    is_discounted: bool = False
    effective_price: Optional[Decimal] = None
    discount_amount: Decimal = Decimal("0.00")
    discount_name: Optional[str] = None
    inventory_status: str = "unknown"
    is_in_stock: bool = False
    available_quantity: Optional[int] = None
    availability_label: str = "Unavailable"
    verification_source: str = "catalog_database_verified"
    verified_at: datetime = Field(default_factory=datetime.utcnow)
    missing_reasons: List[str] = Field(default_factory=list)


class CatalogGroundingService:
    """Binds live database catalog facts to AI conversational responses."""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = CatalogRepository(session)
        self.pricing_service = PricingService()
        self.inventory_service = InventoryService(session)

    async def search(
        self, project_id: UUID, query: CatalogQuery, product_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """One live lookup for the prompt and inventory tool, with no cached stock."""
        if not (product_id or query.terms or query.browse or query.maximum is not None):
            return []
        try:
            target = UUID(str(product_id)) if product_id else None
        except ValueError:
            return []
        rows = (await self.session.execute(catalog_statement(project_id, query, target))).all()
        products = []
        for product, variant, score, exact_sku in rows:
            if rows[0].sku_match and not exact_sku:
                break
            if score < rows[0].relevance and not exact_sku:
                break
            fact = self.fact_for(product, variant)
            status = "unknown"
            if fact.is_in_stock:
                status = "available"
            elif fact.inventory_status == InventoryStatus.OUT_OF_STOCK.value:
                status = "sold_out"
            products.append({
                "product_id": str(fact.product_id),
                "variant_id": str(fact.variant_id) if fact.variant_id else None,
                "name": fact.product_name,
                "variant": fact.variant_title,
                "options": fact.matched_options,
                "sku": fact.sku,
                "price": str(fact.effective_price) if fact.is_grounded else None,
                "currency": fact.currency,
                "availability": status,
                "matches_all_terms": exact_sku or score == len(query.terms),
                "description": (product.description or "")[:200],
                "images": [url for url in (product.images or [])[:2] if isinstance(url, str)],
            })
        return products

    async def ground_product_query(
        self,
        project_id: UUID,
        query: str,
        target_options: Optional[Dict[str, str]] = None,
        discount_rules: Optional[List[DiscountRule]] = None
    ) -> CommercialGroundingFact:
        """
        Executes strict multi-tenant product and variant lookup.
        Evaluates exact price and live inventory, preventing LLM fabrication.
        """
        # 1. Search for matching product within tenant
        products, _ = await self.repo.list_products(project_id, search=query, limit=1)
        if not products:
            return CommercialGroundingFact(
                is_grounded=False,
                missing_reasons=[f"Product matching '{query}' not found in store catalog."]
            )

        product = products[0]
        variant: Optional[ProductVariant] = None
        reasons: List[str] = []

        # 2. Resolve variant if specific options requested (e.g. size/color)
        if target_options:
            variant = await self.repo.resolve_variant(project_id, product.id, target_options)
            if not variant:
                reasons.append(f"Requested options {target_options} not available for '{product.name}'.")

        return self.fact_for(product, variant, discount_rules, reasons)

    def fact_for(
        self, product: Product, variant: Optional[ProductVariant],
        discount_rules: Optional[List[DiscountRule]] = None, reasons: Optional[List[str]] = None,
    ) -> CommercialGroundingFact:
        price_res = self.pricing_service.resolve_price(product, variant, discounts=discount_rules)

        # 4. Ground Inventory
        inv_res = self.inventory_service.assess_availability(product, variant)
        is_verified_in_stock = (
            inv_res.status in [InventoryStatus.IN_STOCK, InventoryStatus.LOW_STOCK]
            and inv_res.is_purchasable
            and not inv_res.is_corrupted
        )

        is_valid_price = price_res.pricing_status == "valid"
        return CommercialGroundingFact(
            is_grounded=is_valid_price,
            product_id=product.id,
            product_name=product.name,
            variant_id=variant.id if variant else None,
            variant_title=variant.title if variant else None,
            sku=variant.sku if variant else product.sku,
            matched_options=variant.options if variant else {},
            price=price_res.regular_price if is_valid_price else None,
            currency=price_res.currency,
            is_discounted=price_res.is_discounted if is_valid_price else False,
            effective_price=price_res.effective_price if is_valid_price else None,
            discount_amount=price_res.discount_amount if is_valid_price else Decimal("0.00"),
            discount_name=price_res.rule_name if is_valid_price else None,
            inventory_status=inv_res.status.value,
            is_in_stock=is_verified_in_stock,
            available_quantity=inv_res.available if (inv_res.is_tracked and not inv_res.is_corrupted) else None,
            availability_label=inv_res.status_label,
            missing_reasons=reasons or []
        )
