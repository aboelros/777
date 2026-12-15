"""
Policy Conflict Detection Engine for Automio RAG.
Identifies contradictory assertions across documents while recognizing
legitimate regional, tier, or condition distinctions.
"""
import re
from typing import List, Dict, Any, Optional, Set
import structlog

logger = structlog.get_logger(__name__)


class PolicyConflictDetector:
    """
    Evaluates candidate policy chunks for contradictory terms or figures.
    Distinguishes legitimate regional price tiers from genuine policy conflicts.
    """

    # Known differentiating metadata dimensions
    DISTINGUISHING_KEYS = {"region", "governorate", "zone", "tier", "channel", "condition", "destination"}

    @classmethod
    def detect_conflicts(cls, candidates: List[Dict[str, Any]], query: Optional[str] = None) -> bool:
        """
        Scans retrieved candidate chunks and query conditions for unresolved contradictions.
        Returns True if a substantive policy conflict is detected.
        """
        return cls.analyze_conflicts(candidates, query)["is_conflicting"]

    @classmethod
    def analyze_conflicts(cls, candidates: List[Dict[str, Any]], query: Optional[str] = None) -> Dict[str, Any]:
        """
        Scans retrieved candidate chunks for same-domain contradictions with auditable reason.
        """
        if not candidates or len(candidates) < 2:
            return {"is_conflicting": False, "reason": None}

        # Filter out explicitly superseded policies when any active/non-superseded candidate exists
        active_candidates = [
            c for c in candidates
            if (c.get("policy_status") or (c.get("metadata_info") or {}).get("policy_status")) != "superseded"
        ]
        if active_candidates:
            candidates = active_candidates

        if query:
            from .evidence_verifier import normalize_arabic_text
            from .policy_resolver import PolicyPrecedenceResolver
            q_norm = normalize_arabic_text(query)
            pres = PolicyPrecedenceResolver.resolve_query(q_norm, query, candidates)
            if pres.is_conflicting:
                return {"is_conflicting": True, "reason": "PolicyPrecedenceResolver detected unresolved conflict"}

        policy_candidates = [
            c for c in candidates
            if c.get("source_type") == "policy" or "policy" in str(c.get("title", "")).lower()
        ]
        if len(policy_candidates) < 2:
            return {"is_conflicting": False, "reason": None}

        # Group by detected topic / semantic cluster
        by_topic: Dict[str, List[Dict[str, Any]]] = {}
        for c in policy_candidates:
            topic = cls._extract_topic(c)
            by_topic.setdefault(topic, []).append(c)

        for topic, chunks in by_topic.items():
            if len(chunks) < 2:
                continue
            conflict_reason = cls._topic_has_numeric_conflict(chunks, topic)
            if conflict_reason:
                return {"is_conflicting": True, "reason": conflict_reason}

        return {"is_conflicting": False, "reason": None}

    @classmethod
    def _extract_topic(cls, chunk: Dict[str, Any]) -> str:
        """Categorizes chunk into a standardized policy topic without conflating distinct domains."""
        title = (chunk.get("title") or "").lower()
        content = (chunk.get("content") or "").lower()
        # Prefer title first so Exchange Policy isn't misclassified as Return Policy
        if any(w in title for w in ["exchange", "استبدال", "تبديل"]):
            return "exchange_policy"
        if any(w in title for w in ["return", "refund", "استرجاع", "ترجيع"]):
            return "return_policy"
        if any(w in title for w in ["warranty", "ضمان"]):
            return "warranty_policy"
        if any(w in title for w in ["shipping", "delivery", "شحن", "توصيل"]):
            return "shipping_policy"
        if any(w in title for w in ["payment", "دفع"]):
            return "payment_policy"

        combined = f"{title} {content}"
        if any(w in combined for w in ["size exchange", "model exchange", "تبديل المقاس", "رسوم الاستبدال"]):
            return "exchange_policy"
        if any(w in combined for w in ["return window", "return policy", "فترة الاسترجاع", "استرجاع"]):
            return "return_policy"
        if any(w in combined for w in ["warranty", "ضمان التصنيع", "فترة الضمان"]):
            return "warranty_policy"
        if any(w in combined for w in ["standard shipping", "shipping rate", "تكلفة الشحن", "مصاريف شحن"]):
            return "shipping_policy"

        # Missing/ambiguous scope: keep isolated by title so unrelated docs don't falsely conflict
        return re.sub(r"[^\w]", "_", title.strip()) or f"unscoped_{chunk.get('document_id', '')}"

    @classmethod
    def _extract_scoped_claims(cls, text: str, topic: str) -> Dict[str, Set[str]]:
        """Extract unit-qualified numeric claims, ignoring ISO calendar dates."""
        cleaned = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", text.lower())
        claims: Dict[str, Set[str]] = {}
        day_matches = re.findall(r"\b(\d+(?:-\d+)?)\s*(?:-\s*)?(?:calendar\s+|business\s+)?days?\b", cleaned)
        year_matches = re.findall(r"\b(\d+(?:-\d+)?)\s*(?:-\s*)?years?\b", cleaned)
        month_matches = re.findall(r"\b(\d+(?:-\d+)?)\s*(?:-\s*)?months?\b", cleaned)
        egp_matches = re.findall(r"\b(\d+(?:,\d+)?)\s*egp\b", cleaned)
        if day_matches:
            # Distinguish refund processing days from return/exchange window days
            if topic == "return_policy":
                ret_days = re.findall(r"(?:return|within)\s+(\d+(?:-\d+)?)\s*(?:calendar\s+)?days?", cleaned)
                if ret_days:
                    claims["window_days"] = set(ret_days)
            else:
                claims["days"] = set(day_matches)
        if year_matches:
            claims["years"] = set(year_matches)
        if month_matches:
            claims["months"] = set(month_matches)
        if egp_matches:
            claims["egp"] = set(egp_matches)
        return claims

    @classmethod
    def _topic_has_numeric_conflict(cls, chunks: List[Dict[str, Any]], topic: str = "policy") -> Optional[str]:
        """
        Checks whether chunks sharing a topic make incompatible unit-qualified assertions
        without differentiating metadata (such as distinct regions or conditions).
        """
        observations = []
        for c in chunks:
            claims = cls._extract_scoped_claims(c.get("content", ""), topic)
            if not claims:
                continue
            meta = c.get("metadata_info") or {}
            scope = cls._extract_scope(c, meta)
            observations.append({
                "doc_id": str(c.get("document_id", "")),
                "claims": claims,
                "scope": scope,
                "title": c.get("title", ""),
            })

        if len(observations) < 2:
            return None

        for i in range(len(observations)):
            for j in range(i + 1, len(observations)):
                obs_a, obs_b = observations[i], observations[j]
                if obs_a["scope"] and obs_b["scope"] and obs_a["scope"] != obs_b["scope"]:
                    continue
                shared_units = set(obs_a["claims"].keys()) & set(obs_b["claims"].keys())
                for unit in sorted(shared_units):
                    if obs_a["claims"][unit] != obs_b["claims"][unit]:
                        reason = (
                            f"Conflicting {unit} in {topic}: '{obs_a['title']}'={sorted(obs_a['claims'][unit])} "
                            f"vs '{obs_b['title']}'={sorted(obs_b['claims'][unit])}"
                        )
                        logger.warning("Cross-document policy conflict identified", reason=reason)
                        return reason

        return None

    @classmethod
    def _extract_scope(cls, chunk: Dict[str, Any], meta: Dict[str, Any]) -> Optional[str]:
        """Extracts regional or conditional scope from metadata or text."""
        # 1. Direct metadata keys
        for key in cls.DISTINGUISHING_KEYS:
            if key in meta and meta[key]:
                return f"{key}:{meta[key]}".lower()

        # 2. Text heuristics for geographic and conditional scopes
        text_str = f"{chunk.get('title', '')} {chunk.get('content', '')}".lower()
        if any(w in text_str for w in ["cairo", "giza", "قاهرة", "جيزة"]):
            return "region:cairo"
        if any(w in text_str for w in ["alexandria", "delta", "إسكندرية", "الدلتا", "tanta", "mansoura"]):
            return "region:alex_delta"
        if any(w in text_str for w in ["upper egypt", "صعيد", "أسيوط", "أقصر", "أسوان", "luxor", "aswan"]):
            return "region:upper_egypt"
        if any(w in text_str for w in ["red sea", "sinai", "بحر أحمر", "سيناء", "hurghada", "sharm"]):
            return "region:coastal_sinai"
        if any(w in text_str for w in ["gcc", "saudi", "uae", "kuwait", "سعودية", "إمارات", "كويت"]):
            return "region:gcc_international"

        return None
