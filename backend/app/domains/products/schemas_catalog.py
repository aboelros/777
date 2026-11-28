"""
Strict Pydantic V2 schemas for Product Catalog Intelligence.
Enforces Decimal precision, variant structures, and inventory states.
"""

from decimal import Decimal
from typing import List, Optional, Dict, Any
from uuid import UUID
from datetime import datetime
from pydantic import BaseModel, Field, field_validator


class VariantCreateSchema(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    sku: str = Field(..., min_length=1, max_length=100)
    price: Optional[Decimal] = Field(None, ge=Decimal("0.00"))
    compare_at_price: Optional[Decimal] = Field(None, ge=Decimal("0.00"))
    currency: str = Field("USD", min_length=3, max_length=3)
    stock_quantity: int = Field(default=0, ge=0)
    inventory_tracking: bool = True
    in_stock: bool = True
    options: Dict[str, str] = Field(default_factory=dict)
    status: str = "active"
    external_id: Optional[str] = None


class VariantResponseSchema(BaseModel):
    id: UUID
    product_id: UUID
    project_id: UUID
    title: str
    sku: str
    price: Optional[Decimal]
    compare_at_price: Optional[Decimal]
    currency: str
    stock_quantity: int
    reserved_quantity: int
    available_quantity: int
    inventory_tracking: bool
    in_stock: bool
    options: Dict[str, str]
    status: str
    external_id: Optional[str]

    model_config = {"from_attributes": True}


class ProductCatalogCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    sku: Optional[str] = Field(None, max_length=100)
    brand: Optional[str] = Field(None, max_length=100)
    product_type: Optional[str] = Field(None, max_length=100)
    category: Optional[str] = Field(None, max_length=100)
    price: Optional[Decimal] = Field(None, ge=Decimal("0.00"))
    compare_at_price: Optional[Decimal] = Field(None, ge=Decimal("0.00"))
    currency: str = Field("USD", min_length=3, max_length=3)
    stock_quantity: int = Field(default=0, ge=0)
    inventory_tracking: bool = True
    in_stock: bool = True
    status: str = "active"
    images: List[Dict[str, Any]] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    specifications: Dict[str, Any] = Field(default_factory=dict)
    keywords: List[str] = Field(default_factory=list)
    variants: List[VariantCreateSchema] = Field(default_factory=list)

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, v: str) -> str:
        return v.upper().strip()


class ProductCatalogResponse(BaseModel):
    id: UUID
    project_id: UUID
    name: str
    description: Optional[str]
    sku: Optional[str]
    brand: Optional[str]
    product_type: Optional[str]
    category: Optional[str]
    status: str
    price: Optional[Decimal]
    compare_at_price: Optional[Decimal]
    currency: str
    stock_quantity: int
    reserved_quantity: int
    available_quantity: int
    inventory_tracking: bool
    in_stock: bool
    images: List[Dict[str, Any]]
    tags: List[str]
    specifications: Dict[str, Any]
    variants: List[VariantResponseSchema] = Field(default_factory=list)
    created_at: datetime
    updated_at: Optional[datetime]

    model_config = {"from_attributes": True}


class PriceResolutionSchema(BaseModel):
    product_id: UUID
    variant_id: Optional[UUID] = None
    sku: Optional[str] = None
    regular_price: Decimal
    effective_price: Decimal
    currency: str
    is_discounted: bool
    discount_amount: Decimal = Decimal("0.00")
    discount_percentage: Decimal = Decimal("0.00")
    rule_name: Optional[str] = None
    pricing_status: str = "valid"


class StockDeductionRequest(BaseModel):
    product_id: UUID
    variant_id: Optional[UUID] = None
    quantity: int = Field(..., gt=0)
    allow_oversell: bool = False


class StockDeductionResult(BaseModel):
    success: bool
    product_id: UUID
    variant_id: Optional[UUID] = None
    requested_quantity: int
    remaining_stock: int
    status: str
    message: str
