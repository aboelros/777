"""
Pytest configuration and test isolation hooks.
Enforces early test environment markers before test collection or execution.
"""
import os
import sys

# Ensure testing flag is established early in test session
# Storage SDKs must never query cloud instance credentials in the test suite.
os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
os.environ["TESTING"] = "true"
os.environ.setdefault("REQUIRE_TEST_DB_EXPLICIT_AUTHORIZATION", "true")
os.environ.setdefault("TEST_DATABASE_URL", "postgresql+asyncpg://aisales:secret@localhost:5432/aisales_test")
os.environ.setdefault("APPROVED_TEST_DATABASE_URL", "postgresql+asyncpg://aisales:secret@localhost:5432/aisales_test")
os.environ.setdefault("ALLOWED_TEST_DATABASES", "aisales_test")
os.environ.setdefault("WHATSAPP_GATEWAY_CALLBACK_SECRET", "test_isolated_wa_callback_secret_32_chars")


def pytest_configure(config):
    """
    Hook called by pytest after command-line options have been parsed.
    Ensures that test mode is recognized across all layers and SQLAlchemy
    mappers are consistently configured.
    """
    os.environ["TESTING"] = "true"
    os.environ.setdefault("REQUIRE_TEST_DB_EXPLICIT_AUTHORIZATION", "true")
    os.environ.setdefault("WHATSAPP_GATEWAY_CALLBACK_SECRET", "test_isolated_wa_callback_secret_32_chars")

    # Pre-import domain models to ensure SQLAlchemy mapper registry resolves cross-domain relationships
    try:
        import app.db.models  # noqa: F401
    except Exception:
        pass
