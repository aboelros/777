"""
Automio V1.48.6.8 — Evidence Sufficiency Gate.
Enforces deterministic evidence authorization across four explicit decision states:
ANSWER_SUPPORTED, ASK_CLARIFICATION, ABSTAIN_UNSUPPORTED, ABSTAIN_CONFLICT.
"""
import re
from typing import List, Dict, Any, Optional
from uuid import UUID
from pydantic import BaseModel
import structlog

logger = structlog.get_logger(__name__)


class DecisionState:
    ANSWER_SUPPORTED = "ANSWER_SUPPORTED"
    ASK_CLARIFICATION = "ASK_CLARIFICATION"
    ABSTAIN_UNSUPPORTED = "ABSTAIN_UNSUPPORTED"
    ABSTAIN_CONFLICT = "ABSTAIN_CONFLICT"


class GateDecision(BaseModel):
    decision_state: str
    rejection_reason: Optional[str] = None
    clarification_prompt: Optional[str] = None
    authorized_domain: Optional[str] = None
    commitments: List[str] = []


class PreGenerationGateDecision(BaseModel):
    should_abort: bool = False
    response_text: str = ""
    status: str = "success"
    is_refusal: bool = False
    escalation_triggered: bool = False
    flagged_reason: Optional[str] = None


class EvidenceSufficiencyGate:
    """Enforces subject-matter, scope, and evidence alignment before authorizing claims."""

    FOREIGN_TERRITORIES = [
        "دولي", "خارج مصر", "امارات", "سعوديه", "كويت", "بحرين", "قطر", "عمان", "دبي",
        "الرياض", "فرنسا", "المانيا", "اوروبا", "امريكا", "كندا", "انجلترا", "بريطانيا",
        "المملكه المتحده", "لندن", "استرليني", "باوند", "باريس", "برلين", "ايطاليا",
        "اسبانيا", "روسيا", "سويسرا", "تركيا", "المغرب", "الاردن", "تونس", "دولار",
        "يورو", "ريال", "درهم", "دينار", "international", "worldwide"
    ]

    LOGISTICS_TERMS = ["شحن", "توصيل", "دليفري", "ابعت", "ارسال", "شحنه", "تكلفه", "بكام", "سعر", "ship", "delivery", "arrive"]

    UNSUPPORTED_SERVICES = {
        "physical_pickup": [
            "استلم بنفسي", "استلام من المخزن", "استلام من المحل", "استلام من الفرع",
            "معرضكم", "صالة عرض", "بروفة قياس", "بروفه قياس", "store pickup", "pickup"
        ],
        "tailoring_repair": [
            "ترزي", "تفصيل خاص", "تعديل مقاسات", "تقصير", "تضييق", "خياطه على الطلب",
            "تصليح هدوم", "دراي كلين", "غسيل الملابس الصوف", "alteration", "custom tailoring"
        ],
        "rentals": ["استاجر", "ايجار", "تاجير", "بدله مناسبه", "سواريه", "rent", "rental"],
        "secondhand_consignment": [
            "هدوم مستعمله", "ملابس مستعمله", "مستعمل", "مقايضة", "مقايضه", "كونسينمنت",
            "شراء مستعمل", "بيع مستعمل", "secondhand", "consignment"
        ],
        "utility_payments": [
            "فاتوره كهرباء", "فاتوره مياه", "فاتوره الغاز", "شحن الموبايل", "شحن رصيد الموبايل",
            "كروت شحن", "فواتير مرافق", "مصاريف جامعه", "مصاريف مدارس", "فاتوره نت", "اشتراك نت", "سداد فواتير"
        ],
        "layaway_reservation": ["حجز بدون دفع", "احجز شهرين", "احجز شهر", "عربون", "layaway", "حجز بدون مقدم"],
        "subscriptions": [
            "اشتراك شهري", "توصيل دوري", "بوكس شهري", "اشتراك سنوي", "صندوق المفاجات",
            "صندوق مفاجآت", "باقات اشتراك", "subscription box"
        ],
        "non_apparel": [
            "اجهزه الكترونيه", "موبايل", "موبايلات", "لابتوب", "ايفون", "سامسونج", "شاومي",
            "بلايستيشن", "ذهب", "سبائك", "فضه", "مجوهرات", "عطور", "ساعات يد"
        ]
    }

    @classmethod
    def evaluate(cls, q_norm: str, raw_q: str, candidates: List[Dict[str, Any]]) -> GateDecision:
        """Evaluates query scope and candidate sufficiency to produce a deterministic decision."""
        if not candidates:
            return GateDecision(
                decision_state=DecisionState.ABSTAIN_UNSUPPORTED,
                rejection_reason="no_candidates_retrieved",
                clarification_prompt=cls.get_abstention_prompt("no_candidates_retrieved")
            )

        scope_rejection = cls._detect_unsupported_scope(q_norm, raw_q)
        if scope_rejection:
            return GateDecision(
                decision_state=DecisionState.ABSTAIN_UNSUPPORTED,
                rejection_reason=f"unsupported_scope_{scope_rejection}",
                clarification_prompt=cls.get_abstention_prompt(scope_rejection)
            )

        from .policy_resolver import PolicyPrecedenceResolver
        pres = PolicyPrecedenceResolver.resolve_query(q_norm, raw_q, candidates)

        if pres.is_conflicting:
            return GateDecision(
                decision_state=DecisionState.ABSTAIN_CONFLICT,
                rejection_reason=pres.rejection_reason,
                clarification_prompt=pres.clarification_prompt or cls.get_conflict_prompt(pres.rejection_reason)
            )
        if pres.requires_clarification:
            return GateDecision(
                decision_state=DecisionState.ASK_CLARIFICATION,
                rejection_reason=pres.rejection_reason,
                clarification_prompt=pres.clarification_prompt or cls.get_clarification_prompt(pres.rejection_reason)
            )
        if pres.is_unanswerable:
            return GateDecision(
                decision_state=DecisionState.ABSTAIN_UNSUPPORTED,
                rejection_reason=pres.rejection_reason,
                clarification_prompt=pres.clarification_prompt or cls.get_abstention_prompt(pres.rejection_reason)
            )

        return GateDecision(decision_state=DecisionState.ANSWER_SUPPORTED, rejection_reason=None, commitments=pres.commitments)

    @classmethod
    def _detect_unsupported_scope(cls, q_norm: str, raw_q: str) -> Optional[str]:
        has_foreign = any(t in q_norm for t in cls.FOREIGN_TERRITORIES)
        if has_foreign and any(t in q_norm for t in cls.LOGISTICS_TERMS):
            return "international_shipping"

        for domain, tokens in cls.UNSUPPORTED_SERVICES.items():
            matched = False
            for t in tokens:
                if t.isascii() and t.replace(" ", "").isalnum():
                    if re.search(rf"\b{re.escape(t)}\b", q_norm):
                        matched = True
                        break
                elif t in q_norm:
                    matched = True
                    break
            if matched:
                if domain == "tailoring_repair" and any(w in q_norm for w in ["ضمان", "عيب", "صناعه", "مفكوكه", "ديفوه", "تالف"]):
                    continue
                return domain
        return None

    @classmethod
    def check_pre_generation_gate(cls, retrieval_result: Any) -> Optional[PreGenerationGateDecision]:
        """Fails closed on ungrounded, ambiguous, or conflicting states before LLM invocation."""
        if not retrieval_result:
            return PreGenerationGateDecision(
                should_abort=True,
                response_text=cls.get_abstention_prompt("no_candidates_retrieved"),
                status="refused",
                is_refusal=True,
                flagged_reason="no_candidates_retrieved"
            )

        if getattr(retrieval_result, "requires_clarification", False):
            reason = getattr(retrieval_result, "rejection_reason", None) or "clarification_needed"
            prompt = getattr(retrieval_result, "clarification_prompt", None) or cls.get_clarification_prompt(reason)
            return PreGenerationGateDecision(
                should_abort=True, response_text=prompt, status="clarification_required", is_refusal=False, flagged_reason=reason
            )

        if getattr(retrieval_result, "is_conflicting", False):
            reason = getattr(retrieval_result, "rejection_reason", None) or "policy_conflict"
            prompt = getattr(retrieval_result, "clarification_prompt", None) or cls.get_conflict_prompt(reason)
            return PreGenerationGateDecision(
                should_abort=True, response_text=prompt, status="conflict_detected", is_refusal=True,
                escalation_triggered=True, flagged_reason=reason
            )

        if not getattr(retrieval_result, "has_sufficient_evidence", True):
            reason = getattr(retrieval_result, "rejection_reason", None) or "insufficient_evidence"
            return PreGenerationGateDecision(
                should_abort=True, response_text=cls.get_abstention_prompt(reason), status="refused",
                is_refusal=True, flagged_reason=reason
            )

        return None

    @classmethod
    def verify_post_generation(
        cls,
        model_output: str,
        retrieval_result: Any,
        project_id: Optional[UUID] = None
    ) -> str:
        """Validates generated model output against retrieved candidate chunks."""
        if not model_output:
            return ""
        try:
            from .claim_verifier import CommercialClaimVerifier
            is_valid, text, reason = CommercialClaimVerifier.verify_response(
                model_output, retrieval_result, project_id=project_id
            )
            if is_valid:
                return text
            return cls.get_abstention_prompt(reason)
        except Exception:
            return cls.get_abstention_prompt("verification_exception")

    @classmethod
    def get_clarification_prompt(cls, reason: Optional[str]) -> str:
        r = str(reason or "")
        if any(k in r for k in ["delivery_city", "location", "shipping", "regional"]):
            return "يرجى تحديد المحافظة أو المدينة المراد التوصيل إليها بدقة لتأكيد تكلفة الشحن وموعد الوصول المحدد."
        if "return" in r:
            return "يرجى توضيح سبب الاسترجاع وحالة المنتج لمساعدتك في خطوات الإرجاع المعتمدة."
        if "exchange" in r:
            return "يرجى تحديد المقاس أو الموديل المطلوب استبداله وتاريخ الاستلام لمساعدتك بدقة."
        if "order_id" in r:
            return "يرجى تزويدنا برقم الطلب لمراجعة حالته في النظام."
        if "discount" in r or "promo" in r:
            return "يرجى تحديد كود الخصم المراد تفعيله لمراجعة شروط صلاحيته."
        if "payment" in r:
            return "يرجى تحديد طريقة الدفع المفضلة لديك (كاش عند الاستلام، بطاقة بنكية، محفظة إلكترونية)."
        return "يرجى تزويدنا بمزيد من التفاصيل لمساعدتك وتطبيق السياسة المناسبة لطلبك بدقة."

    @classmethod
    def get_conflict_prompt(cls, reason: Optional[str]) -> str:
        return "نظراً لوجود شروط وسياسات متعددة تنطبق على هذا الاستفسار، جاري تحويل طلبك لأحد مسؤولي خدمة العملاء للتأكيد."

    @classmethod
    def get_abstention_prompt(cls, reason: Optional[str]) -> str:
        r = str(reason or "")
        if "international_shipping" in r or "foreign" in r:
            return "عفواً، الشحن متاح حالياً داخل محافظات جمهورية مصر العربية فقط، ولا يتوفر شحن دولي أو لدول الخليج."
        if "physical_pickup" in r:
            return "عفواً، نحن متجر إلكتروني ونقدم خدمة الشحن والتوصيل للمنازل فقط، ولا يتوفر استلام مباشر من المقر أو المخزن."
        if "tailoring_repair" in r:
            return "عفواً، لا تتوفر لدينا خدمات التفصيل أو التعديل أو إصلاح الملابس."
        if "rentals" in r:
            return "عفواً، منتجاتنا متاحة للشراء والبيع فقط، ولا تتوفر لدينا خدمة تأجير الملابس."
        if "secondhand_consignment" in r:
            return "عفواً، جميع منتجاتنا جديدة تماماً من المصنع، ولا نقوم بشراء أو استبدال الملابس المستعملة."
        if "utility_payments" in r:
            return "عفواً، لا نقدم خدمات سداد الفواتير أو الشحن للمرافق العامة والمحافظ."
        if "layaway_reservation" in r:
            return "عفواً، لا يتوفر لدينا نظام الحجز المؤجل أو العربون بدون إتمام عملية الطلب."
        if "subscriptions" in r:
            return "عفواً، لا تتوفر لدينا باقات اشتراكات دورية للملابس حالياً."
        if "non_apparel" in r:
            return "عفواً، المتجر متخصص في الملابس والأزياء العصرية فقط، ولا نوفر منتجات إلكترونية أو عطور."
        return "عفواً، هذه الخدمة أو الاستفسار غير متاح حالياً وفقاً لسياسات المتجر المعتمدة."
