"""Regression tests for auth_cookies module and production cookie flags."""

from unittest.mock import patch
from fastapi import Response

from app.api.v1.auth_cookies import clear_auth_cookies, set_auth_cookies


def test_set_auth_cookies_production_flags():
    """Production auth cookies must be HttpOnly, Secure, and SameSite=none."""
    response = Response()
    with patch("app.api.v1.auth_cookies.settings") as mock_settings:
        mock_settings.ENVIRONMENT = "production"
        mock_settings.ACCESS_TOKEN_EXPIRE_MINUTES = 15
        mock_settings.REFRESH_TOKEN_EXPIRE_DAYS = 30
        set_auth_cookies(response, "acc_tok", "ref_tok")

    set_cookie_headers = response.headers.getlist("set-cookie")
    assert len(set_cookie_headers) == 2
    access_hdr, refresh_hdr = set_cookie_headers
    assert "access_token=\"Bearer acc_tok\"" in access_hdr
    assert "HttpOnly" in access_hdr
    assert "Secure" in access_hdr
    assert "SameSite=none" in access_hdr
    assert "refresh_token=ref_tok" in refresh_hdr
    assert "HttpOnly" in refresh_hdr
    assert "Secure" in refresh_hdr
    assert "SameSite=none" in refresh_hdr


def test_set_auth_cookies_development_flags():
    """Non-production auth cookies use SameSite=lax without Secure."""
    response = Response()
    with patch("app.api.v1.auth_cookies.settings") as mock_settings:
        mock_settings.ENVIRONMENT = "development"
        mock_settings.ACCESS_TOKEN_EXPIRE_MINUTES = 15
        mock_settings.REFRESH_TOKEN_EXPIRE_DAYS = 30
        set_auth_cookies(response, "acc_tok", "ref_tok")

    set_cookie_headers = response.headers.getlist("set-cookie")
    assert len(set_cookie_headers) == 2
    for hdr in set_cookie_headers:
        assert "HttpOnly" in hdr
        assert "SameSite=lax" in hdr
        assert "Secure" not in hdr


def test_clear_auth_cookies_deletes_both():
    """clear_auth_cookies must expire both access_token and refresh_token."""
    response = Response()
    clear_auth_cookies(response)
    set_cookie_headers = response.headers.getlist("set-cookie")
    assert len(set_cookie_headers) == 2
    joined = "\n".join(set_cookie_headers)
    assert "access_token=" in joined
    assert "refresh_token=" in joined
    assert "Max-Age=0" in joined
