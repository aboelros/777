from datetime import datetime
from uuid import uuid4
from decimal import Decimal
from typing import Optional, List, Dict, Any
from sqlalchemy import (
    Column, String, Text, Integer, Float, Boolean, DateTime,
    ForeignKey, Index, Numeric
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from app.core.database import Base
import enum


class ProductStatus(str, enum.Enum):
    ACTIVE = "active"
    DRAFT = "draft"
    ARCHIVED = "archived"
    UNAVAILABLE = "unavailable"


class InventoryStatus(str, enum.Enum):
    IN_STOCK = "in_stock"
    LOW_STOCK = "low_stock"
    OUT_OF_STOCK = "out_of_stock"
    UNTRACKED = "untracked"
    UNKNOWN = "unknown"


class ProductImage(Base):
    __tablename__ = "product_images"

    key = Column(String(500), primary_key=True)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=True)
    data = Column(LargeBinary := __import__('sqlalchemy').LargeBinary, nullable=False)
    content_type = Column(String(100), nullable=False)
    size = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    def __repr__(self):
        return f"<ProductImage {self.key}>"


class Product(Base):
    """Authoritative commercial product entity with precision pricing and tenant scoping."""
    __tablename__ = "products"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)

    # Core identification
    name = Column(String(255), nullable=False)
    description = Column(Text)
    sku = Column(String(100))
    brand = Column(String(100), nullable=True)
    product_type = Column(String(100), nullable=True)
    category = Column(String(100))
    status = Column(String(50), default="active", nullable=False)

    # Pricing (Authoritative Precision Numeric(10,2) storage)
    price = Column(Numeric(10, 2), nullable=True)
    compare_at_price = Column(Numeric(10, 2), nullable=True)
    currency = Column(String(3), default="USD", nullable=False)
    external_id = Column(String(255), nullable=True)

    # Inventory & availability
    stock_quantity = Column(Integer, default=0, nullable=False)
    reserved_quantity = Column(Integer, default=0, nullable=False)
    inventory_tracking = Column(Boolean, default=True, nullable=False)
    in_stock = Column(Boolean, default=True, nullable=False)
    reorder_point = Column(Integer, default=0)
    safety_stock = Column(Integer, default=0)

    # Storage & Logistics
    storage_locations = Column(JSONB, default=[])
    storage_notes = Column(Text)
    storage_attachments = Column(JSONB, default=[])

    # Media & Metadata
    images = Column(JSONB, default=[])
    tags = Column(JSONB, default=[])
    specifications = Column(JSONB, default={})
    faq = Column(JSONB, default=[])
    keywords = Column(JSONB, default=[])
    extra_data = Column(JSONB, default={})
    is_active = Column(Boolean, default=True, nullable=False)

    deleted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    project = relationship("Project", backref="products")
    variants = relationship("ProductVariant", back_populates="product", cascade="all, delete-orphan")

    __table_args__ = (
        Index("idx_product_project", "project_id"),
        Index("idx_product_sku", "sku"),
        Index("idx_product_name", "name"),
        Index("idx_product_status", "status"),
        Index("idx_product_deleted", "deleted_at"),
        Index("idx_product_external_id_project", "project_id", "external_id"),
    )

    @property
    def decimal_price(self) -> Optional[Decimal]:
        if self.price is None:
            return None
        return self.price if isinstance(self.price, Decimal) else Decimal(str(self.price))

    @property
    def float_price(self) -> Optional[float]:
        return float(self.price) if self.price is not None else None

    @property
    def available_quantity(self) -> int:
        return max(0, (self.stock_quantity or 0) - (self.reserved_quantity or 0))


class ProductVariant(Base):
    """First-class purchasable SKU variant with option combinations and inventory."""
    __tablename__ = "product_variants"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)

    title = Column(String(255), nullable=False)
    sku = Column(String(100), nullable=False)
    price = Column(Numeric(10, 2), nullable=True)
    compare_at_price = Column(Numeric(10, 2), nullable=True)
    currency = Column(String(3), default="USD", nullable=False)

    stock_quantity = Column(Integer, default=0, nullable=False)
    reserved_quantity = Column(Integer, default=0, nullable=False)
    inventory_tracking = Column(Boolean, default=True, nullable=False)
    in_stock = Column(Boolean, default=True, nullable=False)

    options = Column(JSONB, default={}, nullable=False)  # {"size": "L", "color": "black"}
    status = Column(String(50), default="active", nullable=False)
    external_id = Column(String(255), nullable=True)

    deleted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    product = relationship("Product", back_populates="variants")
    project = relationship("Project")

    __table_args__ = (
        Index("idx_variant_product", "product_id"),
        Index("idx_variant_project", "project_id"),
        Index("idx_variant_sku_project", "project_id", "sku", unique=True),
        Index("idx_variant_external_id", "external_id"),
    )

    @property
    def available_quantity(self) -> int:
        return max(0, (self.stock_quantity or 0) - (self.reserved_quantity or 0))


class ShopifyWebhookDelivery(Base):
    """Durable log of inbound Shopify webhook deliveries for atomic deduplication."""
    __tablename__ = "shopify_webhook_deliveries"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    delivery_id = Column(String(255), nullable=False)
    topic = Column(String(100), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("uq_shopify_webhook_project_delivery", "project_id", "delivery_id", unique=True),
    )
