"""
Token-aware semantic document chunker for structured and unstructured knowledge.
"""
import re
from typing import List, Dict, Any, Optional
from uuid import UUID


class TextChunk:
    """Represents a bounded segment of an ingested document."""
    def __init__(
        self,
        chunk_index: int,
        content: str,
        token_count: int,
        metadata_info: Optional[Dict[str, Any]] = None
    ):
        self.chunk_index = chunk_index
        self.content = content
        self.token_count = token_count
        self.metadata_info = metadata_info or {}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "chunk_index": self.chunk_index,
            "content": self.content,
            "token_count": self.token_count,
            "metadata_info": self.metadata_info,
        }


class SemanticChunker:
    """
    Splits text into logical, token-bounded chunks preserving paragraph coherence,
    FAQs, and structured product attributes.
    """

    def __init__(
        self,
        target_chunk_tokens: int = 250,
        overlap_tokens: int = 40
    ):
        self.target_tokens = target_chunk_tokens
        self.overlap_tokens = overlap_tokens

    @staticmethod
    def estimate_tokens(text: str) -> int:
        """Estimate token count: ~4 characters per token in Latin/multilingual text."""
        if not text:
            return 0
        words = len(text.split())
        chars = len(text)
        return max(1, int((words * 1.3 + chars / 4.0) / 2))

    def chunk(self, text: str, source_metadata: Optional[Dict[str, Any]] = None) -> List[TextChunk]:
        """Convert raw text into logically ordered TextChunk instances."""
        if not text or not text.strip():
            return []

        # Split by logical blocks (headers, double newlines, FAQ markers)
        blocks = re.split(r"\n{2,}|(?=^#+\s)|(?=^FAQ\b)|(?=^Product:\s)", text, flags=re.MULTILINE)
        blocks = [b.strip() for b in blocks if b.strip()]

        chunks: List[TextChunk] = []
        current_paragraphs: List[str] = []
        current_tokens = 0
        chunk_index = 0

        for block in blocks:
            block_tokens = self.estimate_tokens(block)

            # If a single block exceeds target tokens, break it by sentences
            if block_tokens > self.target_tokens:
                if current_paragraphs:
                    chunk_text = "\n\n".join(current_paragraphs)
                    chunks.append(TextChunk(
                        chunk_index=chunk_index,
                        content=chunk_text,
                        token_count=self.estimate_tokens(chunk_text),
                        metadata_info=dict(source_metadata or {})
                    ))
                    chunk_index += 1
                    current_paragraphs = []
                    current_tokens = 0

                sub_chunks = self._chunk_large_block(block, chunk_index, source_metadata)
                chunks.extend(sub_chunks)
                chunk_index += len(sub_chunks)
                continue

            if current_tokens + block_tokens <= self.target_tokens:
                current_paragraphs.append(block)
                current_tokens += block_tokens
            else:
                # Flush current accumulator
                chunk_text = "\n\n".join(current_paragraphs)
                chunks.append(TextChunk(
                    chunk_index=chunk_index,
                    content=chunk_text,
                    token_count=self.estimate_tokens(chunk_text),
                    metadata_info=dict(source_metadata or {})
                ))
                chunk_index += 1

                # Calculate overlap from the end of current chunk
                overlap_text = self._compute_overlap(chunk_text)
                if overlap_text:
                    current_paragraphs = [overlap_text, block]
                    current_tokens = self.estimate_tokens(overlap_text) + block_tokens
                else:
                    current_paragraphs = [block]
                    current_tokens = block_tokens

        if current_paragraphs:
            chunk_text = "\n\n".join(current_paragraphs)
            chunks.append(TextChunk(
                chunk_index=chunk_index,
                content=chunk_text,
                token_count=self.estimate_tokens(chunk_text),
                metadata_info=dict(source_metadata or {})
            ))

        return chunks

    def _chunk_large_block(
        self,
        block: str,
        start_index: int,
        source_metadata: Optional[Dict[str, Any]]
    ) -> List[TextChunk]:
        """Sub-divide oversized block by sentence or word boundary."""
        sentences = re.split(r"(?<=[.!?؟])\s+", block)
        sub_chunks: List[TextChunk] = []
        sub_acc: List[str] = []
        sub_tokens = 0
        idx = start_index

        for s in sentences:
            stok = self.estimate_tokens(s)
            if sub_tokens + stok <= self.target_tokens:
                sub_acc.append(s)
                sub_tokens += stok
            else:
                if sub_acc:
                    stext = " ".join(sub_acc)
                    sub_chunks.append(TextChunk(
                        chunk_index=idx,
                        content=stext,
                        token_count=self.estimate_tokens(stext),
                        metadata_info=dict(source_metadata or {})
                    ))
                    idx += 1
                sub_acc = [s]
                sub_tokens = stok

        if sub_acc:
            stext = " ".join(sub_acc)
            sub_chunks.append(TextChunk(
                chunk_index=idx,
                content=stext,
                token_count=self.estimate_tokens(stext),
                metadata_info=dict(source_metadata or {})
            ))

        return sub_chunks

    def _compute_overlap(self, text: str) -> str:
        """Returns trailing sentences fitting within overlap_tokens budget."""
        sentences = re.split(r"(?<=[.!?؟])\s+", text)
        if len(sentences) <= 1:
            return ""
        overlap_sentences: List[str] = []
        tok_sum = 0
        for s in reversed(sentences):
            stok = self.estimate_tokens(s)
            if tok_sum + stok <= self.overlap_tokens:
                overlap_sentences.insert(0, s)
                tok_sum += stok
            else:
                break
        return " ".join(overlap_sentences)
