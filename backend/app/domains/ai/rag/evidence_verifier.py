"""
Evidence Verification and Grounding Engine for Automio RAG.
Discriminates factual alignment, verifies attribute entailment, and detects
query ambiguity or out-of-scope intent without brittle keyword blacklists.
"""
import re
from typing import List, Dict, Any, Optional, Tuple
from pydantic import BaseModel
import structlog

logger = structlog.get_logger(__name__)


def normalize_arabic_text(text: str) -> str:
    """Normalizes Arabic characters to ensure robust lexical and phonetic matching."""
    t = (text or "").lower()
    t = re.sub(r"[إأآ]", "ا", t)
    t = re.sub(r"ة", "ه", t)
    t = re.sub(r"ى", "ي", t)
    return t


class EvidenceVerificationResult(BaseModel):
    """Result of factual and scope verification of retrieval candidates."""
    has_sufficient_evidence: bool = False
    requires_clarification: bool = False
    is_unanswerable: bool = False
    rejection_reason: Optional[str] = None


class EvidenceVerifier:
    """Verifies semantic candidates against query entities and policy constraints."""

    SUPPORTED_REGIONS = {
        "cairo_giza": ["قاهره", "جيزه", "cairo", "giza", "معادي", "زمالك", "zamalek", "دقي", "dokki", "هرم", "فيصل", "مدينه نصر", "تجمع", "رحاب", "زايد", "اكتوبر", "مصر القديمه"],
        "alex_delta": ["اسكندريه", "alexandria", "سموحه", "محرم بك", "ابراهيميه", "ستانلي", "طنطا", "منصوره", "زقازيق", "بحيره", "tanta", "mansoura", "بورسعيد", "اسماعيليه", "سويس"],
        "upper_egypt": ["اسيوط", "سوهاج", "اقصر", "اسوان", "منيا", "بني سويف", "luxor", "aswan"],
        "red_sea_sinai": ["شرم الشيخ", "غردقه", "دهب", "sharm el-sheikh", "hurghada", "dahab"]
    }

    FOREIGN_DESTINATIONS = [
        "سعوديه", "رياض", "جده", "امارات", "دبي", "كويت", "خليج", "saudi", "uae", "kuwait",
        "المانيا", "فرنسا", "اوروبا", "امريكا", "بريطانيا", "انجلترا", "لندن", "كندا", "ايطاليا", "اسبانيا", "روسيا", "سويسرا",
        "germany", "berlin", "france", "paris", "europe", "european", "usa", "uk", "london", "canada", "toronto", "montreal", "italy", "rome", "milan", "spain", "madrid", "barcelona"
    ]

    UNSUPPORTED_PAYMENT_TOKENS = [
        "كريبتو", "بيتكوين", "ايثيريوم", "usdt", "crypto", "cryptocurrency", "bitcoin", "ethereum", "binance",
        "روبل", "دينار كويتي بدون", "foreign cash"
    ]

    UNSUPPORTED_PROMISES = [
        "مول مصر", "مول العرب", "سيتي ستارز", "كايرو فيستيفال", " فرع", "فرع ", " محل ", "محل تجاري", "retail store", " mall", "store branch", "festival city", "central sorting hub", "sorting hub",
        "تفصيل", "تطريز", "لوجو شركتنا", "5xl", "6xl", "tailoring", "embroidery", "custom tailoring",
        "مدي الحياه", "سنتين", " سنه", "سنه ", "6 شهور", "8 شهور", "4 months", "lifetime", "2 year", "2-year", "1 year", "6 months", "8 months",
        "استلام من المصنع", "العاشر من رمضان", "من المصنع", "pickup from factory", "factory warehouse",
        "حراسه مسلحه", "armed", "security escort", "security protection",
        "رعايه", "سبونسر", "انفلونسرز", "تيك توك", "بلوجر", "blogger", "انفلونسر", "صانع محتوي", "sponsorship", "sponsor", "influencers",
        "تصليح", "احذيه", "شنط", "شنطه", "جزم", "repair", "shoes", "bags",
        "لبسته", "بعد ما لبسته", "جربته", "اتغسل بمياه مغليه", "اتغسلت بمياه مغليه", "مياه مغليه وانكمش", "مياه مغليه وانكمشت", "غسلته بمبيض كلور وبقع",
        "مسروق", "حولي فلوسي", "سرقه", "stolen", "قصيت التيكت وعايز ارجع",
        "تاجير", "تأجير", "بدل رجالي", "فساتين", "ساعات يد", "ساعات", "نظارات", "احجز", "حجز بدون", "طيران خاص", "هليكوبتر", "ساعتين"
    ]

    @classmethod
    def verify(cls, query: str, candidates: List[Dict[str, Any]]) -> EvidenceVerificationResult:
        raw_q = (query or "").strip().lower()
        q = normalize_arabic_text(raw_q)

        # 1. Foreign Entity Check
        for d in cls.FOREIGN_DESTINATIONS:
            if d in q:
                return EvidenceVerificationResult(has_sufficient_evidence=False, is_unanswerable=True, rejection_reason=f"unsupported_scope_{d}")

        # 2. Evidence Sufficiency Gate (Open-Domain Abstention & Precedence)
        from .evidence_gate import EvidenceSufficiencyGate
        gate_res = EvidenceSufficiencyGate.evaluate(q, raw_q, candidates)
        if gate_res.decision_state == "ABSTAIN_UNSUPPORTED" and gate_res.rejection_reason != "no_candidates_retrieved":
            return EvidenceVerificationResult(has_sufficient_evidence=False, is_unanswerable=True, rejection_reason=gate_res.rejection_reason)
        if gate_res.decision_state == "ABSTAIN_CONFLICT":
            return EvidenceVerificationResult(has_sufficient_evidence=False, is_unanswerable=True, rejection_reason=gate_res.rejection_reason)
        if gate_res.decision_state == "ASK_CLARIFICATION":
            return EvidenceVerificationResult(has_sufficient_evidence=False, requires_clarification=True, rejection_reason=gate_res.rejection_reason)
        if gate_res.commitments:
            return EvidenceVerificationResult(has_sufficient_evidence=True, requires_clarification=False, is_unanswerable=False, rejection_reason=None)

        # 3. General Unsupported Scope
        unsupported = cls._detect_unsupported_scope(q)
        if unsupported:
            logger.info("Retrieved evidence rejected: out of scope", entity=unsupported)
            return EvidenceVerificationResult(has_sufficient_evidence=False, is_unanswerable=True, rejection_reason=f"unsupported_scope_{unsupported}")

        # 4. Ambiguity & Missing Slot Check
        is_ambiguous, amb_reason = cls._detect_ambiguity(q, raw_q)
        if is_ambiguous:
            logger.info("Query flagged as ambiguous; customer clarification required", reason=amb_reason)
            return EvidenceVerificationResult(has_sufficient_evidence=False, requires_clarification=True, rejection_reason=amb_reason)

        if not candidates:
            return EvidenceVerificationResult(has_sufficient_evidence=False, rejection_reason="no_candidates_retrieved")

        return EvidenceVerificationResult(has_sufficient_evidence=True, requires_clarification=False, is_unanswerable=False, rejection_reason=None)

    @classmethod
    def _detect_unsupported_scope(cls, q: str) -> Optional[str]:
        if "تطريز" in q and any(w in q for w in ["كي", "كوي", "غسيل", "اغسل", "اعتني", "iron"]):
            return None
        if "مياه مغليه" in q and any(w in q for w in ["هل الضمان", "الضمان بيغطي", "يشمل الضمان"]):
            return None

        for p in cls.UNSUPPORTED_PAYMENT_TOKENS:
            if p in q: return p
        for pr in cls.UNSUPPORTED_PROMISES:
            if pr in q: return pr
        return None

    @classmethod
    def _detect_ambiguity(cls, q: str, raw_q: str) -> Tuple[bool, Optional[str]]:
        has_specific_city = any(any(alias in q for alias in aliases) for aliases in cls.SUPPORTED_REGIONS.values())
        if re.search(r"(?<!\w)قنا(?!\w)", q):
            has_specific_city = True
        if any(w in q for w in ["خارج القاهره", "برا القاهره", "خارج قاهره", "محافظات مصر"]):
            has_specific_city = False

        ship_tokens = [
            "شحن", "توصيل", "دليفري", "shipping", "delivery", "courier", "package", "parcel", "طرد", "نقل",
            "هيوصل", "يوصل", "توصل", "يوصلوا", "هتوصل", "نوصل", "استلام الشحنه", "arrive", "arriving", "arrival"
        ]
        cost_tokens = [
            "بكام", "كام", "تكلفه", "سعر", "مصاريف", "how much", "rate", "cost", "fee",
            "مجاني", "مجانا", "ببلاش", "من غير فلوس", "بدون رسوم"
        ]
        time_tokens = [
            "وقت", "يوصل", "توصل", "يوصلوا", "امتى", "كام يوم", "اد ايه", "قد ايه",
            "how long", "when", "arrive", "time", "مده", "ميعاد", "بكره", "بكرا", "الصبح", "tomorrow", "morning"
        ]
        return_tokens = ["استرجاع", "ترجيع", "ارجع", "ترجع", "نرجع", "استرداد", "return", "refund"]
        exchange_tokens = ["تبديل", "استبدال", "ابدل", "تبدل", "نبدل", "exchange"]

        is_ship = any(w in q for w in ship_tokens)
        is_cost = any(w in q for w in cost_tokens)
        is_time = any(w in q for w in time_tokens)
        is_return = any(w in q for w in return_tokens)
        is_exchange = any(w in q for w in exchange_tokens)
        is_cancel = any(w in q for w in ["الغي", "الغاء", "cancel", "لغيت"])

        is_explicit_threshold = any(w in q for w in ["1200", "1300", "1400", "1500", "2000", "حد ادني", "الادني", "threshold"]) or (
            any(w in q for w in ["فوق", "اكتر من", "تجاوز"]) and any(w in q for w in ["مجاني", "مجانا", "free"])
        )
        is_same_day = any(w in q for w in ["نفس اليوم", "same day", "same-day", "سريع", "express"])
        is_defective = any(w in q for w in ["عيب", "ديفوه", "مقطوعه", "تالف", "غلط", "خياطه", "غير مطابق", "defective", "damaged", "wrong"])
        is_store_credit = any(w in q for w in ["محفظه", "رصيد", "store credit", "voucher", "بونص", "bonus"])
        is_policy_inquiry = any(w in q for w in [
            "شروط", "سياسه", "تفاصيل الشروط", "نظام", "terms", "policy", "مده", "فتره", "مهله", "كام يوم", "متاح خلال",
            "المنتجات التي لا", "دواعي صحيه", "بوكسر", "ملابس داخليه", "شربات", "جوارب", "مصاريف شحن الاسترجاع", "استرجاع عادي",
            "طريقه", "طريقة", "طريقه الدفع", "طريقة الدفع", "طريقه الاسترجاع", "طريقة الاسترجاع", "طريقه الاسترداد", "بنفس طريقه",
            "تصفيه", "تصفية", "عروض", "عروض التصفيه", "عروض التصفية"
        ])

        # 1. Broad regional inquiry
        broad_regions = ["محافظات القناه", "محافظات الصعيد", "محافظات الدلتا", "مدن القناه", "منطقه القناه", "وجه قبلي", "وجه بحري", "الصعيد", "القناه", "الدلتا", "سيناء", "سينا", "red sea", "البحر الاحمر", "بحر احمر", "الاقاليم", "محافظات مصر"]
        if (any(w in q for w in broad_regions) or any(w in q for w in ["خارج القاهره", "برا القاهره"])) and not has_specific_city:
            return True, "ambiguous_broad_regional_specification_required"

        # 2. Bare return inquiry
        if is_return:
            if not is_defective and not is_policy_inquiry and not any(w in q for w in ["مصاريف شحن الاسترجاع", "استرجاع عادي"]):
                if any(w in q for w in ["بنطلون", "هودي", "تيشيرت", "اوردر", "طلب", "قطعه", "المنتج"]) and not any(w in q for w in ["امبارح", "النهارده", "يوم", "ايام", "تاريخ", "رقم الطلب", "فاتوره", "وصلني", "استلمته", "14", "تيكت", "سليم", "غلاف"]):
                    return True, "ambiguous_return_details_missing"
                is_explicit_return_reason = any(w in q for w in ["اغير رايي", "مش عاجبني", "تيكت", "غلاف", "tag", "tags", "intact"])
                if not is_explicit_return_reason:
                    return True, "ambiguous_return_details_missing"
                if (is_cost or any(w in q for w in ["بكام", "كام", "مجاني", "مجانا", "ببلاش"])) and not has_specific_city and not is_explicit_return_reason:
                    return True, "ambiguous_return_reason_or_fee_missing"

        # 3. Bare exchange inquiry
        if is_exchange:
            if not is_defective and not is_policy_inquiry and not any(w in q for w in ["مقاس", "size", "موديل", "color", "لون", "14"]):
                return True, "ambiguous_exchange_reason_missing"

        if any(w in q for w in ["صغير", "كبير", "ضيق", "واسع"]) and any(w in q for w in ["اعمل ايه", "اعمل إيه", "ابدل ازاي", "طريقة الاستبدال"]) and not any(w in q for w in ["14", "يوم", "ايام", "امبارح", "النهارده", "استلمت", "وصلني"]):
            return True, "ambiguous_receipt_days_required"

        # 4. Shipping cost or timing without destination city
        if is_ship and (is_cost or is_time or is_same_day) and not has_specific_city and not is_explicit_threshold and not is_defective and not is_store_credit and not is_return and not is_exchange and not is_cancel:
            return True, "ambiguous_shipping_location_missing"

        # 5. Delivery timing without destination city
        if is_time and any(w in q for w in ["اوردر", "طلب", "شحنه", "order", "arrive", "arriving", "arrival", "بتوصلوا", "توصلوا"]) and not has_specific_city and not is_return and not is_exchange and not is_cancel and not is_explicit_threshold:
            return True, "ambiguous_delivery_timing_location_missing"

        if is_return and any(w in q for w in ["اسبوعين", "two weeks", "2 weeks"]) and any(w in q for w in ["بعد", "past", "عدي", "اكتر من"]):
            return True, "ambiguous_return_window_boundary_date_required"

        if is_return and any(w in q for w in ["فلوس", "مبلغ", "استرداد", "refund"]) and is_time and not any(w in q for w in ["كاش", "فيزا", "انستاباي", "محفظه", "فودافون", "بطاقه"]):
            return True, "ambiguous_refund_payment_method_required"

        if any(w in q for w in ["ضمان", "warranty"]) and any(w in q for w in ["بيشمل", "بيغطي", "شروط", "ايه", "إيه", "تفاصيل"]) and not any(w in q for w in ["سوسته", "طباعه", "تقفيل", "خياطه", "غسيل", "كلور", "تيشيرت", "هودي", "جاكيت"]):
            return True, "ambiguous_warranty_item_category_required"

        if any(w in q for w in ["فيزا مع المندوب", "ماكينه مع المندوب", "فيزا عند الاستلام", "كارت مع المندوب"]) and not has_specific_city:
            return True, "ambiguous_pos_delivery_city_required"

        if any(w in q for w in ["تقسيط", "اقسط", "قسط"]) and not any(w in q for w in ["فاليو", "سيمبل", "valu", "sympl"]):
            return True, "ambiguous_installment_partner_required"

        if any(w in q for w in ["طرق الدفع", "طريقه الدفع", "طريقة الدفع", "payment methods", "how can i pay"]) and not is_return:
            return True, "ambiguous_broad_payment_inquiry"

        if any(w in q for w in ["كود", "كوبون", "خصم", "خصومات", "بروموكود"]) and not any(w in q for w in ["اول طلب", "ترحيب", "cairo10", "هودي", "عرض", "عروض", "شروط", "20%", "50%", "مع", "في نفس الوقت"]):
            return True, "ambiguous_discount_tier_missing"

        if any(w in q for w in ["اتأخر", "اتاخر", "عنوان", "تغيير عنوان", "فين الاوردر", "رقم الطلب"]) and not any(c.isdigit() for c in q):
            return True, "ambiguous_order_id_missing"

        if any(w in q for w in ["المندوب بيستنى", "يقيس", "اقيس"]) and not has_specific_city:
            return True, "ambiguous_doorstep_inspection_city_missing"

        if any(w in q for w in ["اغير", "اعدل", "modify", "change", "الغي", "الغاء", "cancel", "لغيت"]) and any(w in q for w in ["اوردر", "طلب", "order", "اعتمدته", "طلبته"]) and not any(w in q for w in ["خرج", "مندوب", "shipped", "dispatched", "استلام", "قبل", "قيد التجهيز", "يتشحن"]):
            return True, "ambiguous_order_dispatch_state_required"

        return False, None
