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


class TestAssetFilenamesAreNotEmails:
    """Regression: responsive-image filenames were being stored as leads.

    Every string below was actually extracted and written to a CSV during the
    accounting benchmark. They come from WordPress-style responsive variants,
    where the plugin appends a size suffix *after* the density marker - the one
    shape the original rule could not see.
    """

    #: Verbatim from the accounting run's leads table.
    MEASURED_FALSE_POSITIVES = [
        "logos-all@2x-1.png",
        "logos-all@2x-1-1024x111.png",
        "logos-all@2x-1-300x33.png",
        "logos-all@2x-1-768x83.png",
        "logos-mobile@2x-300x135.png",
        "asset-3@300x-1-1024x951.webp",
        "asset-3@300x-1-1536x1427.webp",
        "asset-3@300x-1-300x279.webp",
        "asset-3@300x-1-484x450.webp",
        "group-570@2x-2-pifrfv3tpoplglj3p5yka20hwpgl933vsnqgtwjti0.png",
        "group-571@2x-1-rihhl73floifwpb4jcn9v.png",
        "nimbl_illustration_type@2x-1024x1024.webp",
        # A cache-busted variant whose filename extension is not the last
        # label: ".bv" is a real ccTLD, so the tail-only rule missed these.
        "group-574@2x-1-rihhl65lu71phl4spu071ph4xsnzidokej2ldkkhce.png.bv",
        "group-571@2x-1-rihhl73floifwpb4jcn9v26oayir50upl91iew5atg.png.bv",
        "group-570@2x-2-rihhl65lics0vlt8w9m56hgok93zbe8xwzim2ai2oe.png.bv",
    ]

    @pytest.mark.parametrize("email", MEASURED_FALSE_POSITIVES)
    def test_measured_false_positives_are_rejected(self, email):
        assert not is_valid_email(email)

    @pytest.mark.parametrize(
        "email",
        [
            "logo@2x.png", "icon@3x.svg", "banner@2x.avif", "sprite@1x.gif",
            "photo@2x-768x83.jpeg", "hero@2x-1.ico", "doc@2x-1.pdf",
            "bundle@2x-1.js", "styles@2x.css", "font@2x-1.woff2",
            "img@2x.tiff", "clip@2x-1.mp4", "data@2x.json", "map@2x-1.xml",
        ],
    )
    def test_every_asset_extension_family_is_rejected(self, email):
        assert not is_valid_email(email)

    @pytest.mark.parametrize(
        "email",
        [
            # Density markers as the whole domain, with no extension left.
            "logo@2x", "logo@300x",
        ],
    )
    def test_bare_density_markers_are_rejected(self, email):
        assert not is_valid_email(email)

    @pytest.mark.parametrize(
        "email",
        [
            # Real addresses that merely *look* like the rejected shapes. The
            # rules must be narrow enough to leave every one of these alone.
            "info@2xtechnology.com",
            "max2x@firm.com",
            "hello@x2.io",
            "sales@360imaging.com",
            "contact@3m.com",
            "x@ico-partners.com",
            "team@pixel4x.dev",
            "claus.frank@getsix.pl",
            "john@halebrooks-demo.com",
            "png@designstudio.com",
            "webp.support@imagelab.co.uk",
            "svg@svgator.com",
            # "js" and "json" are plausible subdomain labels; only image
            # extensions are treated as filename evidence mid-domain.
            "hello@js.example.com",
            "ops@json.example.org",
        ],
    )
    def test_legitimate_lookalikes_are_kept(self, email):
        assert is_valid_email(email)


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
