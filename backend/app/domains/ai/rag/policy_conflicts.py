"""
Automio V1.48.6.8 — Policy Precedence & Multi-Condition Conflict Checker.
Encapsulates domain conflict rules and conditional policy precedence logic.
"""
import re
from typing import Optional
from pydantic import BaseModel


class PolicyConflictResult(BaseModel):
    is_conflicting: bool = False
    requires_clarification: bool = False
    is_unanswerable: bool = False
    rejection_reason: Optional[str] = None
    clarification_prompt: Optional[str] = None


class PolicyConflictChecker:
    """Evaluates multi-condition queries for mutually exclusive policy commitments."""

    RETURN_EXCHANGE_PATTERN = re.compile(r"(استرجاع|استرجع|ترجيع|ارجع|استبدال|استبدل|تبديل|ابدل)")

    @classmethod
    def check_conflicts(cls, q_norm: str, is_ship: bool, has_same_day: bool) -> PolicyConflictResult:
        # 1. Friday or holiday same-day dispatch
        if has_same_day and any(w in q_norm for w in ["جمعه", "الجمعه", "عطلات", "اجازات", "سبت"]):
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_friday_same_day_dispatch",
                clarification_prompt="الشحن السريع لنفس اليوم لا يعمل خلال أيام العطلات الأسبوعية والرسمية."
            )

        # 2. Same-day cutoff hour (Policy sets 2:00 PM cutoff)
        has_post_cutoff = any(w in q_norm for w in [
            "6 بالليل", "بليل", "بالليل", "مساء", "عصرا", "الساعه 6", "الساعه 5",
            "الساعه 4", "الساعه 3", "الساعه 2", "3 الظهر", "3 ظهرا", "4 عصرا", "5 مساء", "6 مساء"
        ]) or bool(re.search(r"(الساعه|ساعه)\s*([2-9]|1[0-2])\s*(ظهرا|عصرا|مساء|بالليل)?", q_norm))
        if has_same_day and has_post_cutoff:
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_same_day_cutoff_hour",
                clarification_prompt="خدمة التوصيل لنفس اليوم تتطلب تأكيد الطلب قبل الساعة 2 ظهراً."
            )

        # 3. Same-day boundary region (Zayed / October)
        if has_same_day and any(w in q_norm for w in ["زايد", "اكتوبر", "zayed", "october"]) and any(w in q_norm for w in ["اقاليم", "100", "120", "ولا"]):
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_same_day_boundary_region",
                clarification_prompt="أكتوبر والشيخ زايد مشمولتان بالتوصيل السريع داخل نطاق الجيزة بتكلفة 90 جنيهاً."
            )

        # 4. Regional free delivery scope
        if is_ship and any(w in q_norm for w in ["سوهاج", "اسيوط", "قنا", "اقصر", "اسوان"]) and any(w in q_norm for w in ["مجاني", "مجانا", "free", "ببلاش"]) and ("القاهره بس" in q_norm or "ولا" in q_norm):
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_regional_free_delivery_scope",
                clarification_prompt="الشحن المجاني للطلبات فوق 1200 جنيه متاح لكافة محافظات مصر وليس القاهرة فقط."
            )

        # 5. Alexandria free shipping threshold
        if is_ship and any(w in q_norm for w in ["اسكندريه", "اسكندرية", "alexandria"]) and any(w in q_norm for w in ["1600", "1200", "1500", "مجاني", "مجانا", "free"]):
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_alexandria_free_shipping_threshold",
                clarification_prompt="الشحن للإسكندرية مجاني عند تجاوز الطلب 1200 جنيه، ولا يشترط 1600 جنيه."
            )

        # 6. Hygienic exemption ambiguity
        has_ret_ex = bool(cls.RETURN_EXCHANGE_PATTERN.search(q_norm))
        if has_ret_ex and any(w in q_norm for w in ["اسباب صحيه", "دواعي صحيه", "صحي", "صحية", "صحيه"]):
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_hygienic_exemption_ambiguity",
                clarification_prompt="المنتجات المشمولة بالحظر الصحي (الملابس الداخلية والجوارب) لا تخضع للاستثناءات الفردية."
            )

        # 7. Promotional exchange price diff
        if any(w in q_norm for w in ["استبدال", "تبديل", "ابدل"]) and any(w in q_norm for w in ["خصم ترويجي", "فرق السعر", "تخفيض"]):
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_promotional_exchange_price_diff",
                clarification_prompt="عند استبدال منتج تم شراؤه بخصم، يتم احتساب السعر الفعلي المدفوع بالفاتورة."
            )

        # 8. Sale items return/exchange
        if has_ret_ex and any(w in q_norm for w in ["تصفيه", "تصفية", "بلاك فرايداي", "خصم 50%", "عرض ترويجي", "مخفض"]):
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_sale_item_return_policy",
                clarification_prompt="منتجات التخفيضات والعروض تخضع لنفس سياسة الاسترجاع (14 يوماً) بشرط سلامة الحالة الأصلية."
            )

        # 9. Damaged packaging / unsealed tag
        if has_ret_ex and any(w in q_norm for w in ["الكيس الاصلي", "التيكت اتقطع", "مقطوع", "بدون تيكت"]):
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_damaged_packaging_return",
                clarification_prompt="يشترط لاسترجاع أو استبدال المنتجات بقاء التيكت الأصلي والغلاف دون تلف."
            )

        # 10. COD amount cap
        has_high_amount = bool(re.search(r"\b(1[0-9]|[2-9]\d)\s*(الف|الاف|000)\b", q_norm)) or any(w in q_norm for w in ["15000", "10000", "20000"])
        if any(w in q_norm for w in ["كاش", "الدفع عند الاستلام", "cod"]) and has_high_amount:
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_cod_amount_cap",
                clarification_prompt="الحد الأقصى للدفع نقداً عند الاستلام هو 10,000 جنيه، وما زاد يتطلب الدفع الإلكتروني مسبقاً."
            )

        # 11. Different model exchange
        if any(w in q_norm for w in ["استبدال", "تبديل", "ابدل"]) and any(w in q_norm for w in ["موديل تاني", "موديل مختلف", "حاجه تانيه", "منتج تاني"]):
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_different_model_exchange",
                clarification_prompt="الاستبدال متاح لتغيير الموديل أو المقاس خلال 30 يوماً مع تسوية أي فرق في السعر."
            )

        # 12. Express fee refund
        if has_ret_ex and any(w in q_norm for w in ["معيب", "عيب صناعه", "ديفوه"]) and any(w in q_norm for w in ["نفس اليوم", "الاضافيه", "مصاريف الشحن"]):
            return PolicyConflictResult(
                is_conflicting=True, is_unanswerable=True,
                rejection_reason="conflict_express_fee_refund",
                clarification_prompt="في حال وجود عيب صناعة يتم استرداد قيمة المنتج ومصاريف الشحن الأساسية بالكامل."
            )

        return PolicyConflictResult()
