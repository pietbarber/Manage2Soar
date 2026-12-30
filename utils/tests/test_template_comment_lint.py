"""Regression tests for the multiline inline comment check (issue #1409).

Django renders a ``{# ... #}`` inline comment into the page whenever the
closing ``#}`` is not on the same line, so multiline inline comments are a
leak, not a comment. These tests pin the scanner's accept/reject behaviour
(positive and negative fixtures) and assert the repository's tracked
templates are clean.

Test functions are module-level on purpose: pytest.ini does not set
``python_classes``, so a plain ``*Tests`` class would not be collected.
"""

import subprocess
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
    # An HTML comment without a ``{#`` is unaffected by the check.
    assert scan_text("<!--\nstill a comment\n-->") == []


def test_html_comment_wrapping_broken_inline_comment_rejected():
    # HTML comments are NOT skipped: the malformed inline comment ships in
    # the HTTP response and page source (review finding on #1409), so it is
    # a leak like any other.
    violations = scan_text("<!-- {# a\nb #} -->")
    assert len(violations) == 1
    assert violations[0].line == 1


def test_textarea_html_comment_with_broken_inline_comment_rejected():
    # Inside a <textarea> the "HTML comment" is literal content: the comment
    # delimiters and the whole broken inline comment are visible on the page.
    text = "<textarea><!-- {# developer note\nleaks #} --></textarea>"
    violations = scan_text(text)
    assert len(violations) == 1
    assert violations[0].line == 1


def test_quoted_block_delimiters_in_variable_do_not_mask_leak():
    # ``{{ "{% comment %}" }}`` renders the tag text as data: it must not be
    # seen as a block opener that masks the real multiline leak below it
    # (review finding on #1409). Same for the quoted ``endcomment`` closer.
    text = (
        '{{ "{% comment %}" }}\n'
        "{# developer note\n"
        "leaks #}\n"
        '{{ "{% endcomment %}" }}'
    )
    violations = scan_text(text)
    assert len(violations) == 1
    assert violations[0].line == 2


def test_named_verbatim_block_passes():
    # ``{% verbatim tag %}`` ... ``{% endverbatim tag %}`` is documented
    # Django syntax; its content is literal and must not be flagged.
    text = "{% verbatim example %}\n{# multi\nline #}\n{% endverbatim example %}"
    assert scan_text(text) == []


def test_comment_block_with_note_passes():
    # ``{% comment "note" %}`` with an optional note is documented Django
    # syntax; its content is discarded and must not be flagged.
    text = '{% comment "explains the example" %}\n{# looks broken\nbut is literal #}\n{% endcomment %}'
    assert scan_text(text) == []


def test_tag_inside_single_line_comment_does_not_open_block():
    # The ``{% verbatim %}`` here is inside a well-formed single-line
    # comment token, so it is comment text, not a live tag: a later real
    # multiline leak must still be found (Django consumes the whole token).
    text = "{# note {% verbatim %} #}\n{# real leak\nhere #}"
    violations = scan_text(text)
    assert len(violations) == 1
    assert violations[0].line == 2


def test_violation_after_masked_region_reports_original_line():
    text = "{% comment %}\nmasked\nregion\n{% endcomment %}\n{# broken\n#}"
    violations = scan_text(text)
    assert len(violations) == 1
    assert violations[0].line == 5


def test_tag_string_literal_with_opener_passes():
    # ``{{ "{#" }}`` renders the literal text ``{#`` as data; it is not a
    # comment and must not be flagged.
    assert scan_text('{{ "{#" }}') == []


def test_include_with_hash_in_filename_passes():
    assert scan_text('{% include "a{#b.html" %}') == []


def test_multiple_violations_all_reported():
    # Pins the scan loop's advance-past-opener logic: every violation is
    # reported, and a well-formed single-line comment between two violations
    # does not stop the scan.
    text = "{# broken one\n#}\n{# ok #}\n{# broken two\n#}\n{# broken three\n#}"
    violations = scan_text(text)
    assert [v.line for v in violations] == [1, 4, 6]


def test_violation_around_masked_tag_still_found():
    # Consuming tags/variables as tokens must not hide real violations
    # outside them.
    text = "{% if x %}\n{# broken\n#}\n{% endif %}"
    violations = scan_text(text)
    assert len(violations) == 1
    assert violations[0].line == 2


def test_tag_literal_html_opener_does_not_mask_leak():
    # A ``<!--`` inside a tag/variable literal is rendered as data; it is
    # plain text to the scanner and must not swallow a real multiline leak.
    text = 'x {{ "<!--" }} {# dev note\nspanning #} tail -->'
    violations = scan_text(text)
    assert len(violations) == 1
    assert violations[0].line == 1


def test_fallback_announces_git_failure_with_git_stderr(tmp_path, capsys, monkeypatch):
    # Git installed but failing (bad repo, safe.directory, ...) must not be
    # mislabeled "git unavailable"; the diagnostic carries git's own stderr.
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(
            128, "git", stderr=b"fatal: detected dubious ownership"
        )

    monkeypatch.setattr(template_comment_lint.subprocess, "run", fail)
    (tmp_path / "keep.html").write_text("{# ok #}\n", encoding="utf-8")
    files = tracked_html_files(tmp_path)
    assert files == [tmp_path / "keep.html"]
    err = capsys.readouterr().err
    assert "git ls-files failed" in err
    assert "dubious ownership" in err


def test_fallback_walk_skips_migrations(tmp_path):
    # The non-git fallback mirrors the pre-commit global exclude list, which
    # excludes migrations trees as well.
    mig = tmp_path / "app" / "migrations"
    mig.mkdir(parents=True)
    (mig / "leak.html").write_text("{# broken\n#}\n", encoding="utf-8")
    (tmp_path / "keep.html").write_text("{# ok #}\n", encoding="utf-8")
    files = tracked_html_files(tmp_path)
    assert files == [tmp_path / "keep.html"]


def test_fallback_walk_skips_excluded_trees(tmp_path, capsys):
    # Non-git fallback: roughly mirrors the pre-commit global exclude list.
    # tmp_path is normally not inside a git repository, so git ls-files fails
    # and the walk (with its stderr diagnostic) is the path under test.
    (tmp_path / "keep.html").write_text("{# ok #}\n", encoding="utf-8")
    venv = tmp_path / ".venv" / "lib"
    venv.mkdir(parents=True)
    (venv / "leak.html").write_text("{# broken\n#}\n", encoding="utf-8")
    files = tracked_html_files(tmp_path)
    assert files == [tmp_path / "keep.html"]
    assert "falling back" in capsys.readouterr().err


def test_main_skips_file_missing_from_disk(monkeypatch, tmp_path, capsys):
    # A template in the git index but deleted from the working tree has
    # nothing to scan; main() must warn and skip, not fail the commit.
    missing = tmp_path / "gone.html"
    monkeypatch.setattr(
        template_comment_lint, "tracked_html_files", lambda root: [missing]
    )
    assert template_comment_lint.main() == 0
    assert "not on disk" in capsys.readouterr().err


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


def test_main_exits_one_on_undecodable_template(monkeypatch, tmp_path, capsys):
    # A template that cannot be decoded must fail the scan, not pass silently.
    bad = tmp_path / "binary.html"
    bad.write_bytes(b"{# ok #}\n\x80\x81\n")
    monkeypatch.setattr(template_comment_lint, "tracked_html_files", lambda root: [bad])
    assert template_comment_lint.main() == 1
    assert "cannot read template" in capsys.readouterr().err


def test_main_exits_one_when_no_templates_found(monkeypatch, capsys):
    # A scan that covered nothing must fail loudly: pre-commit only surfaces
    # a hook's output when the hook fails, so exit 0 would be a silent pass.
    monkeypatch.setattr(template_comment_lint, "tracked_html_files", lambda root: [])
    assert template_comment_lint.main() == 1
    assert "no templates found" in capsys.readouterr().err


def test_all_tracked_templates_clean():
    root = Path(__file__).resolve().parent.parent.parent
    files = tracked_html_files(root)
    # An empty file list would make this repo-wide guard pass vacuously.
    assert files, f"no templates found under {root}"
    violations = []
    for path in files:
        if not path.exists():
            # Deleted in the working tree but still in the git index; main()
            # skips such files too, so the test must not crash on them.
            continue
        text = path.read_text(encoding="utf-8")
        for violation in scan_text(text):
            violations.append(f"{path.relative_to(root)}:{violation.line}")
    assert (
        violations == []
    ), "multiline inline comments leak (issue #1409): " + ", ".join(violations)
