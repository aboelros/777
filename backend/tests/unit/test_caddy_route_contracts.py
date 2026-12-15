"""Contract test validating Caddy perimeter routing and private gateway containment."""

from pathlib import Path
import re


def test_caddyfile_blocks_public_gateway_proxy():
    """Verify that caddy/Caddyfile does NOT expose /gateway/* on the public ingress."""
    caddyfile_path = Path(__file__).resolve().parents[3] / "caddy" / "Caddyfile"
    assert caddyfile_path.exists(), "caddy/Caddyfile must exist"
    content = caddyfile_path.read_text(encoding="utf-8")

    # Assert no handle /gateway/* exists
    assert "handle /gateway/*" not in content, "Public /gateway/* reverse proxy must be removed"
    assert "whatsapp-gateway:3000" not in content, "Direct reverse proxy to whatsapp-gateway must not be in Caddyfile"


def test_caddyfile_preserves_required_public_routes():
    """Verify the current host-based API, frontend, and closed admin perimeter."""
    caddyfile_path = Path(__file__).resolve().parents[3] / "caddy" / "Caddyfile"
    content = caddyfile_path.read_text(encoding="utf-8")

    # The API and merchant app use separate hostnames; admin stays default-deny.
    assert re.search(r"handle\s+/health\s*\{", content), "Health check route must exist in Caddyfile"
    api = re.search(r"(?ms)^api\.automio\.online\s*\{(?P<body>.*?)^\}", content)
    app = re.search(r"(?ms)^app\.automio\.online\s*\{(?P<body>.*?)^\}", content)
    admin = re.search(r"(?ms)^admin\.automio\.online\s*\{(?P<body>.*?)^\}", content)
    assert api and "reverse_proxy backend:8000" in api.group("body")
    assert app and "/var/www/frontend" in app.group("body")
    assert admin and re.search(r"respond\s+.*\s403\b", admin.group("body"))
