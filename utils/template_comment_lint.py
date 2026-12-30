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

Known approximation: ``scan_text`` makes a single left-to-right pass that
mirrors where Django's lexer finds token boundaries -- ``{# ... #}``,
``{{ ... }}`` and ``{% ... %}`` tokens never span a newline, while
``{% verbatim %}`` and ``{% comment %}`` blocks do. Both block forms accept
arguments (``{% comment "note" %}``, ``{% verbatim tag %}``). Inside those
two block forms, and inside any same-line tag or variable token, a ``{#`` is
discarded content or literal data Django renders, and is not flagged.

HTML comments are deliberately NOT skipped: a broken inline comment inside
``<!-- ... -->`` still ships in the HTTP response and page source -- and is
literally visible inside ``<textarea>`` -- so it is reported like any other
leak. Ordinary HTML comments without a ``{#`` are unaffected.

Two small divergences from the engine remain (neither occurs in any tracked
template): an unclosed ``{% verbatim %}`` / ``{% comment %}`` block is
treated as open to end-of-file (Django raises TemplateSyntaxError at render
time instead), and a nested same-name block is closed by the first matching
closer.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

# ``{% verbatim %}`` / ``{% comment %}``` open a block whose content is
# literal passthrough or discarded; map each opener to its closer name.
# Arguments on either side (``{% comment "note" %}``,
# ``{% verbatim tag %}`` ... ``{% endverbatim tag %}``) are accepted.
_BLOCK_TAGS = {"verbatim": "endverbatim", "comment": "endcomment"}


class Violation(NamedTuple):
    """One offending ``{#`` occurrence, located in the scanned text."""

    line: int  # 1-based line number of the opening ``{#``
    message: str


def _tag_name(inner: str) -> str:
    """First word of a ``{% ... %}`` tag body.

    Tolerates Django's whitespace-control markers (``{%-`` / `-%}``) and any
    tag arguments; returns "" for an empty body.
    """
    body = inner.strip().lstrip("-").strip()
    return body.split()[0] if body else ""


def scan_text(text: str) -> list[Violation]:
    """Return violations in template source ``text``.

    A ``{#`` is a violation when the matching ``#}`` is not on the same line:
    Django's lexer never matches it as a comment token, so the ``{#``, the
    comment body and any stray ``#}`` later in the file are all rendered into
    the output as plain text. A ``{#`` with no ``#}`` anywhere after it is
    reported as unterminated; both forms leak developer text into the page.

    The scan walks the source left to right, consuming tokens the way
    Django's lexer does, so delimiters inside string literals (``{{
    "{% comment %}" }}``) are data and never open or close a block. Only a
    ``{#`` outside a verbatim/comment block can violate: block content is
    literal or discarded. Violating openers are skipped just past the ``{#``
    because the leaked text is plain text to Django, and real tokens later in
    the file are still lexed.
    """
    violations: list[Violation] = []
    open_blocks: list[str] = []  # open verbatim/comment block names
    pos = 0
    n = len(text)
    while pos < n:
        start = text.find("{", pos)
        if start == -1:
            break
        if text.startswith("{#", start):
            line_end = text.find("\n", start)
            if line_end == -1:
                line_end = n
            closer = text.find("#}", start + 2, line_end)
            if not open_blocks and closer == -1:
                closer_later = text.find("#}", start + 2)
                line_no = text.count("\n", 0, start) + 1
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
            if closer != -1 and not open_blocks:
                # Well-formed single-line comment: Django consumes the whole
                # token, so step past its closer -- a ``{%`` or ``{{`` inside
                # the comment is comment text, not a live tag.
                pos = closer + 2
            else:
                # In-block content and leaking openers are plain text; resume
                # scanning just past the opener.
                pos = start + 2
            continue
        if text.startswith("{{", start):
            # Variable token; a same-line ``}}`` ends it. Its string literals
            # may contain block delimiters, which must not be seen as tags.
            # (No newline found means end-of-file, not "no closer".)
            line_end = text.find("\n", start)
            if line_end == -1:
                line_end = n
            end = text.find("}}", start + 2, line_end)
            pos = end + 2 if end != -1 else start + 2
            continue
        if text.startswith("{%", start):
            # Tag token; a same-line ``%}`` ends it (non-DOTALL, as in the
            # lexer). Track verbatim/comment blocks by tag name so their
            # arguments and whitespace-control markers are tolerated.
            line_end = text.find("\n", start)
            if line_end == -1:
                line_end = n
            end = text.find("%}", start + 2, line_end)
            if end == -1:
                pos = start + 2
                continue
            name = _tag_name(text[start + 2 : end])
            if name in _BLOCK_TAGS:
                open_blocks.append(name)
            elif name == "endverbatim" and "verbatim" in open_blocks:
                open_blocks.remove("verbatim")
            elif name == "endcomment" and "comment" in open_blocks:
                open_blocks.remove("comment")
            pos = end + 2
            continue
        pos = start + 1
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
    except OSError:
        print(
            f"template_comment_lint: git unavailable; falling back to a"
            f" directory walk under {root}",
            file=sys.stderr,
        )
    except subprocess.CalledProcessError as exc:
        # Git is installed but the query failed (bad repo, permissions,
        # safe.directory, ...): surface git's own diagnostic instead of
        # mislabeling the failure "git unavailable".
        stderr = (exc.stderr or b"").decode("utf-8", "replace").strip()
        detail = f": {stderr}" if stderr else ""
        print(
            f"template_comment_lint: git ls-files failed"
            f" (exit {exc.returncode}){detail}; falling back to a"
            f" directory walk under {root}",
            file=sys.stderr,
        )
    else:
        # ``git ls-files -z`` emits raw NUL-separated paths; decode explicitly
        # so results do not depend on the host locale.
        names = out.stdout.decode("utf-8").split("\0")
        return [root / name for name in names if name]
    # Skips vendored/generated trees, roughly mirroring the pre-commit global
    # exclude list. The git path above applies no such skips: a tracked file
    # under these trees would be scanned, not skipped.
    skip = {
        "node_modules",
        ".git",
        "__pycache__",
        "staticfiles",
        "media",
        ".venv",
        "generated_avatars",
        "tinymce",
        "migrations",
    }
    return sorted(
        p
        for p in root.rglob("*.html")
        if not any(part in skip for part in p.relative_to(root).parts)
    )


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
        if not path.exists():
            # ``git ls-files`` reports index entries; a file deleted in the
            # working tree but not staged has nothing on disk to scan.
            # Pre-commit stashes unstaged changes, so this only arises on
            # direct runs; announce the skip rather than failing the commit.
            print(
                f"{_display_name(path, root)}: not on disk; skipped",
                file=sys.stderr,
            )
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(
                f"{_display_name(path, root)}: cannot read template ({exc})",
                file=sys.stderr,
            )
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
