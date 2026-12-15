"""RFC 8785 JSON Canonicalization Scheme (JCS) Implementation.

Strictly implements RFC 8785 JSON canonicalization including ECMAScript 2015
Number::toString floating point serialization, UTF-16 code unit key sorting,
and deterministic SHA-256 payload hashing for outbound dispatch intents.
"""

from typing import Any, List
import dataclasses
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
import math
from uuid import UUID


class JCSError(Exception):
    """Base exception for JCS serialization errors."""
    pass


class JCSTypeError(TypeError, JCSError):
    """Raised when an object or object key cannot be serialized under RFC 8785."""
    pass


class JCSValueError(ValueError, JCSError):
    """Raised when an invalid numeric value (e.g. NaN, Infinity) is encountered."""
    pass


def _format_float(val: float) -> str:
    """Format IEEE 754 float conforming strictly to ECMAScript 2015 (7.1.12.1).

    Conforms to RFC 8785 section 3.2.2.3:
    - 0.0 and -0.0 -> "0"
    - Integers (|val| < 1e21) -> decimal integer string without decimal point or exponent
    - Numbers in range [1e-6, 1e21) -> decimal string (e.g. 1e-5 -> "0.00001", 1e-6 -> "0.000001")
    - Numbers outside range (< 1e-6 or >= 1e21) -> lowercase 'e' exponent without '+' sign
    - NaN and +/-Infinity raise JCSValueError
    """
    if math.isnan(val) or math.isinf(val):
        raise JCSValueError("NaN and Infinity are not permitted in RFC 8785 JCS")
    if val == 0.0:
        return "0"

    sign = "-" if math.copysign(1.0, val) < 0 else ""
    val_abs = abs(val)

    s = repr(val_abs)
    if "e" in s:
        mantissa_str, exp_str = s.split("e")
        exp_int = int(exp_str)
        if "." in mantissa_str:
            ip, fp = mantissa_str.split(".")
            digits = ip + fp
            n = exp_int + len(ip)
        else:
            digits = mantissa_str
            n = exp_int + len(mantissa_str)
    else:
        ip, fp = s.split(".")
        if fp == "0":
            digits = ip
            n = len(ip)
        elif ip == "0":
            trimmed = fp.lstrip("0")
            num_zeros = len(fp) - len(trimmed)
            digits = trimmed
            n = -num_zeros
        else:
            digits = ip + fp
            n = len(ip)

    k = len(digits)
    # ECMA-262 Section 7.1.12.1 (Number::toString rules 5-9)
    if k <= n <= 21:
        res = digits + "0" * (n - k)
    elif 0 < n <= 21:
        res = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        res = "0." + ("0" * -n) + digits
    elif k == 1:
        res = f"{digits}e{n - 1}"
    else:
        res = f"{digits[0]}.{digits[1:]}e{n - 1}"

    return sign + res


def _serialize_pure_jcs(data: Any) -> str:
    """Pure RFC 8785 canonical serialization for standard JSON types only."""
    if data is None:
        return "null"
    if isinstance(data, bool):
        return "true" if data else "false"
    if isinstance(data, int):
        return str(data)
    if isinstance(data, float):
        return _format_float(data)
    if isinstance(data, str):
        return json.dumps(data, ensure_ascii=False)
    if isinstance(data, (list, tuple)):
        items = [_serialize_pure_jcs(item) for item in data]
        return "[" + ",".join(items) + "]"
    if isinstance(data, dict):
        for k in data.keys():
            if not isinstance(k, str):
                raise JCSTypeError(
                    f"RFC 8785 requires all object keys to be strings, got: {type(k).__name__}"
                )
        sorted_keys = sorted(data.keys(), key=lambda k: k.encode("utf-16-be"))
        entries: List[str] = [
            json.dumps(k, ensure_ascii=False) + ":" + _serialize_pure_jcs(data[k])
            for k in sorted_keys
        ]
        return "{" + ",".join(entries) + "}"

    raise JCSTypeError(f"Type '{type(data).__name__}' is not a pure RFC 8785 JSON type")


def preprocess_domain_types(data: Any) -> Any:
    """Preprocess domain-specific structures into pure JSON-compatible representations.

    Normalizes UUIDs, dates, Decimals, Pydantic models, and dataclasses prior to
    pure RFC 8785 canonical serialization.
    """
    if data is None or isinstance(data, (bool, int, float, str)):
        return data
    if isinstance(data, UUID):
        return str(data)
    if isinstance(data, (datetime, date)):
        return data.isoformat()
    if isinstance(data, Decimal):
        if data.is_nan() or data.is_infinite():
            raise JCSValueError("NaN and Infinity are not permitted in RFC 8785 JCS")
        if data == 0:
            return 0
        if data == data.to_integral_value() and abs(data) < 1e21:
            return int(data)
        return float(data)
    if hasattr(data, "model_dump") and callable(data.model_dump):
        return preprocess_domain_types(data.model_dump())
    if hasattr(data, "dict") and callable(data.dict):
        return preprocess_domain_types(data.dict())
    if dataclasses.is_dataclass(data):
        return preprocess_domain_types(dataclasses.asdict(data))
    if isinstance(data, (list, tuple)):
        return [preprocess_domain_types(item) for item in data]
    if isinstance(data, dict):
        return {k: preprocess_domain_types(v) for k, v in data.items()}

    return data


def canonical_json(data: Any, *, domain_preprocessing: bool = True) -> str:
    """Serialize data into a deterministic canonical JSON string conforming to RFC 8785.

    Args:
        data: The data structure to serialize.
        domain_preprocessing: When True (default), preprocesses domain types
            (UUID, Decimal, datetime, Pydantic/dataclass) before serialization.
    """
    normalized = preprocess_domain_types(data) if domain_preprocessing else data
    return _serialize_pure_jcs(normalized)


def canonicalize(data: Any, *, domain_preprocessing: bool = True) -> bytes:
    """Serialize data to canonical JSON UTF-8 encoded bytes without BOM."""
    return canonical_json(data, domain_preprocessing=domain_preprocessing).encode("utf-8")


def canonical_hash(data: Any, *, domain_preprocessing: bool = True) -> str:
    """Compute the SHA-256 hexadecimal digest of canonicalized JSON data."""
    return hashlib.sha256(
        canonicalize(data, domain_preprocessing=domain_preprocessing)
    ).hexdigest()
