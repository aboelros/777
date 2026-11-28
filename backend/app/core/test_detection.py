"""
Test execution detection utilities for database isolation guards.
"""

import os
import sys
from typing import Tuple


def detect_test_execution(settings_obj=None) -> Tuple[bool, str]:
    """Detect whether test execution is active across multiple indicators."""
    if settings_obj is not None:
        if getattr(settings_obj, "TESTING", False):
            return True, "settings.TESTING is True"
        if getattr(settings_obj, "TESTING_MODE", False):
            return True, "settings.TESTING_MODE is True"
    else:
        from .config import settings
        if settings.TESTING:
            return True, "settings.TESTING is True"
        if settings.TESTING_MODE:
            return True, "settings.TESTING_MODE is True"

    env_testing = os.getenv("TESTING", "").strip().lower()
    if env_testing in ("true", "1", "yes"):
        return True, "TESTING environment variable is set"
    if "PYTEST_CURRENT_TEST" in os.environ:
        return True, "PYTEST_CURRENT_TEST environment variable is set"
    if "pytest" in sys.modules:
        return True, "'pytest' module is loaded in sys.modules"
    if any("pytest" in os.path.basename(arg).lower() for arg in sys.argv):
        return True, "pytest detected in command line arguments"
    return False, "Not in test mode"
