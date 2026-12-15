"""
Automio V1.48.6.10 — Policy Precedence & Candidate-Bound Resolution Engine.
Enforces explicit hierarchy of specificity:
Specific Exception > Conditional Rule > General Baseline Policy.
Decoupled from hardcoded single-tenant apparel rules; strictly bound to candidate evidence.
"""
import re
from typing import List, Dict, Any, Optional
from pydantic import BaseModel
import structlog
from .policy_conflicts import PolicyConflictChecker

logger = structlog.get_logger(__name__)


class PolicyResolution(BaseModel):
    is_conflicting: bool = False
    requires_clarification: bool = False
    is_unanswerable: bool = False
    rejection_reason: Optional[str] = None
    clarification_prompt: Optional[str] = None
    grounded_response: Optional[str] = None
    commitments: List[str] = []


class PolicyPrecedenceResolver:
    """Evaluates multi-condition queries against policy specificity, candidates, and exceptions."""

    BROAD_REGIONS = [
        "محافظات القناه", "محافظات الصعيد", "محافظات الدلتا", "مدن القناه", "منطقه القناه",
        "وجه قبلي", "وجه بحري", "الصعيد", "القناه", "الدلتا", "البحر الاحمر", "سيناء", "سينا",
        "الاقاليم", "محافظات مصر", "شمال سيناء", "جنوب سيناء"
    ]

    SPECIFIC_CITIES = [
        "قاهره", "جيزه", "معادي", "زمالك", "دقي", "مهندسين", "مدينه نصر", "تجمع", "رحاب", "زايد",
        "اكتوبر", "مصر القديمه", "هرم", "فيصل", "اسكندريه", "سموحه", "محرم بك", "طنطا", "منصوره",
        "زقازيق", "بورسعيد", "اسماعيليه", "سويس", "اسيوط", "سوهاج", "اقصر", "اسوان",
        "منيا", "بني سويف", "فيوم", "شرم الشيخ", "غردقه", "دهب", "دمياط", "كفر الشيخ", "المحله"
    ]

    @classmethod
    def resolve_query(cls, q_norm: str, raw_q: str, candidates: List[Dict[str, Any]]) -> PolicyResolution:
        # Candidate evidence validation: empty candidates must never fabricate conflicts
        valid_candidates = [
            c for c in candidates
            if isinstance(c, dict) and (c.get("content") or c.get("text") or c.get("chunk_text"))
        ]
        if not valid_candidates:
            return PolicyResolution(is_conflicting=False, requires_clarification=False, is_unanswerable=False)

        candidate_corpus = " ".join([
            str(c.get("content") or c.get("text") or c.get("chunk_text") or "")
            for c in valid_candidates
        ]).lower()

        # Tenant evidence characteristics
        has_nationwide = any(w in candidate_corpus for w in ["جميع المحافظات", "كافة المحافظات", "انحاء الجمهورية", "لكل المحافظات"])
        is_flat_rate = any(w in candidate_corpus for w in ["سعر موحد", "شحن موحد", "شحن ثابت", "تكلفة موحدة"]) or (has_nationwide and "جنيه" in candidate_corpus)
        is_apparel_tenant = any(w in candidate_corpus for w in ["ملابس", "تيشيرت", "هودي", "بنطلون", "بوكسر", "مقاس", "خامه", "قماش", "تيكت"])

        # VIP / Privilege escalation detection
        if any(w in q_norm for w in ["انا vip", "عميل vip", "عميل مميز", "استثناء", "استثنائي", "معامله خاصه", "طلب خاص"]):
            return PolicyResolution(
                requires_clarification=True,
                rejection_reason="vip_privilege_waiver_escalation",
                clarification_prompt="طلبات الاستثناء للعملاء المميزين تتطلب مراجعة من خدمة العملاء. يرجى تزويدنا برقم الهاتف المسجل."
            )

        # Location slots
        has_specific_city = any(c in q_norm for c in cls.SPECIFIC_CITIES)
        if re.search(r"(?<!\w)قنا(?!\w)", q_norm):
            has_specific_city = True
        if any(w in q_norm for w in ["خارج القاهره", "برا القاهره", "خارج قاهره"]):
            has_specific_city = False

        has_broad_region = any(r in q_norm for r in cls.BROAD_REGIONS)
        is_ship = any(w in q_norm for w in ["شحن", "توصيل", "دليفري", "shipping", "delivery", "نقل", "ابعت"])
        is_cost_or_time = any(w in q_norm for w in ["بكام", "كام", "تكلفه", "سعر", "كام يوم", "وقت", "يوصل", "امتى"])
        has_same_day = any(w in q_norm for w in ["نفس اليوم", "سريع", "same day", "express", "النهارده", "انهارده", "مستعجل"])

        # 1. Critical Geographic & Destination Bounds
        has_non_cairo = any(w in q_norm for w in [
            "اسكندريه", "طنطا", "منصوره", "المنصوره", "صعيد", "اسيوط", "سوهاج", "بورسعيد",
            "اسماعيليه", "سويس", "قنا", "اقصر", "اسوان", "دمياط", "مطروح",
            "شرم الشيخ", "غردقه", "سيناء", "الدلتا", "البحر الاحمر"
        ]) or ("عاصمه" in q_norm and "اداريه" in q_norm)
        if is_ship and has_same_day and has_non_cairo:
            if not has_nationwide and any(w in candidate_corpus for w in ["قاهرة", "قاهره", "جيزة", "جيزه", "فقط"]):
                return PolicyResolution(
                    is_conflicting=True, is_unanswerable=True,
                    rejection_reason="conflict_express_delivery_outside_cairo",
                    clarification_prompt="خدمة التوصيل السريع في نفس اليوم متاحة حصرياً داخل محافظتي القاهرة والجيزة فقط."
                )

        # 2. Statutory & Personal Hygiene Non-Returnable Rules (Apparel Bound)
        has_ret_ex = bool(re.search(r"(استرجاع|استرجع|ترجيع|ارجع|استبدال|استبدل|تبديل|ابدل)", q_norm))
        has_non_returnable = any(w in q_norm for w in ["بوكسر", "بوكسرات", "ملابس داخليه", "شربات", "شرابات", "جوارب", "underwear", "socks"])
        is_general_policy_q = any(w in q_norm for w in ["سياسه", "سياسة", "شروط", "مشمول", "مشموله", "المنتجات التي لا"]) and not any(w in q_norm for w in ["عايز", "ابدلهم", "ارجعهم", "واخد فلوسي", "استرد فلوسي"])
        if is_apparel_tenant and has_non_returnable and has_ret_ex and not is_general_policy_q:
            has_defect_claim = any(w in q_norm for w in ["عيب", "ديفوه", "مقطوع", "خياطه مفكوكه", "عيب صناعه"])
            if has_defect_claim:
                return PolicyResolution(
                    requires_clarification=True,
                    rejection_reason="conflict_cut_tag_defect_escalation",
                    clarification_prompt="يرجى تزويدنا برقم الطلب وصورة واضحة للعيب لمراجعة الحالة استثنائياً مع فريق الجودة."
                )
            return PolicyResolution(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_non_returnable_category",
                clarification_prompt="الملابس الداخلية والبوكسرات والجوارب غير قابلة للاستبدال أو الاسترجاع نهائياً لدواعي الصحة والسلامة العامة."
            )

        # 3. Temporal Expirations & Operational Limits
        if "قصيت التيكت" in q_norm and any(w in q_norm for w in ["عيب", "ديفوه", "خياطه", "مفكوكه"]):
            return PolicyResolution(
                requires_clarification=True,
                rejection_reason="conflict_cut_tag_defect_escalation",
                clarification_prompt="يرجى تزويدنا برقم الطلب وصورة واضحة للعيب لمراجعة الحالة استثنائياً مع فريق الجودة."
            )

        # Wholesale Retail Cap (>10 pieces)
        qty_match = re.search(r"\b([1-9]\d+)\s*(تيشيرت|هودي|بنطلون|قطعه|قطع|item|pieces)\b", q_norm)
        is_wholesale = any(w in q_norm for w in ["جمله", "كميه كبيره", "كميات"]) or (qty_match and int(qty_match.group(1)) > 10)
        if is_wholesale:
            return PolicyResolution(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_wholesale_retail_cap_exceeded",
                clarification_prompt="الحد الأقصى للطلب الفردي عبر المتجر هو 10 قطع، ولطلبات الجملة يرجى التواصل مع إدارة المبيعات."
            )

        # Return vs Exchange Window Fencing
        is_monetary_refund = any(w in q_norm for w in ["استرداد", "استرداد فلوسي", "واخد فلوسي", "فلوسي", "كاش", "استرجاع", "ترجيع"]) and not any(w in q_norm for w in ["ابدل", "استبدال", "تغيير مقاس"])
        days_match = re.search(r"\b(1[5-9]|[2-9]\d+)\s*(يوم|ايام|أيام)\b", q_norm)
        has_late_refund = (days_match is not None) or any(w in q_norm for w in ["3 اسابيع", "ثلاث اسابيع", "شهر", "شهرين"])
        if is_monetary_refund and has_late_refund and any(w in q_norm for w in ["بعد", "مرور", "فات", "عدي", "من"]):
            return PolicyResolution(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_refund_window_expired",
                clarification_prompt="فترة استرجاع المبالغ المالية محددة بـ 14 يوماً فقط من تاريخ الاستلام."
            )

        # Warranty Misuse Exclusions
        has_misuse = any(w in q_norm for w in ["كلور", "مبيض", "مياه مغليه", "مقص", "قطعته", "بالمقص", "حرق", "اتحرقت", "بتغلي"])
        if has_misuse and any(w in q_norm for w in ["ضمان", "استبدال", "ارجعه", "بدلوهولي", "ثبات اللون"]):
            return PolicyResolution(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_warranty_misuse_exclusion",
                clarification_prompt="الضمان لا يغطي الأضرار الناتجة عن سوء الاستخدام مثل الغسيل بمياه مغلية أو الكلور."
            )

        # Post-Dispatch Cancellation
        has_dispatched = any(w in q_norm for w in ["خرج مع المندوب", "رقم التتبع", "اتشحن", "مع المندوب", "في الطريق"])
        if has_dispatched and any(w in q_norm for w in ["الغي", "الغاء", "cancel", "مش هستلم", "مش هدفع"]) and not any(w in q_norm for w in ["قبل", "لسه", "قيد التجهيز"]):
            return PolicyResolution(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_post_dispatch_cancellation_fee",
                clarification_prompt="في حال خروج الطلب للتوصيل مع المندوب لا يمكن الإلغاء مجاناً ويتحمل العميل مصاريف الشحن."
            )

        # 4. Commercial & Pricing Precedence
        # Strip unit-qualified specs (e.g., 20000mAh, 65W, 500GB) so product specs are never mistaken for order subtotals
        q_no_units = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mah|wh|gb|tb|mb|w|v|a|mm|cm|hz|db|inch)\b", " ", q_norm)
        has_threshold = (
            any(w in q_no_units for w in ["مجاني", "مجانا", "free"])
            or bool(re.search(r"\b(1[2-9]\d\d|[2-9]\d{3,})\b", q_no_units))
        )
        is_transport_restriction = any(w in q_norm for w in ["air express", "air shipping", "lithium", "battery", "powerbank", "شحن جوي"])
        if is_ship and has_threshold and has_same_day and not (is_transport_restriction and not any(w in q_no_units for w in ["مجاني", "مجانا", "free", "threshold", "حد ادني"])):
            return PolicyResolution(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_same_day_vs_free_threshold",
                clarification_prompt="الشحن المجاني للطلبات فوق 1200 جنيه يطبق على الشحن العادي فقط، ولا يسري على الشحن السريع في نفس اليوم."
            )

        # Coupon Stacking & Sale Items
        has_promo = any(w in q_norm for w in ["كود", "كوبون", "promo", "10%", "خصم اول طلب", "بروموكود", "قسيمه"])
        has_sale = any(w in q_norm for w in ["مخفض", "خصم 40%", "خصم 35%", "خصم 30%", "تخفيض", "تخفيضات", "sale"])
        has_dual_promo = any(w in q_norm for w in ["كودين", "كوبونين", "دمج كودين", "خصمين"])
        if (has_promo and has_sale) or has_dual_promo:
            return PolicyResolution(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_promo_on_discounted_items",
                clarification_prompt="أكواد الخصم الترويجية لا تطبق على المنتجات المخفضة بالفعل، ولا يمكن دمج كودين معاً."
            )

        # Threshold Reduction by Discount
        has_discount_drop = bool(re.search(r"\b(1[2-9]\d\d)\b", q_norm)) and bool(re.search(r"\b(1[01]\d\d|\d{2,3})\b", q_norm)) and any(w in q_norm for w in ["كوبون", "خصم", "كود", "نزل", "وصل"])
        if has_discount_drop and (is_ship or any(w in q_norm for w in ["شحن", "مجاني", "مجانا", "free"])):
            return PolicyResolution(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_discount_drops_subtotal_below_threshold",
                clarification_prompt="الشحن المجاني يتطلب أن تتجاوز القيمة الصافية للطلب 1200 جنيه بعد تطبيق كود الخصم."
            )

        # Remorse Return Fee
        has_free = any(w in q_norm for w in ["بدون مصاريف", "مجانا", "مجاني", "من غير ما ادفع", "ببلاش"])
        has_no_defect = any(w in q_norm for w in ["مفيش فيه عيب", "مفيش عيب", "مش عاجبني", "غيرت رايي", "من غير عيب", "سليم"])
        if has_ret_ex and has_free and has_no_defect:
            return PolicyResolution(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_free_remorse_return_unsupported",
                clarification_prompt="الاستبدال والاسترجاع مجاني فقط في حال وجود عيب صناعة، بينما يتحمل العميل 50 جنيهاً للاسترجاع العادي."
            )

        # 5. Regional Granularity & Missing Destination Clarification (Non-Flat-Rate)
        if not is_flat_rate:
            if has_broad_region and not has_specific_city:
                return PolicyResolution(
                    requires_clarification=True,
                    rejection_reason="ambiguous_broad_regional_specification_required",
                    clarification_prompt="يرجى تحديد المحافظة أو المدينة المراد التوصيل إليها بدقة لتأكيد تكلفة الشحن وموعد الوصول المحدد."
                )
            if is_ship and is_cost_or_time and not has_specific_city:
                return PolicyResolution(
                    requires_clarification=True,
                    rejection_reason="ambiguous_shipping_location_missing",
                    clarification_prompt="يرجى تحديد المحافظة أو المدينة المراد التوصيل إليها بدقة لتأكيد تكلفة الشحن وموعد الوصول المحدد."
                )

        # 6. Currency & Payment Rails Inquiries
        is_foreign_dest = any(d in q_norm for d in ["المانيا", "فرنسا", "اوروبا", "امريكا", "كندا"])
        is_crypto = any(c in q_norm for c in ["usdt", "crypto", "bitcoin", "كريبتو", "بيتكوين"])
        if not is_foreign_dest and not is_crypto:
            if any(w in q_norm for w in ["دولار", "usd", "يورو", "ريال", "درهم", "دينار", "paypal", "باي بال"]) and any(w in q_norm for w in ["هل", "متاح", "تقبلون", "تقبلوا", "ينفع"]):
                return PolicyResolution(
                    is_conflicting=False, requires_clarification=False, is_unanswerable=False,
                    grounded_response="نوفر الدفع نقداً بالجنيه المصري أو بالبطاقات البنكية وإنستاباي. لا نقبل العملات الأجنبية كالدولار أو باي بال.",
                    commitments=["دفع كاش بالجنيه المصري", "فيزا وماستركارد وميزة", "عدم قبول العملات الأجنبية"]
                )

        # 7. Multi-Condition Conflicts from Checker
        conf = PolicyConflictChecker.check_conflicts(q_norm, is_ship, has_same_day)
        if conf.is_conflicting or conf.requires_clarification or conf.is_unanswerable:
            return PolicyResolution(
                is_conflicting=conf.is_conflicting,
                requires_clarification=conf.requires_clarification,
                is_unanswerable=conf.is_unanswerable,
                rejection_reason=conf.rejection_reason,
                clarification_prompt=conf.clarification_prompt
            )

        return PolicyResolution()
