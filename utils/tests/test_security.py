"""
Tests for security utility functions.
"""

import pytest
from django.test import RequestFactory

from utils.security import (
    get_safe_redirect_url,
    is_safe_redirect_url,
    sanitize_member_html,
    sanitize_summary_html,
)


@pytest.fixture
def request_factory():
    return RequestFactory()


@pytest.fixture
def mock_request(request_factory):
    """Create a mock request with testserver as host."""
    request = request_factory.get("/")
    request.META["HTTP_HOST"] = "testserver"
    return request


class TestIsSafeRedirectUrl:
    """Tests for is_safe_redirect_url function."""

    def test_none_url_returns_false(self):
        """None URL should return False."""
        assert is_safe_redirect_url(None) is False

    def test_empty_string_returns_false(self):
        """Empty string URL should return False."""
        assert is_safe_redirect_url("") is False

    def test_relative_path_is_safe(self):
        """Relative paths should be safe."""
        assert is_safe_redirect_url("/dashboard") is True
        assert is_safe_redirect_url("/members/profile") is True
        assert is_safe_redirect_url("/") is True

    def test_absolute_url_same_host_is_safe(self, mock_request):
        """Absolute URL with same host should be safe."""
        assert is_safe_redirect_url("http://testserver/dashboard", mock_request) is True
        assert (
            is_safe_redirect_url("https://testserver/dashboard", mock_request) is True
        )

    def test_absolute_url_different_host_is_unsafe(self, mock_request):
        """Absolute URL with different host should be unsafe."""
        assert is_safe_redirect_url("http://evil.com/phishing", mock_request) is False
        assert is_safe_redirect_url("https://evil.com/phishing", mock_request) is False

    def test_javascript_protocol_is_unsafe(self):
        """JavaScript protocol should be unsafe."""
        assert is_safe_redirect_url("javascript:alert(1)") is False

    def test_data_protocol_is_unsafe(self):
        """Data protocol should be unsafe."""
        assert is_safe_redirect_url("data:text/html,<script>alert(1)</script>") is False

    def test_protocol_relative_url_without_request(self):
        """Protocol-relative URL without request should be handled safely."""
        # Without request, these should be rejected as we can't verify the host
        assert is_safe_redirect_url("//evil.com/phishing") is False

    def test_url_with_double_slash_attack(self):
        """URL with double slash (protocol bypass) should be handled."""
        # These are potential XSS vectors
        assert is_safe_redirect_url("//evil.com") is False
        assert is_safe_redirect_url("///evil.com") is False

    def test_no_request_object_rejects_absolute_urls(self):
        """Without request object, absolute URLs should be rejected."""
        assert is_safe_redirect_url("http://testserver/dashboard") is False
        assert is_safe_redirect_url("https://testserver/dashboard") is False

    def test_request_without_get_host_method(self):
        """Request without get_host method should handle gracefully."""
        request = object()  # Object without get_host
        assert is_safe_redirect_url("/dashboard", request) is True
        assert is_safe_redirect_url("http://evil.com", request) is False


class TestGetSafeRedirectUrl:
    """Tests for get_safe_redirect_url function."""

    def test_safe_url_returns_original(self):
        """Safe URL should return the original URL."""
        assert get_safe_redirect_url("/dashboard") == "/dashboard"
        assert get_safe_redirect_url("/members/profile") == "/members/profile"

    def test_unsafe_url_returns_default(self):
        """Unsafe URL should return the default."""
        assert get_safe_redirect_url("http://evil.com/phishing") == "/"
        assert get_safe_redirect_url("javascript:alert(1)") == "/"

    def test_custom_default_is_used(self):
        """Custom default should be used for unsafe URLs."""
        assert get_safe_redirect_url("http://evil.com", default="/login") == "/login"
        assert get_safe_redirect_url("javascript:alert(1)", default="/home") == "/home"

    def test_none_url_returns_default(self):
        """None URL should return default."""
        assert get_safe_redirect_url(None) == "/"
        assert get_safe_redirect_url(None, default="/home") == "/home"

    def test_empty_string_returns_default(self):
        """Empty string should return default."""
        assert get_safe_redirect_url("") == "/"
        assert get_safe_redirect_url("", default="/home") == "/home"

    def test_safe_url_with_request_object(self, mock_request):
        """Safe URL with request should work correctly."""
        assert (
            get_safe_redirect_url("http://testserver/dashboard", request=mock_request)
            == "http://testserver/dashboard"
        )
        assert get_safe_redirect_url("/dashboard", request=mock_request) == "/dashboard"

    def test_unsafe_url_with_request_object(self, mock_request):
        """Unsafe URL with request should return default."""
        assert get_safe_redirect_url("http://evil.com", request=mock_request) == "/"


class TestSecurityEdgeCases:
    """Edge case tests for security functions."""

    def test_url_with_special_characters(self):
        """URLs with special characters should be handled correctly."""
        # URL-encoded characters
        assert is_safe_redirect_url("/dashboard?next=%2Fhome") is True
        assert is_safe_redirect_url("/search?q=test%20query") is True

    def test_url_with_fragments(self):
        """URLs with fragments should be handled correctly."""
        assert is_safe_redirect_url("/page#section") is True
        assert is_safe_redirect_url("/dashboard#top") is True

    def test_url_with_query_params(self):
        """URLs with query parameters should be handled correctly."""
        assert is_safe_redirect_url("/search?q=test&page=2") is True
        assert is_safe_redirect_url("/filter?status=active") is True

    def test_very_long_url(self):
        """Very long URLs should be handled without errors."""
        long_path = "/dashboard/" + "a" * 2000
        assert is_safe_redirect_url(long_path) is True

    def test_unicode_in_url(self):
        """URLs with Unicode characters should be handled."""
        assert is_safe_redirect_url("/member/Müller") is True
        assert is_safe_redirect_url("/search?q=测试") is True


class TestSanitizeMemberHTML:
    """Tests for sanitize_member_html (stored XSS protection for
    member-authored rich text rendered read-only in the UI)."""

    def test_none_and_empty_return_empty_string(self):
        """None/empty input should return an empty string."""
        assert sanitize_member_html(None) == ""
        assert sanitize_member_html("") == ""

    def test_benign_formatting_is_preserved(self):
        """Benign TinyMCE HTML should pass through intact."""
        html = "<p>Oil top-off done.</p><ul><li>Brake wear noted.</li></ul>"
        out = sanitize_member_html(html)
        assert "<p>Oil top-off done.</p>" in out
        assert "<li>Brake wear noted.</li>" in out

    def test_benign_links_and_images_are_preserved(self):
        """First-party and https links/images should survive."""
        out = sanitize_member_html(
            '<a href="https://example.com/aircraft" target="_blank">Aircraft</a>'
            '<img src="/media/uploads/photo.jpg" alt="photo">'
        )
        assert 'href="https://example.com/aircraft"' in out
        assert 'src="/media/uploads/photo.jpg"' in out
        assert 'alt="photo"' in out

    def test_benign_inline_style_is_preserved(self):
        """Allowed inline CSS properties should survive."""
        out = sanitize_member_html(
            '<span style="color: #c00; font-size: 14px">low oil</span>'
        )
        assert "low oil" in out
        assert "color" in out
        assert "font-size" in out

    def test_script_tag_is_removed(self):
        """<script> elements must not survive sanitization."""
        out = sanitize_member_html("<p>ok</p><script>alert('x')</script>")
        assert "<script" not in out
        assert "<p>ok</p>" in out

    def test_event_handler_attributes_are_removed(self):
        """on* event handler attributes must be stripped."""
        out = sanitize_member_html('<img src="x" onerror="alert(1)">')
        assert "onerror" not in out
        assert "<img" in out

    def test_javascript_urls_are_removed(self):
        """javascript: (and other non-http) hrefs must be dropped."""
        out = sanitize_member_html('<a href="javascript:alert(1)">click</a>')
        assert "javascript:" not in out
        assert "click" in out

    def test_data_url_images_are_removed(self):
        """data: image sources must be dropped."""
        out = sanitize_member_html(
            '<img src="data:image/svg+xml;base64,PHN2Zz4=" alt="d">'
        )
        assert "data:" not in out
        assert 'alt="d"' in out

    def test_dangerous_tags_are_removed_but_text_kept(self):
        """iframe/object/form tags are stripped, readable text preserved."""
        out = sanitize_member_html('<iframe src="https://evil.example/x"></iframe>done')
        assert "<iframe" not in out
        assert "done" in out

    def test_dangerous_css_is_removed(self):
        """Disallowed CSS (background shorthand / url()) must be stripped."""
        out = sanitize_member_html(
            '<div style="background: url(https://evil.example/x)">x</div>'
        )
        assert "url(" not in out
        assert "x" in out

    def test_svg_is_removed(self):
        """<svg> elements must not survive sanitization."""
        out = sanitize_member_html('<svg onload="alert(1)"><circle r="4"/></svg>')
        assert "<svg" not in out
        assert "onload" not in out


class TestSanitizeSummaryHTML:
    """Tests for sanitize_summary_html (newsletter summaries, issue #1235)."""

    def test_none_and_empty_return_empty_string(self):
        """None/empty input yields an empty string, not None."""
        assert sanitize_summary_html(None) == ""
        assert sanitize_summary_html("") == ""

    def test_allowed_rich_text_survives(self):
        """Paragraphs, lists, emphasis, and links pass through."""
        out = sanitize_summary_html(
            "<p>Social fly on <strong>Saturday</strong></p>"
            "<ul><li><em>thermals</em></li></ul>"
            '<a href="https://example.com" target="_blank" rel="noopener">link</a>'
        )
        assert "<p>" in out
        assert "<strong>Saturday</strong>" in out
        assert "<li><em>thermals</em></li>" in out
        assert 'href="https://example.com"' in out

    def test_scripts_and_iframes_stripped_with_text_preserved(self):
        """Script/iframe tags are stripped; readable text is kept."""
        out = sanitize_summary_html(
            "<script>alert(1)</script><iframe src='//evil.example'></iframe>done"
        )
        assert "<script" not in out
        assert "<iframe" not in out
        assert "done" in out

    def test_javascript_urls_removed(self):
        """javascript: link targets are dropped, link text kept."""
        out = sanitize_summary_html('<a href="javascript:alert(1)">click</a>')
        assert "javascript:" not in out
        assert "click" in out

    def test_style_and_class_attributes_removed(self):
        """style/class attributes never survive, even on allowed tags."""
        out = sanitize_summary_html('<p style="color:red" class="x">text</p>')
        assert "style=" not in out
        assert "class=" not in out
        assert "text" in out

    def test_tables_reduced_to_text(self):
        """Tables stay outside the allowlist: stripped, content kept."""
        out = sanitize_summary_html("<table><tr><td>cell</td></tr></table>")
        assert "<table" not in out
        assert "cell" in out

    def test_headings_survive(self):
        """Headings h1-h6 are allowed (issue #1374)."""
        out = sanitize_summary_html("<h1>Title</h1><h2>Section</h2><h3>Sub</h3>")
        assert "<h1>Title</h1>" in out
        assert "<h2>Section</h2>" in out
        assert "<h3>Sub</h3>" in out

    def test_images_survive_with_allowed_attributes(self):
        """img tags survive with src/alt/width/height/title (issue #1374)."""
        out = sanitize_summary_html(
            "<img src='https://example.com/a.png' alt='A' width='600' "
            "height='400' title='T'>"
        )
        assert "<img" in out
        assert 'src="https://example.com/a.png"' in out
        assert 'alt="A"' in out
        assert 'width="600"' in out
        assert "height" in out and "title" in out

    def test_relative_image_src_survives(self):
        """Relative (public media) image sources pass the protocol filter."""
        out = sanitize_summary_html("<img src='/media/newsletters/a.png' alt='x'>")
        assert 'src="/media/newsletters/a.png"' in out

    def test_figure_and_figcaption_survive(self):
        out = sanitize_summary_html(
            "<figure><img src='/media/a.png' alt='x'><figcaption>Caption</figcaption></figure>"
        )
        assert "<figure>" in out
        assert "<figcaption>Caption</figcaption>" in out

    def test_img_event_handlers_stripped(self):
        """Event handlers never survive, even on allowed img tags."""
        out = sanitize_summary_html("<img src='/media/a.png' onerror='alert(1)'>")
        assert "<img" in out
        assert "onerror" not in out
        assert "alert" not in out

    def test_img_javascript_src_stripped(self):
        """javascript: image sources are dropped; the tag itself remains."""
        out = sanitize_summary_html("<img src='javascript:alert(1)' alt='x'>")
        assert "javascript:" not in out
        assert "alert" not in out

    def test_img_data_src_stripped(self):
        """data: image sources are dropped (they can carry inline markup)."""
        out = sanitize_summary_html(
            "<img src='data:image/svg+xml;base64,PHN2Zz4=' alt='x'>"
        )
        assert "data:" not in out
        assert "PHN2Zz4" not in out

    def test_img_srcset_stripped(self):
        """srcset is not on the img allowlist and never survives."""
        out = sanitize_summary_html(
            "<img src='/media/a.png' srcset='/media/b.png 2x' alt='x'>"
        )
        assert 'src="/media/a.png"' in out
        assert "srcset" not in out

    def test_uppercase_tags_and_attributes_normalized(self):
        """Uppercase markup is normalized and event handlers still stripped."""
        out = sanitize_summary_html("<IMG SRC='/media/a.png' ONERROR='alert(1)'>")
        assert "<img" in out
        assert 'src="/media/a.png"' in out
        assert "ONERROR" not in out
        assert "onerror" not in out
