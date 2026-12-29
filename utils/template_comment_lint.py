"""Static check for multiline Django inline comments (issue #1409).

Django's inline comment syntax ``{# ... #}`` does not span newlines: the
template lexer only matches a comment token when the closing ``#}`` is on the
same line, so a comment wrapped over several lines is emitted into the rendered
HTML verbatim and its developer text becomes visible on the page. Multiline
developer comments must therefore use the block form
``{% comment %} ... {% endcomment %}``.

This module is the repository's guard against that regression. It is pure
standard library (no Django import) so the ``check-template-comments``
pre-commit hook can run it with only a system ``python3``, and it is
importable so the regression tests in
``utils/tests/test_template_comment_lint.py`` can feed it fixture strings.
Run directly (``python3 utils/template_comment_lint.py``) it scans every
git-tracked ``*.html`` template and exits nonzero on any violation.

Known approximation: regions Django treats as literal -- ``{% verbatim %}``
blocks, ``{% comment %}`` blocks and HTML comments -- are masked out before
scanning, so a ``{#`` that only *looks* broken inside them is not flagged.
Inside ``{% comment %}`` blocks and HTML comments the content never reaches
the rendered page as developer commentary, so masking is exact; inside
``{% verbatim %}`` the passthrough is intentional template text rather than
a comment, so there is nothing to flag either.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

# Regions whose contents are literal to the template engine and must not be
# scanned for inline comments. Non-greedy so adjacent blocks mask
# independently; DOTALL so blocks may span lines.
_LITERAL_REGION_RES = (
    re.compile(r"\{%\s*verbatim\s*%\}.*?\{%\s*endverbatim\s*%\}", re.DOTALL),
    re.compile(r"\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}", re.DOTALL),
    # HTML comments are invisible in the rendered page even when they contain
    # a broken inline comment (Django emits them as plain text), so they are
    # not leaks and must not be flagged.
    re.compile(r"<!--.*?-->", re.DOTALL),
)


class Violation(NamedTuple):
    """One offending ``{#`` occurrence, located in the scanned text."""

    line: int  # 1-based line number of the opening ``{#``
    message: str


def _mask_literal_regions(text: str) -> str:
    """Blank out verbatim/comment/HTML-comment regions, keeping newlines.

    Replacing each masked region character-by-character (newlines preserved)
    keeps every remaining offset -- and therefore every reported line number --
    aligned with the original text.
    """
    for pattern in _LITERAL_REGION_RES:
        text = pattern.sub(
            lambda m: "".join("\n" if ch == "\n" else " " for ch in m.group(0)),
            text,
        )
    return text


def scan_text(text: str) -> list[Violation]:
    """Return violations in template source ``text``.

    A ``{#`` is a violation when the matching ``#}`` is not on the same line:
    Django's lexer never matches it as a comment token, so the ``{#``, the
    comment body and any stray ``#}`` later in the file are all rendered into
    the output as plain text. A ``{#`` with no ``#}`` anywhere after it is
    reported as unterminated; both forms leak developer text into the page.
    """
    masked = _mask_literal_regions(text)
    violations: list[Violation] = []
    pos = 0
    while (start := masked.find("{#", pos)) != -1:
        line_end = masked.find("\n", start)
        if line_end == -1:
            line_end = len(masked)
        line_no = masked.count("\n", 0, start) + 1
        if masked.find("#}", start + 2, line_end) != -1:
            # Valid single-line inline comment.
            pos = start + 2
            continue
        closer_later = masked.find("#}", line_end)
        if closer_later == -1:
            violations.append(
                Violation(
                    line=line_no,
                    message="unterminated inline comment '{#' (no closing '#}');"
                    " it renders into the page verbatim",
                )
            )
        else:
            violations.append(
                Violation(
                    line=line_no,
                    message="multiline inline comment '{# ... #}'; Django does not"
                    " match inline comments across newlines, so it renders into the"
                    " page -- use {% comment %} ... {% endcomment %}",
                )
            )
        # Advance past the opener only: a later well-formed single-line
        # comment on another line is still evaluated on its own.
        pos = start + 2
    return violations


def tracked_html_files(root: Path) -> list[Path]:
    """Git-tracked ``*.html`` files under ``root``.

    Falls back to a directory walk (skipping vendored/generated trees and
    user-uploaded media) when the checkout is not a git repository, so the
    module also works from an sdist-style tree. The fallback announces itself
    on stderr: it can mask git problems, so it must not be silent.
    """
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.html"],
            cwd=root,
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        print(
            f"template_comment_lint: git unavailable; falling back to a"
            f" directory walk under {root}",
            file=sys.stderr,
        )
        skip = {"node_modules", ".git", "__pycache__", "staticfiles", "media"}
        return sorted(
            p
            for p in root.rglob("*.html")
            if not any(part in skip for part in p.relative_to(root).parts)
        )
    # ``git ls-files -z`` emits raw NUL-separated paths; decode explicitly so
    # results do not depend on the host locale.
    names = out.stdout.decode("utf-8").split("\0")
    return [root / name for name in names if name]


def _display_name(path: Path, root: Path) -> Path:
    """Path relative to ``root`` when possible, else as given (test support)."""
    try:
        return path.relative_to(root)
    except ValueError:
        return path


def main() -> int:
    """CLI entry point: scan tracked templates, exit 1 on violations.

    Exits 1 also when no templates were found at all: a scan that covered
    nothing must not report a silent pass, because pre-commit only surfaces
    a hook's output when the hook fails.
    """
    root = Path(__file__).resolve().parent.parent
    files = tracked_html_files(root)
    if not files:
        print(
            "template_comment_lint: no templates found under "
            f"{root} -- is this the repository root?",
            file=sys.stderr,
        )
        return 1
    failed = False
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"{_display_name(path, root)}: cannot read template ({exc})")
            failed = True
            continue
        for violation in scan_text(text):
            print(f"{_display_name(path, root)}:{violation.line}: {violation.message}")
            failed = True
    if failed:
        print(
            "\nMultiline inline comments leak into rendered HTML (issue #1409)."
            " Use {% comment %} ... {% endcomment %} for comments that span lines.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
