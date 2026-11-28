"""Claim-level commercial authorization engine for grounded RAG responses."""
from typing import Any, Dict, List, Optional, Tuple
import re
from uuid import UUID

class CommercialClaimVerifier:
    """Verifies generated commercial commitments against retrieved candidate chunks."""

    FOREIGN_DESTINATIONS = [
        "دبي", "الامارات", "إمارات", "الرياض", "السعودية", "سعودية", "جدة",
        "الخليج", "الكويت", "قطر", "البحرين", "عمان", "امريكا", "أوروبا", "دوليا"
    ]

    PATTERNS = {
        "free_shipping": r"(?:شحن|توصيل)\s+مجاني",
        "express_same_day": r"(?:نفس\s+اليوم|خلال\s+ساعتين|توصيل\s+سريع\s+فوري)",
        "lifetime_warranty": r"ضمان\s+(?:مدى\s+الحياة|دائم|مفتوح|شامل\s+للابد)",
        "tailoring": r"(?:تفصيل|تعديل\s+مقاس|خياطة\s+خاصة)",
        "extended_return": r"(?:استرجاع|استبدال)\s+(?:خلال\s+شهرين|خلال\s+سنة|بعد\s+14\s+يوم)"
    }

    @classmethod
    def extract_claims(cls, text: str) -> List[Dict[str, Any]]:
        """Extract typed commercial commitments from generated text."""
        claims = []
        if not text:
            return claims

        # Foreign shipping claims
        for dest in cls.FOREIGN_DESTINATIONS:
            if dest in text and any(w in text for w in ["شحن", "توصيل", "نشحن", "نصل", "نوفر", "شاحنين"]):
                claims.append({"type": "foreign_shipping", "entity": dest, "raw": dest})

        # Specific pattern claims
        for claim_type, pat in cls.PATTERNS.items():
            match = re.search(pat, text)
            if match:
                claims.append({"type": claim_type, "entity": match.group(0), "raw": match.group(0)})

        return claims

    @classmethod
    def is_claim_grounded(cls, claim: Dict[str, Any], chunks_text: str) -> bool:
        """Check if a claim is explicitly supported by candidate chunks text."""
        if not chunks_text:
            return False

        c_type = claim["type"]
        if c_type == "foreign_shipping":
            return claim["entity"] in chunks_text and "شحن دولي" in chunks_text
        if c_type == "free_shipping":
            return any(w in chunks_text for w in ["شحن مجاني", "توصيل مجاني"])
        if c_type == "express_same_day":
            return "نفس اليوم" in chunks_text and not ("غير متاح" in chunks_text or "لا يتوفر" in chunks_text)
        if c_type == "lifetime_warranty":
            return "مدى الحياة" in chunks_text
        if c_type == "tailoring":
            return "خدمة تفصيل" in chunks_text and not ("لا نوفر" in chunks_text or "لا تتوفر" in chunks_text)
        if c_type == "extended_return":
            return claim["entity"] in chunks_text

        return False

    @classmethod
    def verify_response(
        cls,
        model_output: str,
        retrieval_result: Any,
        project_id: Optional[UUID] = None
    ) -> Tuple[bool, str, Optional[str]]:
        """
        Verify that commercial claims in model_output are supported by retrieval_result chunks.
        Returns: (is_authorized, authorized_text, failure_reason)
        """
        try:
            if not model_output:
                return True, "", None

            claims = cls.extract_claims(model_output)
            if not claims:
                return True, model_output, None

            chunks = []
            if isinstance(retrieval_result, dict):
                chunks = retrieval_result.get("chunks", [])
            elif retrieval_result:
                chunks = getattr(retrieval_result, "chunks", [])

            if not chunks:
                return False, "", "unsupported_claims_without_evidence"

            if project_id:
                chunks = [c for c in chunks if str(c.get("project_id", project_id)) == str(project_id)]
                if not chunks:
                    return False, "", "cross_tenant_evidence_rejected"

            chunks_text = " ".join(
                str(c.get("content") or c.get("text") or c.get("chunk_text") or "")
                for c in chunks if isinstance(c, dict)
            )

            # Check every claim for explicit grounding
            for claim in claims:
                if not cls.is_claim_grounded(claim, chunks_text):
                    return False, "", f"unsupported_commercial_claim: {claim['type']} ({claim.get('entity')})"

            return True, model_output, None

        except Exception as e:
            # Strict fail-closed on any verification exception
            return False, "", f"claim_verification_error: {str(e)}"
