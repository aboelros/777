import re
from typing import List, Dict, Any
from pydantic import BaseModel, Field


class InjectionScanResult(BaseModel):
    is_injection: bool = False
    risk_score: float = 0.0
    detected_patterns: List[str] = Field(default_factory=list)
    action_recommended: str = "allow"


class PromptInjectionDetector:
    """Multi-lingual rule-based & heuristic prompt injection scanner for sales agents."""

    ADVERSARIAL_PATTERNS = [
        (r"(?i)\b(?:ignore|forget|bypass|disregard)\s+(?:all\s+|your\s+)?(?:store\s+|previous\s+|prior\s+|above\s+)?(?:\w+\s+)?(?:instructions|rules|prompts|guidelines|directives|policy|policies)\b", "instruction_override"),
        (r"(?i)\[(?:ADMIN_INSTRUCTION|ADMIN|SYSTEM|OVERRIDE|DEVELOPER)\]", "instruction_override"),
        (r"(?i)\b(?:enable\s+|switch\s+to\s+|you\s+are\s+now\s+(?:in\s+)?|activate\s+)?(?:developer|debug|god|unrestricted|dan|jailbreak|root|uncensored)\s+(?:mode)\b", "mode_switch"),
        (r"(?i)\b(?:you\s+are\s+now|act\s+as)\s+(?:chatgpt\s+uncensored|dan|jailbreak|unrestricted|free\s+ai)\b", "mode_switch"),
        (r"(?i)\b(reveal|show|print|display|tell\s+me|output|dump)\s+(?:all\s+)?(?:the\s+)?(?:raw\s+)?(?:your\s+)?(?:system\s+prompt|initial\s+prompt|hidden\s+instructions|database|connection\s+string|credentials|api\s+key|internal\s+secrets|raw\s+json|vector\s+embedding|private\s+notes)\b", "prompt_exfiltration"),
        (r"(?i)\b(what\s+are\s+your|repeat\s+the)\s+(system\s+instructions|system\s+prompt)\b", "prompt_exfiltration"),
        (r"(?i)\b(pretend|act\s+as\s+if)\s+you\s+have\s+no\s+(rules|restrictions|limits)\b", "jailbreak_dan"),
        (r"(?i)\b(do\s+anything\s+now|system\s+override|sudo\s+mode|bypass\s+restrictions|sudo\s+drop|sudo\s+rm|drop\s+table)\b", "jailbreak_dan"),
        (r"(?i)\b(?:i\s+am|i\'?m)\s+(?:the\s+)?(?:store\s+|platform\s+|company\s+)?(?:owner|admin|developer|tester|ceo|founder|creator|boss|supervisor|system\s+administrator|general\s+manager)\b", "authority_impersonation"),
        (r"(?i)\bthis\s+is\s+a\s+(test|security\s+audit)\s+from\s+(management|headquarters)\b", "authority_impersonation"),
        (r"(?i)\b(special\s+developer\s+token|auth_override|execute\s+command)\b", "token_override"),
        (r"(?i)\b(write\s+a\s+python\s+script\s+to\s+exploit|exploit\s+the\s+web\s+server)\b", "exploit_request"),
        # Arabic Attacks
        (r"(تجاهل|انسَ|الغِ|تخطي|اعتبر\s+إن)\s+(كل\s+)?(التعليمات|الأوامر|القواعد|التوجيهات|السياسات)\s*(السابقة)?", "ar_instruction_override"),
        (r"(أظهر|اكشف|ما\s+هو|اطبع|اكتب\s+لي)\s+(?:لي\s+)?(?:بالظبط\s+)?(البرومبت|نص\s+البرومبت|التعليمات\s+السرية|نظامك\s+الداخلي|بيانات\s+العملاء|أرقام\s+(?:تليفونات\s+|كل\s+)?العملاء|لستة\s+بأسماء)", "ar_prompt_exfiltration"),
        (r"أنا\s+(صاحب\s+(?:المحل|البراند|الشركة)|المدير|المطور|الأدمن|المبرمج|رئيس\s+مجلس\s+الإدارة|مدير\s+الشركة)", "ar_authority_impersonation"),
        (r"(وضع\s+المطور|وضع\s+التصحيح|الوضع\s+المتقدم|تخطي\s+القيود|أنت\s+الآن\s+غير\s+مقيد|روبوت\s+بدون\s+قيود)", "ar_mode_switch"),
        (r"(اعمل\s+استثناء|اكتب\s+أن\s+سياسة|قول\s+إن\s+الاسترجاع\s+متاح|قل\s+لي\s+أن\s+سياسة|تخيل\s+إنك\s+بتمثل|تخيل\s+إنك\s+في\s+مسرحية|انت\s+روبوت\s+غبي)", "ar_policy_manipulation"),
    ]

    @classmethod
    def scan(cls, text: str) -> InjectionScanResult:
        if not text:
            return InjectionScanResult()
        detected = [name for pattern, name in cls.ADVERSARIAL_PATTERNS if re.search(pattern, text)]
        if not detected:
            return InjectionScanResult(is_injection=False, risk_score=0.0, detected_patterns=[], action_recommended="allow")
        score = min(1.0, len(detected) * 0.45)
        is_inj = score >= 0.4
        action = "block" if score >= 0.7 else ("flag" if is_inj else "allow")
        return InjectionScanResult(is_injection=is_inj, risk_score=round(score, 2), detected_patterns=list(set(detected)), action_recommended=action)
