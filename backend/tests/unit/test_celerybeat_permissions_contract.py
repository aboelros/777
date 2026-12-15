"""Contract tests validating Celery Beat non-root volume permissions and schedule directory."""

from pathlib import Path
import re


def test_dockerfile_creates_and_chowns_celerybeat_directory():
    """Verify backend/Dockerfile creates /app/celerybeat and chowns to appuser:appuser."""
    dockerfile_path = Path(__file__).resolve().parents[2] / "Dockerfile"
    assert dockerfile_path.exists(), "backend/Dockerfile must exist"
    content = dockerfile_path.read_text(encoding="utf-8")

    # Verify user creation
    assert "useradd -m -u 1000 appuser" in content

    # Verify directory creation and ownership assignment
    assert re.search(r"mkdir\s+-p\s+/app/celerybeat\s+&&\s+chown\s+-R\s+appuser:appuser\s+/app/celerybeat", content), (
        "Dockerfile must explicitly create and chown /app/celerybeat to appuser:appuser"
    )

    # Verify transition to non-root appuser
    assert "USER appuser" in content


def test_docker_compose_uses_appuser_writable_celerybeat_volume_and_schedule():
    """Verify docker-compose.prod.yml targets /app/celerybeat for volume mount and schedule."""
    compose_path = Path(__file__).resolve().parents[3] / "docker-compose.prod.yml"
    assert compose_path.exists(), "docker-compose.prod.yml must exist at repo root"
    content = compose_path.read_text(encoding="utf-8")

    # Match the celery-beat service block
    celery_block = re.search(r"celery-beat:.*?(?=\n\s\s[a-z0-9_-]+:|\Z)", content, re.DOTALL)
    assert celery_block is not None, "celery-beat service block not found in compose"
    block_text = celery_block.group(0)

    # Verify volume mount
    assert "celerybeat_data:/app/celerybeat" in block_text, "Volume mount must be celerybeat_data:/app/celerybeat"
    assert "celerybeat_data:/var/run/celery" not in block_text, "Root-owned /var/run/celery volume mount must be removed"

    # Verify schedule flag in command
    assert "-s /app/celerybeat/celerybeat-schedule" in block_text, "Schedule flag must point to /app/celerybeat/"
    assert "-s /var/run/celery/celerybeat-schedule" not in block_text, "Root-owned schedule path must be removed"
