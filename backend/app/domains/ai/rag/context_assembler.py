"""
Context Assembly Engine for RAG responses.
Bounds context tokens, prevents duplication, and enforces evidence attribution.
"""
from typing import List, Optional, Dict, Any
from .schemas import RetrievalResult, KnowledgeChunk


class AssembledContext:
    """Formatted evidence payload ready for injection into AI system prompts."""
    def __init__(
        self,
        formatted_prompt_section: str,
        token_count: int,
        source_count: int,
        is_conflicting: bool = False
    ):
        self.formatted_prompt_section = formatted_prompt_section
        self.token_count = token_count
        self.source_count = source_count
        self.is_conflicting = is_conflicting


class ContextAssembler:
    """
    Selects, formats, and budgets retrieved knowledge chunks for AI prompt injection.
    """

    def __init__(self, max_context_tokens: int = 1200):
        self.max_tokens = max_context_tokens

    def assemble(self, retrieval: RetrievalResult) -> AssembledContext:
        """Assembles ranked chunks into a bounded XML-delimited evidence block."""
        if not retrieval.has_sufficient_evidence or not retrieval.chunks:
            return AssembledContext(
                formatted_prompt_section="",
                token_count=0,
                source_count=0,
                is_conflicting=False
            )

        budget_remaining = self.max_tokens
        used_chunks: List[KnowledgeChunk] = []
        seen_texts = set()

        for chunk in retrieval.chunks:
            clean_text = chunk.text.strip()
            # Duplicate text elimination
            if clean_text in seen_texts:
                continue

            chunk_tokens = chunk.token_estimate or max(1, len(clean_text) // 4)
            if chunk_tokens <= budget_remaining:
                used_chunks.append(chunk)
                seen_texts.add(clean_text)
                budget_remaining -= chunk_tokens
            else:
                # If budget reached, stop adding more chunks
                break

        if not used_chunks:
            return AssembledContext(
                formatted_prompt_section="",
                token_count=0,
                source_count=0,
                is_conflicting=False
            )

        # Build formatted evidence blocks
        blocks = []
        for c in used_chunks:
            url_part = f" ({c.source_url})" if c.source_url else ""
            block = f"[Source: {c.title}{url_part}]\n{c.text}"
            blocks.append(block)

        evidence_body = "\n\n".join(blocks)
        total_tokens = self.max_tokens - budget_remaining

        if retrieval.is_conflicting:
            warning = (
                "[ATTENTION: Retrieved sources contain conflicting information. "
                "Do not make unauthorized assumptions; state the conflicting terms or escalate to staff.]\n\n"
            )
            evidence_body = warning + evidence_body

        return AssembledContext(
            formatted_prompt_section=evidence_body,
            token_count=total_tokens,
            source_count=len(retrieval.sources),
            is_conflicting=retrieval.is_conflicting
        )
