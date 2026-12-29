"""Read a small, ranked set of active product/variant pairs in one tenant-scoped query."""

from uuid import UUID

from sqlalchemy import ARRAY, Text, String, and_, case, cast, func, literal, select

from app.domains.ai.sales_turn import CatalogQuery, term_aliases
from app.domains.products.models import Product, ProductVariant


def _normalize(column):
    # Keep the spelling and numeral folds in sync with normalize_arabic.
    return func.translate(func.lower(column), "إأآٱةى٠١٢٣٤٥٦٧٨٩ـًٌٍَُِّْٰ", "ااااهي0123456789")


def catalog_statement(project_id: UUID, query: CatalogQuery, product_id: UUID | None = None):
    p, v = Product, ProductVariant
    filters = [
        p.project_id == project_id,
        p.deleted_at.is_(None),
        p.is_active.is_(True),
        p.status == "active",
    ]
    if product_id:
        filters.append(p.id == product_id)
    price = func.coalesce(v.price, p.price)
    if query.maximum is not None:
        filters.extend([price > 0, price < query.maximum if query.exclusive else price <= query.maximum])
        if query.currency:
            currency = case((v.price.is_not(None), v.currency), else_=p.currency)
            filters.append(func.upper(currency) == query.currency)

    score, sku_match = literal(0), literal(False)
    if query.terms:
        # Match whole words so a size "S" cannot match every title containing an s.
        fields = _normalize(
            func.concat_ws(
                " ",
                p.name,
                p.sku,
                p.brand,
                p.category,
                cast(p.keywords, String),
                v.title,
                v.sku,
                cast(v.options, String),
            )
        )
        words = func.regexp_split_to_array(fields, "[^[:alnum:]ء-ي]+")
        for term in query.terms:
            aliases = term_aliases(term)
            choices = list(aliases) + ["ال" + w for w in aliases if "ء" <= w[0] <= "ي"]
            score = score + case((words.op("&&")(cast(choices, ARRAY(Text))), 1), else_=0)
        key = "".join(query.terms)
        sku_match = (func.regexp_replace(_normalize(p.sku), "[-_ ]", "", "g") == key) | (
            func.regexp_replace(_normalize(v.sku), "[-_ ]", "", "g") == key
        )
        sku_match = func.coalesce(sku_match, False)
        if not product_id:
            filters.append((score > 0) | sku_match)

    tracking = func.coalesce(v.inventory_tracking, p.inventory_tracking)
    available = func.coalesce(v.stock_quantity, p.stock_quantity) > func.coalesce(
        v.reserved_quantity, p.reserved_quantity
    )
    in_stock = (tracking & available).desc()
    # Don't let twelve sizes of the first product crowd out other recommendations.
    variety = func.row_number().over(partition_by=p.id, order_by=(in_stock, v.id))
    return (
        select(p, v, score.label("relevance"), sku_match.label("sku_match"))
        .outerjoin(
            v, and_(v.product_id == p.id, v.project_id == project_id, v.deleted_at.is_(None), v.status == "active")
        )
        .where(*filters)
        .order_by(sku_match.desc(), score.desc(), in_stock, variety, p.created_at.desc(), p.id, v.id)
        .limit(12)
        .execution_options(populate_existing=True)
    )
