"""Unit tests for RFC 8785 JSON Canonicalization Scheme (JCS)."""

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from uuid import UUID
import pytest

from app.domains.ai.dispatch.jcs import (
    canonicalize,
    canonical_json,
    canonical_hash,
    JCSTypeError,
    JCSValueError,
)


def test_primitive_types():
    """[Synthetic] Verify serialization of JSON primitive types."""
    assert canonical_json(None) == "null"
    assert canonical_json(True) == "true"
    assert canonical_json(False) == "false"
    assert canonical_json(0) == "0"
    assert canonical_json(-42) == "-42"
    assert canonical_json(1234567890123456) == "1234567890123456"
    assert canonical_json("hello world") == '"hello world"'


# ==============================================================================
# OFFICIAL RFC 8785 SPECIFICATION TEST VECTOR (Verbatim Spec Example)
# ==============================================================================

def test_rfc8785_official_section323_sorting():
    """Official RFC 8785 Section 3.2.3: Sorting Object Keys Vector.
    Provenance: RFC 8785 Section 3.2.3 specification example (verbatim).
    Verifies that keys are sorted by UTF-16 code units (0xD800..0xDFFF surrogate pairs sort before 0xE000..0xFFFF).
    """
    input_obj = {
        "\u20ac": "Euro Sign",
        "\r": "Carriage Return",
        "\n": "Newline",
        "1": "One",
        "\u0080": "Control",
        "\u00f6": "Latin Small Letter O With Diaeresis",
        "\U0001f600": "Grinning Face",
        "\ufb33": "Hebrew Letter Dalet With Dagesh",
    }
    expected = (
        '{"\\n":"Newline","\\r":"Carriage Return","1":"One",'
        '"\u0080":"Control","\u00f6":"Latin Small Letter O With Diaeresis",'
        '"\u20ac":"Euro Sign","\U0001f600":"Grinning Face","\ufb33":"Hebrew Letter Dalet With Dagesh"}'
    )
    assert canonical_json(input_obj) == expected


# ==============================================================================
# SYNTHESIZED SPECIFICATION-RULE TEST VECTORS (RFC 8785 Normative Rules)
# ==============================================================================

def test_rfc8785_rules_section324_string_escaping():
    """Synthesized rule test vector derived from RFC 8785 Section 3.2.4 (String Escaping).
    Provenance: Synthesized tests based on Section 3.2.4 normative escaping rules.
    NOTE: External official RFC 8785 test suite repository remains unverified offline.
    """
    assert canonical_json("a/b") == '"a/b"'
    assert canonical_json("€") == '"€"'
    assert canonical_json("\u0000\u001f") == '"\\u0000\\u001f"'
    assert canonical_json('quote: " and slash: \\') == '"quote: \\" and slash: \\\\"'


def test_rfc8785_rules_section322_numbers():
    """Synthesized rule test vector derived from RFC 8785 Section 3.2.2 (Numbers).
    Provenance: Synthesized tests based on Section 3.2.2 number serialization rules.
    NOTE: External official RFC 8785 test suite repository remains unverified offline.
    """
    assert canonical_json(0.0) == "0"
    assert canonical_json(-0.0) == "0"
    assert canonical_json(1e-6) == "0.000001"
    assert canonical_json(1e-7) == "1e-7"
    assert canonical_json(100000000000000000000.0) == "100000000000000000000"


# ==============================================================================
# SYNTHETIC BOUNDARY TEST VECTORS
# ==============================================================================


def test_ecmascript_number_boundaries():
    """Verify ECMAScript 2015 Number::toString boundaries under RFC 8785."""
    # Negative zero must be serialized as '0'
    assert canonical_json(-0.0) == "0"
    assert canonical_json(0.0) == "0"

    # Decimal format range [1e-6, 1e21)
    assert canonical_json(1e-6) == "0.000001"
    assert canonical_json(-1e-6) == "-0.000001"
    assert canonical_json(1e-5) == "0.00001"
    assert canonical_json(1.25e-6) == "0.00000125"
    assert canonical_json(0.000001) == "0.000001"

    # Integer representation within range
    assert canonical_json(1.0) == "1"
    assert canonical_json(-5.0) == "-5"
    assert canonical_json(100.0) == "100"
    assert canonical_json(1e20) == "100000000000000000000"
    assert canonical_json(-1e20) == "-100000000000000000000"
    assert canonical_json(1.25e20) == "125000000000000000000"

    # Exponential format (< 1e-6 or >= 1e21) without '+' or leading zeros
    assert canonical_json(1e-7) == "1e-7"
    assert canonical_json(-1e-7) == "-1e-7"
    assert canonical_json(1.25e-7) == "1.25e-7"
    assert canonical_json(1e21) == "1e21"
    assert canonical_json(-1e21) == "-1e21"
    assert canonical_json(1.25e21) == "1.25e21"


def test_subnormals_and_extremes():
    """Verify IEEE 754 subnormal and maximum extreme float serialization."""
    assert canonical_json(5e-324) == "5e-324"
    assert canonical_json(2.2250738585072014e-308) == "2.2250738585072014e-308"
    assert canonical_json(1.7976931348623157e308) == "1.7976931348623157e308"
    assert canonical_json(-1.7976931348623157e308) == "-1.7976931348623157e308"


def test_invalid_numbers():
    """Verify rejection of NaN and Infinity."""
    with pytest.raises(JCSValueError):
        canonical_json(float("nan"))
    with pytest.raises(JCSValueError):
        canonical_json(float("inf"))
    with pytest.raises(JCSValueError):
        canonical_json(float("-inf"))
    with pytest.raises(JCSValueError):
        canonical_json(Decimal("NaN"))


def test_string_escaping_and_unicode():
    """Verify string escaping and unescaped UTF-8 preservation."""
    assert canonical_json('"') == '"\\""'
    assert canonical_json("\\") == '"\\\\"'
    assert canonical_json("\n") == '"\\n"'
    assert canonical_json("\t") == '"\\t"'
    assert canonical_json("\x00") == '"\\u0000"'
    assert canonical_json("\x1f") == '"\\u001f"'
    assert canonical_json("مرحبا بك") == '"مرحبا بك"'
    assert canonical_json("القاهرة 40 جنيه") == '"القاهرة 40 جنيه"'
    assert canonical_json("✨🚀") == '"✨🚀"'


def test_surrogate_pairs_and_utf16_sorting():
    """Verify UTF-16 code unit ordering with surrogate pairs (RFC 8785 3.2.3)."""
    # Alphabetical order
    obj = {"c": 3, "a": 1, "b": 2}
    assert canonical_json(obj) == '{"a":1,"b":2,"c":3}'

    # U+10000 surrogate pair (0xD800) sorts BEFORE U+FFFF (0xFFFF)
    surrogate_key = "\U00010000"
    bmp_key = "\uffff"
    weird_obj = {bmp_key: 1, surrogate_key: 2}
    assert canonical_json(weird_obj) == f'{{"{surrogate_key}":2,"{bmp_key}":1}}'


def test_non_string_keys_rejected():
    """Verify non-string dictionary keys raise JCSTypeError."""
    with pytest.raises(JCSTypeError):
        canonical_json({1: "value"})
    with pytest.raises(JCSTypeError):
        canonical_json({("a",): "value"})


def test_arrays_and_nested_structures():
    """Verify array ordering and nested container serialization."""
    assert canonical_json([]) == "[]"
    assert canonical_json([3, 1, 2]) == "[3,1,2]"
    nested = {"z": [{"b": 2, "a": 1}], "a": {"y": None, "x": True}}
    assert canonical_json(nested) == '{"a":{"x":true,"y":null},"z":[{"a":1,"b":2}]}'


def test_domain_preprocessing_separation():
    """Verify separation between pure JCS and domain preprocessing."""
    uid = UUID("12345678-1234-5678-1234-567812345678")
    dt = datetime(2026, 11, 24, 15, 0, 0, tzinfo=timezone.utc)
    dec = Decimal("40.00")

    # With domain preprocessing (default)
    assert canonical_json(uid) == f'"{str(uid)}"'
    assert canonical_json(dt) == f'"{dt.isoformat()}"'
    assert canonical_json(dec) == "40"

    # Without domain preprocessing (pure JCS mode)
    with pytest.raises(JCSTypeError):
        canonical_json(uid, domain_preprocessing=False)
    with pytest.raises(JCSTypeError):
        canonical_json(dt, domain_preprocessing=False)


def test_canonicalize_and_hash():
    """Verify canonicalize returns UTF-8 bytes and canonical_hash is deterministic."""
    data1 = {"id": "txt_101", "version": 1, "payload": "توصيل مجاني"}
    data2 = {"payload": "توصيل مجاني", "version": 1, "id": "txt_101"}

    raw_bytes1 = canonicalize(data1)
    raw_bytes2 = canonicalize(data2)
    assert isinstance(raw_bytes1, bytes)
    assert raw_bytes1 == raw_bytes2

    expected_hash = hashlib.sha256(raw_bytes1).hexdigest()
    assert canonical_hash(data1) == expected_hash
    assert canonical_hash(data2) == expected_hash
