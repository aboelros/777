"""
Document ingestion, text extraction, format validation, and normalization.
Supports TXT, DOCX, PDF, and structured business knowledge.
"""
import io
import re
import zlib
import zipfile
import hashlib
import xml.etree.ElementTree as ET
from typing import Tuple, Optional, Dict, Any

MAX_DOCUMENT_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
SUPPORTED_EXTENSIONS = {".txt", ".docx", ".pdf"}


class DocumentIngestionError(Exception):
    """Raised when document ingestion fails validation or parsing."""
    pass


class DocumentExtractor:
    """Extracts raw text from heterogeneous document formats safely."""

    @classmethod
    def extract(cls, file_bytes: bytes, filename: str) -> Tuple[str, str, int]:
        """
        Validates and extracts normalized text from supported files.
        Returns (extracted_text, file_type, file_size_bytes).
        """
        if not file_bytes:
            raise DocumentIngestionError("Document file is empty.")

        size = len(file_bytes)
        if size > MAX_DOCUMENT_SIZE_BYTES:
            raise DocumentIngestionError(f"Document exceeds 10MB limit: {size} bytes.")

        ext = ""
        if "." in filename:
            ext = "." + filename.rsplit(".", 1)[-1].lower()

        if ext not in SUPPORTED_EXTENSIONS:
            raise DocumentIngestionError(f"Unsupported file format '{ext}'. Supported: {', '.join(SUPPORTED_EXTENSIONS)}")

        try:
            if ext == ".txt":
                text = cls._extract_txt(file_bytes)
            elif ext == ".docx":
                text = cls._extract_docx(file_bytes)
            elif ext == ".pdf":
                text = cls._extract_pdf(file_bytes)
            else:
                raise DocumentIngestionError(f"Unhandled file type '{ext}'")
        except DocumentIngestionError:
            raise
        except Exception as e:
            raise DocumentIngestionError(f"Malformed or unreadable {ext} document: {str(e)}") from e

        normalized = cls.normalize_text(text)
        if not normalized or len(normalized.strip()) < 5:
            raise DocumentIngestionError("Document contains no readable text content.")

        return normalized, ext.lstrip("."), size

    @staticmethod
    def _extract_txt(b: bytes) -> str:
        for enc in ("utf-8", "utf-8-sig", "latin-1", "cp1252"):
            try:
                return b.decode(enc)
            except UnicodeDecodeError:
                continue
        raise DocumentIngestionError("Unable to decode text file with standard encodings.")

    @staticmethod
    def _extract_docx(b: bytes) -> str:
        if not zipfile.is_zipfile(io.BytesIO(b)):
            raise DocumentIngestionError("Invalid DOCX container: not a valid zip archive.")
        try:
            with zipfile.ZipFile(io.BytesIO(b)) as z:
                if "word/document.xml" not in z.namelist():
                    raise DocumentIngestionError("Invalid DOCX format: missing word/document.xml.")
                xml_content = z.read("word/document.xml")
                root = ET.fromstring(xml_content)
                # Word XML namespaces
                ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                paragraphs = []
                for p in root.findall(".//w:p", ns):
                    texts = [t.text for t in p.findall(".//w:t", ns) if t.text]
                    if texts:
                        paragraphs.append("".join(texts))
                return "\n\n".join(paragraphs)
        except Exception as e:
            raise DocumentIngestionError(f"Corrupted DOCX file: {str(e)}") from e

    @staticmethod
    def _extract_pdf(b: bytes) -> str:
        if not b.startswith(b"%PDF"):
            raise DocumentIngestionError("Invalid PDF header.")

        # Find compressed and uncompressed streams and extract text
        streams = re.findall(b"stream[\r\n]+(.*?)[\r\n]+endstream", b, re.DOTALL)
        extracted_parts = []

        for s in streams:
            decompressed = None
            try:
                decompressed = zlib.decompress(s)
            except Exception:
                decompressed = s

            # Extract text operators: Tj, TJ, and text between parentheses
            # Match (text) Tj or [(t1) 12 (t2)] TJ
            tj_matches = re.findall(rb"\((.*?)\)\s*Tj", decompressed)
            for m in tj_matches:
                try:
                    txt = m.decode("latin-1", errors="ignore")
                    if txt.strip():
                        extracted_parts.append(txt)
                except Exception:
                    pass

            tj_array_matches = re.findall(rb"\[(.*?)\]\s*TJ", decompressed, re.DOTALL)
            for arr in tj_array_matches:
                sub_strings = re.findall(rb"\((.*?)\)", arr)
                line = "".join(ss.decode("latin-1", errors="ignore") for ss in sub_strings)
                if line.strip():
                    extracted_parts.append(line)

        if not extracted_parts:
            # Fallback scan for plain ASCII strings if stream operators were omitted
            plain_lines = [line.decode("latin-1", errors="ignore") for line in b.splitlines() if b"BT" in line or b"ET" in line]
            if not plain_lines:
                raise DocumentIngestionError("No readable text could be extracted from PDF.")
            return "\n".join(plain_lines)

        return "\n".join(extracted_parts)

    @staticmethod
    def normalize_text(text: str) -> str:
        """Strip invisible chars, normalize unicode whitespaces and newlines."""
        if not text:
            return ""
        # Clean control characters except tab and newline
        cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
        # Normalize carriage returns
        cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
        # Collapse multiple spaces and tabs
        cleaned = re.sub(r"[ \t]+", " ", cleaned)
        # Collapse excessive newlines
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        return cleaned.strip()

    @staticmethod
    def compute_hash(text: str) -> str:
        """Compute deterministic SHA-256 hash for deduplication."""
        return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


class BusinessKnowledgeFormatter:
    """Formats structured business entities into canonical documents."""

    @staticmethod
    def format_product(product: Dict[str, Any]) -> str:
        """Formats a catalog product and variants into an authoritative document."""
        lines = [
            f"Product: {product.get('name', 'Unknown')}",
            f"Description: {product.get('description') or 'No description provided.'}",
            f"Base Price: {product.get('price', 'N/A')} {product.get('currency', 'USD')}",
            f"SKU: {product.get('sku', 'N/A')}",
            f"Availability: {'In Stock' if product.get('is_in_stock', True) else 'Out of Stock'}",
        ]
        variants = product.get("variants") or []
        if variants:
            lines.append("Variants:")
            for v in variants:
                v_title = v.get("title", "Standard")
                v_price = v.get("price", product.get("price", "N/A"))
                v_stock = "In Stock" if v.get("is_in_stock", True) else "Out of Stock"
                lines.append(f"  - {v_title}: Price {v_price} {product.get('currency', 'USD')}, Status: {v_stock}")
        return "\n".join(lines)

    @staticmethod
    def format_faq(question: str, answer: str, category: Optional[str] = None) -> str:
        """Formats an FAQ pair into an authoritative knowledge document."""
        cat_str = f" [Category: {category}]" if category else ""
        return f"FAQ{cat_str}\nQuestion: {question.strip()}\nAnswer: {answer.strip()}"

    @staticmethod
    def format_policy(policy_type: str, policy_text: str) -> str:
        """Formats store policy (shipping, returns, refunds) into a document."""
        return f"Store Policy: {policy_type.title()}\n{policy_text.strip()}"
