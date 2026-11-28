"""
Deterministic Pricing Service for Automio Master AI Brain.
Enforces Decimal precision, precedence resolution, and validated discount rules.
Never uses Python float for commercial calculations.
"""

from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, List, Dict, Any
from uuid import UUID
from datetime import datetime
from pydantic import BaseModel, Field

from app.domains.products.models import Product, ProductVariant
from app.domains.products.schemas_catalog import PriceResolutionSchema


class DiscountRule(BaseModel):
    name: str
    discount_type: str = Field(..., pattern="^(percentage|fixed)$")
    value: Decimal = Field(..., ge=Decimal("0.00"))
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    is_active: bool = True
    target_product_ids: Optional[List[UUID]] = None
    target_variant_ids: Optional[List[UUID]] = None


class PricingService:
    """Calculates authoritative commercial prices with Decimal accuracy."""

    TWO_PLACES = Decimal("0.01")

    @classmethod
    def round_currency(cls, amount: Decimal) -> Decimal:
        """Round strictly to 2 decimal places using standard ROUND_HALF_UP."""
        return amount.quantize(cls.TWO_PLACES, rounding=ROUND_HALF_UP)

    def resolve_price(
        self,
        product: Product,
        variant: Optional[ProductVariant] = None,
        discounts: Optional[List[DiscountRule]] = None,
        as_of: Optional[datetime] = None
    ) -> PriceResolutionSchema:
        """
        Resolves authoritative price following strict commercial precedence:
        1. Variant-specific price override (if valid Decimal > 0)
        2. Product base price (if valid Decimal > 0)
        3. Applicable active discount rule (non-stacking by default)
        """
        now = as_of or datetime.utcnow()

        # Step 1 & 2: Determine base regular price
        raw_price: Optional[Decimal] = None
        target_currency = product.currency or "USD"

        if variant and variant.price is not None:
            raw_price = Decimal(str(variant.price))
            target_currency = variant.currency or target_currency
        elif product.price is not None:
            raw_price = Decimal(str(product.price))

        if raw_price is None or raw_price <= Decimal("0.00"):
            return PriceResolutionSchema(
                product_id=product.id,
                variant_id=variant.id if variant else None,
                sku=variant.sku if variant else product.sku,
                regular_price=Decimal("0.00"),
                effective_price=Decimal("0.00"),
                currency=target_currency,
                is_discounted=False,
                pricing_status="unavailable"
            )

        regular_price = self.round_currency(raw_price)
        effective_price = regular_price
        applied_rule: Optional[DiscountRule] = None
        discount_amount = Decimal("0.00")
        discount_percentage = Decimal("0.00")

        # Step 3: Evaluate discounts if provided
        if discounts:
            for rule in discounts:
                if not self._is_discount_applicable(rule, product, variant, now):
                    continue

                if rule.discount_type == "percentage":
                    if rule.value > Decimal("100.00") or rule.value < Decimal("0.00"):
                        continue  # Reject invalid percentages
                    pct = rule.value / Decimal("100.00")
                    calc_discount = self.round_currency(regular_price * pct)
                    discount_amount = calc_discount
                    discount_percentage = rule.value
                    effective_price = max(Decimal("0.00"), regular_price - calc_discount)
                    applied_rule = rule
                    break  # Single best/first applicable discount, no stacking

                elif rule.discount_type == "fixed":
                    if rule.value < Decimal("0.00"):
                        continue
                    calc_discount = self.round_currency(rule.value)
                    discount_amount = min(regular_price, calc_discount)
                    discount_percentage = self.round_currency((discount_amount / regular_price) * Decimal("100.00"))
                    effective_price = max(Decimal("0.00"), regular_price - calc_discount)
                    applied_rule = rule
                    break

        return PriceResolutionSchema(
            product_id=product.id,
            variant_id=variant.id if variant else None,
            sku=variant.sku if variant else product.sku,
            regular_price=regular_price,
            effective_price=effective_price,
            currency=target_currency,
            is_discounted=applied_rule is not None and discount_amount > Decimal("0.00"),
            discount_amount=discount_amount,
            discount_percentage=discount_percentage,
            rule_name=applied_rule.name if applied_rule else None,
            pricing_status="valid"
        )

    def _is_discount_applicable(
        self,
        rule: DiscountRule,
        product: Product,
        variant: Optional[ProductVariant],
        now: datetime
    ) -> bool:
        """Validates that a discount is active, non-expired, and scoped to the product/variant."""
        if not rule.is_active:
            return False
        if rule.start_date and now < rule.start_date:
            return False
        if rule.end_date and now > rule.end_date:
            return False
        if rule.target_product_ids and product.id not in rule.target_product_ids:
            return False
        if rule.target_variant_ids and (not variant or variant.id not in rule.target_variant_ids):
            return False
        return True
