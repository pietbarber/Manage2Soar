"""Regression tests for the multiline inline comment check (issue #1409).

Django renders a ``{# ... #}`` inline comment into the page whenever the
closing ``#}`` is not on the same line, so multiline inline comments are a
leak, not a comment. These tests pin the scanner's accept/reject behaviour
(positive and negative fixtures) and assert the repository's tracked
templates are clean.

Test functions are module-level on purpose: pytest.ini does not set
``python_classes``, so a plain ``*Tests`` class would not be collected.
"""

from pathlib import Path

from utils import template_comment_lint
from utils.template_comment_lint import scan_text, tracked_html_files


def test_single_line_inline_comment_passes():
    assert scan_text("<p>{# ok #}</p>") == []


def test_two_single_line_comments_on_one_line_pass():
    assert scan_text("{# a #} body {# b #}") == []


def test_multiline_inline_comment_rejected():
    violations = scan_text("{# one\ntwo #}\n<p>body</p>")
    assert len(violations) == 1
    assert violations[0].line == 1
    assert "multiline inline comment" in violations[0].message


def test_indented_multiline_inline_comment_rejected():
    text = (
        "<div>\n    {# leads the card, above the viewer.\n       more text #}\n</div>"
    )
    violations = scan_text(text)
    assert len(violations) == 1
    assert violations[0].line == 2


def test_unclosed_inline_comment_rejected():
    violations = scan_text("<p>{# forgot to close the comment</p>")
    assert len(violations) == 1
    assert "unterminated" in violations[0].message


def test_block_comment_with_lookalike_content_passes():
    # The block form is the sanctioned replacement; its literal content may
    # contain anything, including text that looks like a broken inline comment.
    text = "{% comment %}\n{# looks broken\nbut is literal content #}\n{% endcomment %}"
    assert scan_text(text) == []


def test_verbatim_block_with_lookalike_content_passes():
    text = "{% verbatim %}\n{# multi\nline #}\n{% endverbatim %}"
    assert scan_text(text) == []


def test_multiline_html_comment_passes():
    # HTML comments are invisible in the rendered page, so they are not leaks.
    assert scan_text("<!--\nstill a comment\n-->") == []


def test_html_comment_wrapping_broken_inline_comment_passes():
    # Django emits the whole region as plain text; the browser hides it
    # inside the HTML comment, so nothing leaks to the rendered interface.
    assert scan_text("<!-- {# a\nb #} -->") == []


def test_violation_after_masked_region_reports_original_line():
    text = "{% comment %}\nmasked\nregion\n{% endcomment %}\n{# broken\n#}"
    violations = scan_text(text)
    assert len(violations) == 1
    assert violations[0].line == 5


def test_main_exits_one_on_violation(monkeypatch, tmp_path, capsys):
    # Pin the hook's contract: main() -- the entry point the pre-commit hook
    # runs -- must translate violations into a nonzero exit code.
    bad = tmp_path / "bad.html"
    bad.write_text("{# broken\ncomment #}\n", encoding="utf-8")
    monkeypatch.setattr(template_comment_lint, "tracked_html_files", lambda root: [bad])
    assert template_comment_lint.main() == 1
    assert "bad.html:1" in capsys.readouterr().out


def test_main_exits_zero_when_all_clean(monkeypatch, tmp_path, capsys):
    good = tmp_path / "good.html"
    good.write_text("{# fine #}\n", encoding="utf-8")
    monkeypatch.setattr(
        template_comment_lint, "tracked_html_files", lambda root: [good]
    )
    assert template_comment_lint.main() == 0
    assert "bad" not in capsys.readouterr().out


def test_main_exits_one_when_no_templates_found(monkeypatch, capsys):
    # A scan that covered nothing must fail loudly: pre-commit only surfaces
    # a hook's output when the hook fails, so exit 0 would be a silent pass.
    monkeypatch.setattr(template_comment_lint, "tracked_html_files", lambda root: [])
    assert template_comment_lint.main() == 1
    assert "no templates found" in capsys.readouterr().err


def test_all_tracked_templates_clean():
    root = Path(__file__).resolve().parent.parent.parent
    violations = []
    for path in tracked_html_files(root):
        text = path.read_text(encoding="utf-8")
        for violation in scan_text(text):
            violations.append(f"{path.relative_to(root)}:{violation.line}")
    assert (
        violations == []
    ), "multiline inline comments leak (issue #1409): " + ", ".join(violations)
