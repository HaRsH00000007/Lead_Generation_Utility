"""URL validation, SSRF protection, domain normalisation and email validation."""

from __future__ import annotations

import pytest

from app.constants import EmailType
from app.scraper.validators import (
    UrlValidationError,
    classify_email_type,
    is_disposable,
    is_free_provider,
    is_valid_email,
    normalize_input_url,
    registrable_domain,
    strip_www,
    validate_url,
)


class TestUrlNormalisation:
    def test_adds_scheme_when_missing(self):
        assert normalize_input_url("example.com/foo") == "https://example.com/foo"

    def test_strips_surrounding_noise(self):
        assert normalize_input_url("  <https://example.com>  ") == "https://example.com"

    def test_empty_url_rejected(self):
        with pytest.raises(UrlValidationError):
            normalize_input_url("   ")


class TestSsrfProtection:
    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "javascript:alert(1)",
            "data:text/html,<h1>x</h1>",
            "ftp://example.com/file",
        ],
    )
    def test_dangerous_schemes_rejected(self, url):
        with pytest.raises(UrlValidationError):
            validate_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost/admin",
            "http://127.0.0.1:8000/",
            "http://0.0.0.0/",
            "http://10.0.0.5/internal",
            "http://192.168.1.1/router",
            "http://172.16.4.2/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "http://metadata.google.internal/",
            "http://intranet.local/",
        ],
    )
    def test_private_and_internal_targets_rejected(self, url):
        with pytest.raises(UrlValidationError):
            validate_url(url, resolve_dns=False)

    def test_non_standard_port_rejected(self):
        with pytest.raises(UrlValidationError):
            validate_url("http://example.com:22/", resolve_dns=False)

    def test_public_url_accepted(self):
        result = validate_url("https://www.example.com/team", resolve_dns=False)
        assert result.host == "www.example.com"
        assert result.scheme == "https"

    def test_private_allowed_when_explicitly_enabled(self):
        result = validate_url("http://127.0.0.1:8000/x", allow_private=True, resolve_dns=False)
        assert result.host == "127.0.0.1"


class TestDomainNormalisation:
    @pytest.mark.parametrize(
        "value,expected",
        [
            ("https://www.example.com", "example.com"),
            ("https://example.com/", "example.com"),
            ("https://example.com/about", "example.com"),
            ("https://blog.example.com/contact", "example.com"),
            ("EXAMPLE.COM", "example.com"),
            ("https://www.example.co.uk/team", "example.co.uk"),
            ("https://sub.example.com.au/x", "example.com.au"),
            ("https://deep.sub.example.org", "example.org"),
        ],
    )
    def test_registrable_domain(self, value, expected):
        assert registrable_domain(value) == expected

    def test_all_url_variants_collapse_to_one_domain(self):
        variants = [
            "https://www.example.com",
            "https://example.com/",
            "https://example.com/about",
            "https://example.com/contact",
        ]
        assert len({registrable_domain(v) for v in variants}) == 1

    def test_shared_hosting_keeps_company_label(self):
        # Every customer shares wixsite.com, so it is not a company identity.
        assert registrable_domain("https://acmelaw.wixsite.com/home") == "acmelaw.wixsite.com"

    def test_strip_www(self):
        assert strip_www("www.example.com") == "example.com"
        assert strip_www("www2.example.com") == "example.com"


class TestEmailValidation:
    @pytest.mark.parametrize(
        "email",
        [
            "john.smith@acmelaw.com",
            "j@acmelaw.co.uk",
            "first+tag@mail.acmelaw.org",
            "a_b-c@acme-law.com",
        ],
    )
    def test_valid_emails(self, email):
        assert is_valid_email(email)

    @pytest.mark.parametrize("email", ["john@example.com", "a@yourdomain.com", "b@test.com"])
    def test_reserved_placeholder_domains_rejected(self, email):
        # RFC 2606 placeholders are never real prospects.
        assert not is_valid_email(email)

    @pytest.mark.parametrize(
        "email",
        [
            "",
            "not-an-email",
            "@example.com",
            "user@",
            "user@localhost",
            "user@example",
            "logo@2x.png",
            "user..name@example.com",
            ".user@example.com",
            "user@example..com",
            "user@-example.com",
            "user@example.123",
        ],
    )
    def test_invalid_emails(self, email):
        assert not is_valid_email(email)


class TestEmailClassification:
    @pytest.mark.parametrize(
        "email",
        ["john.smith@company.com", "jsmith@company.com", "maria@company.com", "j.doe2@company.com"],
    )
    def test_personal_business(self, email):
        assert classify_email_type(email) is EmailType.PERSONAL_BUSINESS

    @pytest.mark.parametrize(
        "email",
        [
            "info@company.com",
            "contact@company.com",
            "sales@company.com",
            "support@company.com",
            "hello@company.com",
            "info.chicago@company.com",
            "careers@company.com",
            "noreply@company.com",
        ],
    )
    def test_role_accounts(self, email):
        assert classify_email_type(email) is EmailType.ROLE

    def test_free_provider_detection(self):
        assert is_free_provider("someone@gmail.com")
        assert not is_free_provider("someone@acmelaw.com")

    def test_disposable_detection(self):
        assert is_disposable("x@mailinator.com")
        assert not is_disposable("x@acmelaw.com")
