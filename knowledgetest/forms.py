"""Forms for submitting, building and editing written tests.

``TestSubmissionForm`` parses the JSON answer payload from the quiz page into
a mapping of question number to letter; checking those answers against the
test is left to the view.

``QuestionForm`` is the question-bank editor form. Its ``clean()`` passes the
HTML fields through ``sanitize_member_html`` before its own empty-content
checks, and its hidden ``original_last_updated`` field carries the token for
the stale-edit check made in ``QuestionEditView``.

``TestBuilderForm`` queries the database when instantiated: it adds one
``weight_<code>`` field per ``QuestionCategory``, limited to that category's
count of non-retired questions. ``instructors.views`` uses this form too.
"""

import html
import json
import re

from django import forms
from django.utils.html import strip_tags

from knowledgetest.models import Question, QuestionCategory
from members.models import Member
from utils.security import sanitize_member_html


class TestSubmissionForm(forms.Form):
    answers = forms.CharField(widget=forms.HiddenInput)
    # Optional so that a quiz page opened before the attempt-binding change
    # deploys (or a stale/mismatched id) reaches the view-level "please start
    # the test again" path instead of failing form validation.
    attempt_pk = forms.IntegerField(required=False)

    def clean_answers(self):
        data = self.cleaned_data["answers"]
        try:
            answers = json.loads(data)
        except json.JSONDecodeError:
            raise forms.ValidationError("Invalid answer payload.")
        if not isinstance(answers, dict):
            # Valid JSON but not an object — .items() below would crash with
            # an unhandled AttributeError (500) instead of a form error.
            raise forms.ValidationError("Invalid answer payload.")
        cleaned = {}
        for k, v in answers.items():
            try:
                qnum = int(k)
            except ValueError:
                raise forms.ValidationError(f"Bad question number: {k}")
            if v not in ("A", "B", "C", "D"):
                raise forms.ValidationError(f"Bad choice for Q{qnum}: {v}")
            cleaned[qnum] = v
        return cleaned


_IMG_WITH_SRC_RE = re.compile(
    r"<img\b[^>]*\bsrc\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", re.IGNORECASE
)


def _has_renderable_content(value):
    """True if sanitized HTML ``value`` carries visible content.

    ``strip_tags()`` alone reduces an image-only option (e.g. a diagram
    inserted with TinyMCE) to an empty string, so an ``<img>`` with a
    non-empty ``src`` also counts as content.  The value has already been
    through ``sanitize_member_html`` here, so surviving ``src`` values
    passed the bleach protocol allowlist (http/https).
    """
    if not value:
        return False
    # Decode entities before the text test: ``strip_tags`` leaves ``&nbsp;``
    # as a literal truthy string, but the quiz renderer (quiz.js) treats a
    # non-breaking-space-only option as empty and filters it out — accepting
    # it here would allow an unanswerable correct answer.
    if html.unescape(strip_tags(value)).strip():
        return True
    return any(
        match.group(1).strip("\"'") for match in _IMG_WITH_SRC_RE.finditer(value)
    )


class QuestionForm(forms.ModelForm):
    """Instructor-facing question bank editor form (issue #1193).

    - ``qnum`` is intentionally excluded: it is allocated at insert time and
      never reused (insert-only semantics), so it stays read-only here.
    - ``is_retired``, ``last_updated`` and ``updated_by`` are managed by the
      views, not by this form.
    - Member-supplied HTML fields are sanitized with the club-wide
      ``sanitize_member_html`` bleach allowlist on save (stored-XSS
      convention), matching how other member-authored HTML is handled.
    - ``original_last_updated`` carries the value the form was loaded with so
      the view can perform an atomic stale-edit check (optimistic
      concurrency) before writing.
    """

    # Token for atomic stale-edit detection; hidden and not a model field.
    original_last_updated = forms.DateTimeField(
        required=False,
        widget=forms.HiddenInput,
        help_text=(
            "Internal revision token used to detect concurrent edits; it is "
            "not user-editable content."
        ),
    )

    class Meta:
        model = Question
        fields = [
            "category",
            "question_text",
            "option_a",
            "option_b",
            "option_c",
            "option_d",
            "correct_answer",
            "explanation",
            "media",
        ]

    HTML_FIELDS = [
        "question_text",
        "option_a",
        "option_b",
        "option_c",
        "option_d",
        "explanation",
    ]

    # Option slots beyond the first are optional: questions commonly have
    # two or three answers.  The model fields stay ``blank=False`` (admin and
    # legacy imports keep requiring them); ``clean()`` still rejects a
    # correct_answer that points at an empty option.
    OPTIONAL_OPTION_FIELDS = ["option_b", "option_c", "option_d"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in self.OPTIONAL_OPTION_FIELDS:
            if name in self.fields:
                self.fields[name].required = False

    def clean(self):
        cleaned = super().clean()
        # Sanitize member-supplied HTML before validating so an XSS-only
        # payload cannot pass the "must not be empty" checks.
        for name in self.HTML_FIELDS:
            value = cleaned.get(name)
            if value is not None:
                cleaned[name] = sanitize_member_html(value)

        question_text = cleaned.get("question_text") or ""
        if not html.unescape(strip_tags(question_text)).strip():
            self.add_error("question_text", "Question text is required.")

        answer = cleaned.get("correct_answer")
        if answer:
            option_value = cleaned.get(f"option_{answer.lower()}") or ""
            if not _has_renderable_content(option_value):
                self.add_error(
                    "correct_answer",
                    f"Option {answer} is marked as the correct answer but is "
                    "empty. Populate that option or choose a different "
                    "correct answer.",
                )
        return cleaned


class TestBuilderForm(forms.Form):
    description = forms.CharField(
        label="Test Description",
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "class": "form-control mb-3",
                "placeholder": "e.g. ASK-21 test, Pre-solo written, Duty Officer Responsibilities, etc.",
            }
        ),
        required=False,
        help_text="A short description or title for this test.",
    )
    student = forms.ModelChoiceField(
        queryset=Member.objects.filter(is_active=True).order_by(
            "last_name", "first_name"
        ),
        label="Assign test to",
        required=True,
        error_messages={"required": "Please select a club member to assign this test."},
        widget=forms.Select(
            attrs={"class": "form-select mb-3", "required": "required"}
        ),
        help_text="Select the club member who will take this test",
    )
    pass_percentage = forms.DecimalField(
        max_digits=5,
        decimal_places=2,
        initial=100,
        min_value=0,
        max_value=100,
        label="Pass Percentage",
        help_text="Minimum % score required to pass",
    )
    must_include = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3, "class": "form-control mb-3"}),
        required=False,
        help_text="Q-numbers to force-include (comma/space separated)",
    )

    def __init__(self, *args, **kwargs):
        preset = kwargs.pop("preset", None)
        super().__init__(*args, **kwargs)
        # dynamically add weight field for each category.
        # Retired questions are excluded from the available count so presets
        # cannot request more questions than remain usable (issue #1193).
        # A preset weight above the available count is clamped to it rather
        # than rendering an unselectable initial value; selecting above the
        # available count still fails max_value validation.
        for cat in QuestionCategory.objects.all():
            available = cat.question_set.filter(is_retired=False).count()
            # category_weights is admin-editable JSON, and rows saved before
            # TestPreset.clean_fields() checked it may hold anything: a value that
            # is not an object counts as no weights (issue #1399), and
            # a value inside one that is not a whole number of 0 or more is
            # coerced to 0 rather than raising TypeError in min() or leaving
            # the select with no option chosen.
            weights = preset if isinstance(preset, dict) else {}
            weight = weights.get(cat.code, 0)
            if not isinstance(weight, int) or isinstance(weight, bool) or weight < 0:
                weight = 0
            self.fields[f"weight_{cat.code}"] = forms.IntegerField(
                label=f"{cat.code} ({cat.description})",
                min_value=0,
                max_value=available,
                initial=min(weight, available),
                widget=forms.Select(
                    choices=[(i, i) for i in range(available + 1)],
                    attrs={"class": "form-select mb-2"},
                ),
            )
        # reorder fields: student, pass_percentage, must_include, then weight_*
        from collections import OrderedDict

        ordered_fields = OrderedDict()
        # static order first
        for name in ["student", "pass_percentage", "description", "must_include"]:
            ordered_fields[name] = self.fields.pop(name)
        # then all weight_ fields in sorted order
        weight_keys = sorted(k for k in self.fields if k.startswith("weight_"))
        for key in weight_keys:
            ordered_fields[key] = self.fields.pop(key)
        # reassign to self.fields
        self.fields = ordered_fields
