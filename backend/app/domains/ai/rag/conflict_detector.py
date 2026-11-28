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
        if query:
            from .evidence_verifier import normalize_arabic_text
            from .policy_resolver import PolicyPrecedenceResolver
            q_norm = normalize_arabic_text(query)
            pres = PolicyPrecedenceResolver.resolve_query(q_norm, query, candidates)
            if pres.is_conflicting:
                return True

        if not candidates or len(candidates) < 2:
            return False

        policy_candidates = [
            c for c in candidates
            if c.get("source_type") == "policy" or "policy" in str(c.get("title", "")).lower()
        ]
        if len(policy_candidates) < 2:
            return False

        # Group by detected topic / semantic cluster
        by_topic: Dict[str, List[Dict[str, Any]]] = {}
        for c in policy_candidates:
            topic = cls._extract_topic(c)
            by_topic.setdefault(topic, []).append(c)

        for topic, chunks in by_topic.items():
            if len(chunks) < 2:
                continue

            # If documents share a topic, verify if their numeric facts conflict
            if cls._topic_has_numeric_conflict(chunks):
                return True

        return False

    @classmethod
    def _extract_topic(cls, chunk: Dict[str, Any]) -> str:
        """Categorizes chunk into a standardized policy topic."""
        title = (chunk.get("title") or "").lower()
        content = (chunk.get("content") or "").lower()
        combined = f"{title} {content}"

        if any(w in combined for w in ["return window", "فترة الاسترجاع", "14-day", "calendar days", "استرجاع", "ترجيع"]):
            return "return_window"
        if any(w in combined for w in ["size exchange", "تبديل المقاس", "رسوم الاستبدال"]):
            return "size_exchange_fee"
        if any(w in combined for w in ["warranty", "ضمان التصنيع", "فترة الضمان"]):
            return "warranty_guarantee"
        if any(w in combined for w in ["defective", "عيب صناعة", "wrong item"]):
            return "defective_guarantee"
        if any(w in combined for w in ["standard delivery", "تكلفة الشحن", "shipping rate", "مصاريف شحن"]):
            return "shipping_rate"
        if any(w in combined for w in ["free delivery threshold", "شحن مجاني", "subtotal exceeding"]):
            return "free_shipping_threshold"
        if any(w in combined for w in ["same-day", "نفس اليوم"]):
            return "same_day_delivery"

        # Fallback to normalized title
        return re.sub(r"[^\w]", "_", title.strip()) or "general_policy"

    @classmethod
    def _topic_has_numeric_conflict(cls, chunks: List[Dict[str, Any]]) -> bool:
        """
        Checks whether chunks sharing a topic make incompatible numerical assertions
        without differentiating metadata (such as distinct regions or conditions).
        """
        # Collect extracted numbers with their distinguishing scopes
        observations = []
        for c in chunks:
            nums = set(re.findall(r"\b\d+\b", c.get("content", "")))
            if not nums:
                continue
            meta = c.get("metadata_info") or {}
            # Derive distinguishing scope from metadata or content
            scope = cls._extract_scope(c, meta)
            doc_id = str(c.get("document_id", ""))
            observations.append({
                "doc_id": doc_id,
                "nums": nums,
                "scope": scope,
                "title": c.get("title", "")
            })

        if len(observations) < 2:
            return False

        # Compare pairs
        for i in range(len(observations)):
            for j in range(i + 1, len(observations)):
                obs_a = observations[i]
                obs_b = observations[j]

                # If scopes are explicitly distinct (e.g. Cairo vs Upper Egypt), not a conflict
                if obs_a["scope"] and obs_b["scope"] and obs_a["scope"] != obs_b["scope"]:
                    continue

                # If numbers differ and scopes are identical or undefined
                if obs_a["nums"] != obs_b["nums"]:
                    # Intersecting non-identical numbers without distinguishing scope
                    logger.warning(
                        "Cross-document policy conflict identified",
                        doc_a=obs_a["doc_id"],
                        title_a=obs_a["title"],
                        nums_a=list(obs_a["nums"]),
                        doc_b=obs_b["doc_id"],
                        title_b=obs_b["title"],
                        nums_b=list(obs_b["nums"]),
                        scope=obs_a["scope"] or "unscoped"
                    )
                    return True

        return False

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
