"""Order Integrity Service: authoritative DB pricing, atomic inventory, decimal accuracy."""
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Dict, Any, Optional
from uuid import UUID
from datetime import datetime, timezone
import structlog
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.products.models import Product, ProductVariant
from app.domains.products.service_pricing import PricingService
from app.domains.products.service_inventory import InventoryService
from app.domains.products.schemas_catalog import StockDeductionRequest
from app.domains.orders.models import Order

logger = structlog.get_logger(__name__)


class OrderIntegrityService:
    """Verifies commercial accuracy and executes atomic order creation."""

    @classmethod
    async def create_verified_order(
        cls,
        session: AsyncSession,
        project_id: UUID,
        customer_id: UUID,
        raw_items: List[Dict[str, Any]],
        shipping_address: Optional[str] = None,
        customer_name: Optional[str] = None,
        customer_phone: Optional[str] = None,
        customer_email: Optional[str] = None,
        notes: Optional[str] = None,
        idempotency_key: Optional[str] = None
    ) -> Dict[str, Any]:
        """Creates a verified order using authoritative database prices and inventory locks."""
        if not raw_items:
            return {"status": "error", "error": "empty_items", "message": "Cannot create order with no items."}

        # Idempotency check: if order with this key already created, return existing
        if idempotency_key:
            stmt = select(Order).where(
                Order.project_id == project_id,
                Order.external_id == idempotency_key
            )
            existing = (await session.execute(stmt)).scalar_one_or_none()
            if existing:
                return {
                    "status": "success",
                    "order_id": str(existing.id),
                    "external_id": existing.external_id,
                    "total": float(existing.total or 0.0),
                    "currency": existing.currency,
                    "is_duplicate": True,
                    "message": f"Order #{existing.external_id} was already processed."
                }

        pricing_service = PricingService()
        inventory_service = InventoryService(session)

        verified_items = []
        order_currency = None
        total_decimal = Decimal("0.00")

        try:
            for item in raw_items:
                product_ref = item.get("product_id") or item.get("name") or item.get("sku")
                variant_ref = item.get("variant_id") or item.get("variant") or item.get("size") or item.get("color")
                try:
                    qty = int(item.get("quantity", 1))
                    if qty <= 0:
                        qty = 1
                except (ValueError, TypeError):
                    qty = 1

                # 1. Authoritative Product Resolution
                product = await cls._resolve_product(session, project_id, product_ref)
                if not product:
                    return {
                        "status": "error",
                        "error": "product_not_found",
                        "message": f"Product '{product_ref}' could not be verified in the store catalog."
                    }
                prod_name = product.name
                prod_sku = product.sku
                prod_id = product.id

                # 2. Authoritative Variant Resolution (Avoids unawaited lazy loads)
                variant = await cls._resolve_variant(session, product, variant_ref)
                if variant_ref and not variant:
                    return {
                        "status": "error",
                        "error": "variant_not_found",
                        "message": f"Requested variant '{variant_ref}' for '{prod_name}' is unavailable."
                    }
                var_id = variant.id if variant else None
                var_title = variant.title if variant else None
                var_sku = variant.sku if variant else prod_sku

                # 3. Authoritative Decimal Price Resolution (Ignore LLM price)
                price_res = pricing_service.resolve_price(product, variant)
                unit_price = Decimal(str(price_res.effective_price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                item_currency = price_res.currency or product.currency or "USD"

                if order_currency is None:
                    order_currency = item_currency

                # 4. Atomic Inventory Deduction with Database Row Lock
                deduct_req = StockDeductionRequest(
                    product_id=prod_id,
                    variant_id=var_id,
                    quantity=qty,
                    allow_oversell=False
                )
                deduct_res = await inventory_service.execute_atomic_deduction(project_id, deduct_req)
                if not deduct_res.success:
                    err_msg = f"Insufficient stock for '{prod_name}': {deduct_res.message}"
                    await session.rollback()
                    return {
                        "status": "error",
                        "error": "insufficient_stock",
                        "message": err_msg
                    }

                line_total = (unit_price * Decimal(qty)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                total_decimal += line_total

                verified_items.append({
                    "product_id": str(prod_id),
                    "variant_id": str(var_id) if var_id else None,
                    "name": prod_name,
                    "variant_title": var_title,
                    "sku": var_sku,
                    "quantity": qty,
                    "unit_price": float(unit_price),
                    "line_total": float(line_total),
                    "currency": item_currency
                })

            # 5. Persist Order Record
            import random
            order_ext_id = idempotency_key or f"AI-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{random.randint(1000, 9999)}"
            new_order = Order(
                project_id=project_id,
                customer_id=customer_id,
                external_id=order_ext_id,
                provider="ai_agent",
                status="pending",
                customer={
                    "name": customer_name or "Valued Customer",
                    "phone": customer_phone,
                    "email": customer_email,
                    "address": shipping_address
                },
                items=verified_items,
                total=float(total_decimal),
                currency=order_currency or "USD",
                extra_data={"notes": notes, "verified_by": "OrderIntegrityService"},
                order_date=datetime.now(timezone.utc)
            )
            session.add(new_order)
            await session.commit()
            await session.refresh(new_order)

            # Build grounded Arabic confirmation template
            items_lines = "\n".join(
                f"- {it['name']}" + (f" ({it['variant_title']})" if it.get("variant_title") else "") + f" × {it['quantity']} = {it['line_total']} {it['currency']}"
                for it in verified_items
            )
            template = (
                f"✅ تم تأكيد طلبك بنجاح! رقم الطلب: #{order_ext_id}\n"
                f"📦 تفاصيل الطلب:\n{items_lines}\n"
                f"💰 الإجمالي المعتمد: {total_decimal} {order_currency}\n"
                f"الحالة: قيد التجهيز. شكراً لتسوقك معنا!"
            )

            return {
                "status": "success",
                "order_id": str(new_order.id),
                "external_id": order_ext_id,
                "total": float(total_decimal),
                "currency": order_currency or "USD",
                "items": verified_items,
                "message": f"Order #{order_ext_id} created successfully with authoritative pricing.",
                "final_response_template": template
            }

        except Exception as e:
            await session.rollback()
            logger.error("Failed creating verified order", error=str(e))
            return {"status": "error", "error": "creation_failed", "message": f"Order creation failed: {str(e)}"}

    @classmethod
    async def _resolve_product(cls, session: AsyncSession, project_id: UUID, ref: Any) -> Optional[Product]:
        if not ref:
            return None
        # Check UUID
        try:
            val_uuid = UUID(str(ref))
            p_stmt = select(Product).options(selectinload(Product.variants)).where(Product.project_id == project_id, Product.id == val_uuid, Product.is_active == True)
            p = (await session.execute(p_stmt)).scalar_one_or_none()
            if p:
                return p
        except (ValueError, TypeError):
            pass

        # Check SKU or name
        ref_str = str(ref).strip()
        stmt = select(Product).options(selectinload(Product.variants)).where(
            Product.project_id == project_id,
            Product.is_active == True,
            (Product.sku == ref_str) | (Product.name.ilike(f"%{ref_str}%"))
        )
        return (await session.execute(stmt)).scalars().first()

    @classmethod
    async def _resolve_variant(cls, session: AsyncSession, product_or_id: Any, ref: Any) -> Optional[ProductVariant]:
        all_variants = None
        if hasattr(product_or_id, "variants") and isinstance(product_or_id.variants, (list, tuple)):
            all_variants = product_or_id.variants
        elif hasattr(product_or_id, "id"):
            product_id = product_or_id.id
        else:
            product_id = product_or_id

        if all_variants is None:
            try:
                stmt_all = select(ProductVariant).where(ProductVariant.product_id == product_id, ProductVariant.status == "active")
                res = await session.execute(stmt_all)
                scalars = res.scalars()
                all_variants = scalars.all() if hasattr(scalars, "all") else []
            except Exception:
                all_variants = []

        if not all_variants:
            return None
        if not ref:
            return all_variants[0]

        ref_str = str(ref).strip().lower()
        for v in all_variants:
            if str(getattr(v, "id", "")) == ref_str or (getattr(v, "sku", "") and v.sku.lower() == ref_str) or (getattr(v, "title", "") and ref_str in v.title.lower()):
                return v
            opts = getattr(v, "options", None) or {}
            if any(str(val).lower() == ref_str for val in opts.values()):
                return v
        return None
