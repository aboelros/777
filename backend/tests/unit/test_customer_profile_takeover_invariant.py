"""Regression tests for CustomerProfile.extra_data['takeover_version'] invariant."""

from __future__ import annotations

import os
import uuid

_MOCK_TEST_URL = "postgresql+asyncpg://automio_app:mock@localhost:5432/mock_test"
os.environ.setdefault("TEST_DATABASE_URL", _MOCK_TEST_URL)
os.environ.setdefault("APPROVED_TEST_DATABASE_URL", _MOCK_TEST_URL)

import app.main as _app_main  # noqa: F401
from app.domains.customers.models import CustomerProfile, ensure_takeover_version_extra_data
from app.services.dispatch_bridge import extract_takeover_version


def test_ensure_takeover_version_defaults_and_preserves_metadata() -> None:
    assert ensure_takeover_version_extra_data(None) == {"takeover_version": 1}
    assert ensure_takeover_version_extra_data([]) == {"takeover_version": 1}
    assert ensure_takeover_version_extra_data("invalid") == {"takeover_version": 1}
    assert ensure_takeover_version_extra_data({}) == {"takeover_version": 1}
    assert ensure_takeover_version_extra_data({"source": "wa"}) == {
        "source": "wa",
        "takeover_version": 1,
    }
    assert ensure_takeover_version_extra_data({"source": "ig", "takeover_version": 4}) == {
        "source": "ig",
        "takeover_version": 4,
    }
    assert ensure_takeover_version_extra_data({"takeover_version": True}) == {"takeover_version": 1}
    assert ensure_takeover_version_extra_data({"takeover_version": 0}) == {"takeover_version": 1}
    assert ensure_takeover_version_extra_data({"takeover_version": -2}) == {"takeover_version": 1}


def test_customer_profile_constructor_paths_enforce_non_mutable_takeover_version() -> None:
    pid = uuid.uuid4()
    # WebhookProcessor._get_or_create_customer pattern (omits extra_data)
    p1 = CustomerProfile(project_id=pid, customer_id="wa_1", name="Test 1")
    # EnhancedAIService.get_customer_profile pattern (omits extra_data)
    p2 = CustomerProfile(project_id=pid, customer_id="wa_2")

    assert p1.extra_data == {"takeover_version": 1}
    assert p2.extra_data == {"takeover_version": 1}
    assert p1.extra_data is not p2.extra_data
    assert extract_takeover_version(p1.extra_data) == 1

    # Preserves metadata and existing valid version
    p3 = CustomerProfile(
        project_id=pid,
        customer_id="wa_3",
        extra_data={"channel": "meta", "takeover_version": 7},
    )
    assert p3.extra_data == {"channel": "meta", "takeover_version": 7}
    assert extract_takeover_version(p3.extra_data) == 7

    # Normalizes malformed assignment via @validates
    p3.extra_data = ["not-a-dict"]  # type: ignore[assignment]
    assert p3.extra_data == {"takeover_version": 1}
