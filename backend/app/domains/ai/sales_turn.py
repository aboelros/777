"""Bounded, per-message sales context shared by both live providers."""

import re
from dataclasses import dataclass, replace
from decimal import Decimal

from app.domains.ai.rag.arabic_normalizer import normalize_arabic


_BROWSE = {
    "all",
    "menu",
    "catalog",
    "catalogue",
    "products",
    "list",
    "inventory",
    "show catalog",
    "show me everything",
    "price list",
    "what do you have",
    "القائمه",
    "المنيو",
    "المنتجات",
    "منتجاتكم",
    "الكتالوج",
    "كل المنتجات",
    "عندكم ايه",
    "ايه المتاح",
    "بتبيعوا ايه",
    "وريني المنتجات",
    "الاسعار",
}
_QUOTE = set(
    "price cost much available stock بكام كام سعر سعره سعرها تمنه تمنها متاح متاحه موجود موجوده عندكم".split()
)
_FILLER = set(
    """
    what whats is are it its this that do does you have how the a an for of in and about
    show me please can i want need any size color colour products product
    عايز عايزه عاوز عاوزه ممكن لو سمحت من فضلك عندك عندكو فيه في ايه ده دي دا
    طيب طب انا هو هي ولا و منه منها مقاس لون وريني اشوف حاجه منتجات يا فندم
""".split()
)
_SIZES = set("xxs xs s m l xl xxl xxxl".split())
_COLORS = [
    ("black", "اسود", "سودا", "سوداء"),
    ("white", "ابيض", "بيضا", "بيضاء"),
    ("red", "احمر", "حمرا", "حمراء"),
    ("blue", "ازرق", "زرقا", "زرقاء"),
    ("green", "اخضر", "خضرا", "خضراء"),
    ("pink", "بينك", "وردي"),
]
_ALIASES = {
    term: group
    for group in _COLORS
    + [
        ("hoodie", "هودي"),
        ("jacket", "جاكيت"),
        ("shoes", "حذاء", "جزمه", "شوز"),
    ]
    for term in group
}
_BUDGET = re.compile(
    r"\b(under|less than|up to|max(?:imum)?|budget(?: of)?|اقل من|تحت|لحد|في حدود|ميزانيتي|بحد اقصي)"
    r"\s*(\$)?\s*(\d{1,9}(?:[.٫]\d{1,2})?)(?![\d.,٬])\s*(جنيه|دولار|egp|usd|aed|sar)?\b"
)
_POLICY = set(
    "shipping delivery return refund warranty exchange order tracking شحن توصيل استبدال استرجاع ضمان اوردر طلب دليفري".split()
)
_CHITCHAT = {"hi", "hey", "hello", "اهلا", "مرحبا", "سلام", "thanks", "شكرا", "تمام", "ok"}


def term_aliases(word: str) -> tuple[str, ...]:
    return _ALIASES.get(word, (word,))


def _terms(text: str) -> list[str]:
    words = re.findall(r"[^\W_]+", text)
    return [re.sub(r"^(?:وال|بال|ال)(?=[ء-ي]{3})", "", w) for w in words]


def reply_language(message: str, history: list[dict]) -> str:
    """Keep the customer's language across replies like 'XL', SKUs and emoji."""
    for line in [message, *(m["content"] for m in reversed(history) if m["role"] == "user")]:
        text = normalize_arabic(line)
        if re.search("[ء-ي]", text):
            return "Arabic"
        words = set(re.findall("[a-z]+", re.sub(r"\b[\w-]*\d[\w-]*\b", "", text)))
        if words - _SIZES:
            return "English"
    return "English"


def confirms_order(message: str, history: list[dict]) -> bool:
    """A fresh, explicit confirmation following an order summary, never a generic yes."""
    if not history or history[-1]["role"] != "assistant":
        return False
    previous = normalize_arabic(history[-1]["content"])
    if not re.search(r"\b(?:confirm|تاكيد|اكد)\b", previous):
        return False
    answer = normalize_arabic(message).strip(" .!،")
    return bool(
        re.fullmatch(
            r"(?:(?:yes|تمام|ايوه)[،, ]+)?(?:confirm(?: (?:the |my )?order)?|place (?:the |my )?order|"
            r"(?:اكد|تاكيد|نفذ)(?: (?:الطلب|الاوردر))?)",
            answer,
        )
    )


def order_reply(result: dict, language: str) -> str:
    """The order service, never a generated completion, determines the outcome."""
    ar = language == "Arabic"
    if result.get("status") == "success" and result.get("external_id"):
        reference = result["external_id"]
        total = f"{result['total']:.2f} {result['currency']}"
        return (
            f"استلمنا طلبك رقم {reference} بإجمالي {total}."
            if ar
            else f"We received order {reference} for {total}."
        )
    return (
        "مش قادر أأكد الطلب. ممكن نراجع الاختيار والكمية وبيانات التوصيل؟"
        if ar
        else "I can’t confirm the order. Could we check the item, quantity and delivery details?"
    )


def matches_summary(summary: str, items: list[dict], products: list[dict]) -> bool:
    """Bind each requested line to the customer's displayed SKU, quantity and live unit price."""
    lines = [normalize_arabic(line) for line in summary.splitlines() if "×" in line]
    if not lines or len(lines) != len(items):
        return False
    for item in items:
        matches = [
            p
            for p in products
            if p["product_id"] == item.get("product_id") and p["variant_id"] == item.get("variant_id")
        ]
        if len(matches) != 1 or not matches[0]["price"]:
            return False
        p = matches[0]
        qty = item.get("quantity")
        if type(qty) not in (int, float) or not 1 <= qty <= 2_147_483_647 or int(qty) != qty:
            return False
        key = normalize_arabic(p["sku"] or p["name"])
        line = next(
            (line for line in lines if re.search(rf"(?<![\w-]){re.escape(key)}\s*×\s*{int(qty)}(?![\d.])", line)),
            None,
        )
        if not line or not _MONEY.search(line) or not verified_prices(line, [p]):
            return False
        lines.remove(line)
    return not lines


@dataclass(frozen=True)
class CatalogQuery:
    terms: tuple[str, ...] = ()
    browse: bool = False
    quote: bool = False
    maximum: Decimal | None = None
    exclusive: bool = False
    currency: str | None = None
    policy: bool = False

    def within_budget(self, product: dict) -> bool:
        if self.maximum is None:
            return True
        if not product["price"] or (self.currency and product["currency"].upper() != self.currency):
            return False
        price = Decimal(product["price"])
        return price < self.maximum if self.exclusive else price <= self.maximum

    @classmethod
    def parse(cls, message: str) -> "CatalogQuery":
        text = normalize_arabic(message[:512]).strip(" ?؟!.،")
        if text in _CHITCHAT:
            return cls()
        if text.replace("_", " ") in _BROWSE:
            return cls(browse=True)
        budget = _BUDGET.search(text)
        maximum = currency = None
        exclusive = False
        if budget:
            kind, dollar, amount, unit = budget.groups()
            maximum = Decimal(amount.replace("٫", "."))
            exclusive = kind in {"under", "less than", "اقل من", "تحت"}
            currency = "USD" if dollar else {"جنيه": "EGP", "دولار": "USD"}.get(unit, unit and unit.upper())
            text = text[: budget.start()] + " " + text[budget.end() :]
        words = _terms(text)
        policy = bool(_POLICY.intersection(words))
        quote = bool(_QUOTE.intersection(words)) and not policy
        codes = re.findall(r"\b[a-z0-9]+(?:[-_][a-z0-9]+)+\b", text)
        protected = {word for code in codes for word in _terms(code)}
        ignored = _FILLER | _QUOTE
        terms = tuple(dict.fromkeys(w for w in words if w in protected or w not in ignored))[:8]
        return cls(
            terms=terms, quote=quote, maximum=maximum, exclusive=exclusive, currency=currency, policy=policy
        )

    @classmethod
    def for_turn(cls, message: str, history: list[dict]) -> "CatalogQuery":
        """Only carry the subject into elliptical questions, never a new product."""
        current = cls.parse(message)
        if current.browse or current.policy:
            return current

        def option(w):
            if w in _SIZES or (w.isdigit() and len(w) <= 2):
                return "size"
            if term_aliases(w) in _COLORS:
                return "color"
            return None

        if not (current.quote or current.terms or current.maximum is not None):
            return current
        selected = {option(w) for w in current.terms}
        carried = current
        for msg in reversed(history):
            if msg["role"] != "user":
                continue
            prev = cls.parse(msg["content"])
            if prev.browse or prev.policy:
                break
            if carried.maximum is None and prev.maximum is not None and (None not in selected or not prev.terms):
                carried = replace(carried, maximum=prev.maximum, exclusive=prev.exclusive, currency=prev.currency)
            if None in selected:
                break
            if not prev.terms:
                continue
            extra = tuple(w for w in prev.terms if option(w) not in selected)
            carried = replace(carried, terms=(extra + carried.terms)[:8])
            if any(option(w) is None for w in extra):
                break
            selected.update(map(option, extra))
        return carried


def catalog_reply(query: CatalogQuery, products: list[dict], language: str) -> str | None:
    """Render simple lookups directly from facts. Leave advice and compound requests to the model."""
    ar = language == "Arabic"
    if not query.browse and not query.quote:
        return None
    if query.quote and not query.terms and query.maximum is None:
        return (
            "تقصد أنهي منتج؟ ابعتلي اسمه أو الكود."
            if ar
            else "Which product do you mean? A name or SKU is enough."
        )
    if not products:
        if query.browse:
            return (
                "مش قادر أأكد المنتجات المتاحة دلوقتي. بتدور على إيه؟"
                if ar
                else "I can’t verify the catalogue right now. What are you looking for?"
            )
        return None
    if not products[0]["matches_all_terms"]:
        return None

    def label(p):
        return p["name"] + (f" ({p['variant']})" if p["variant"] else "")

    if not query.browse and len(products) > 1 and query.maximum is None:
        names = ("، " if ar else ", ").join(label(p) for p in products[:3])
        return f"تقصد أنهي اختيار من دول؟ {names}" if ar else f"Which one do you mean? {names}"
    status = {
        "available": "متاح" if ar else "available",
        "sold_out": "خلص حاليًا" if ar else "out of stock",
        "unknown": "التوفر محتاج تأكيد" if ar else "availability unconfirmed",
    }
    lines = []
    for p in products[:5]:
        price = (
            f"{p['price']} {p['currency']}" if p["price"] else ("السعر محتاج تأكيد" if ar else "price unconfirmed")
        )
        lines.append(
            f"{label(p)} — {price}، {status[p['availability']]}"
            if ar
            else f"{label(p)} — {price}, {status[p['availability']]}"
        )
    if query.browse or len(products) > 1:
        lines.append("تحب تعرف تفاصيل أنهي منتج؟" if ar else "Which one would you like to know more about?")
    return "\n".join(lines)


_AMOUNT = r"\d+(?:[,٬]\d{3})*(?:[.٫]\d+)?"
_CURRENCY = r"\$|egp|usd|sar|aed|جنيه|دولار|ريال|درهم"
_MONEY = re.compile(rf"(?<!\w)({_CURRENCY})\s*({_AMOUNT})|(?<![\d.])({_AMOUNT})\s*({_CURRENCY})(?!\w)")


def verified_prices(reply: str, products: list[dict]) -> bool:
    """Check explicit monetary claims in free-form product recommendations."""
    known = {(Decimal(p["price"]), p["currency"].lower()) for p in products if p["price"]}
    units = {"$": "usd", "جنيه": "egp", "دولار": "usd", "ريال": "sar", "درهم": "aed"}
    for prefix, value, amount, suffix in _MONEY.findall(normalize_arabic(reply)):
        unit = prefix or suffix
        price = Decimal((value or amount).replace(",", "").replace("٬", "").replace("٫", "."))
        if (price, units.get(unit, unit)) not in known:
            return False
    return True
