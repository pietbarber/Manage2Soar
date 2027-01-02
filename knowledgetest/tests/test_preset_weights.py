"""Preset category weights that are not an object of whole numbers (issue #1399)."""

import pytest
from django.contrib.admin.sites import site
from django.core.exceptions import ValidationError
from django.urls import reverse

from knowledgetest.forms import TestBuilderForm
from knowledgetest.models import Question, QuestionCategory, TestPreset
from members.models import Member
from siteconfig.models import MembershipStatus

NOT_OBJECTS = [["GF", 3], "GF", 3, True, None]


@pytest.fixture
def category(db):
    category, _ = QuestionCategory.objects.get_or_create(
        code="GF", defaults={"description": "Ground Fundamentals"}
    )
    for number in range(5):
        Question.objects.create(
            qnum=9300 + number,
            category=category,
            question_text=f"Question {number}?",
            option_a="A",
            option_b="B",
            option_c="C",
            option_d="D",
            correct_answer="A",
        )
    return category


@pytest.fixture
def instructor(db):
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    instructor = Member.objects.create_user(
        username="weights-instructor",
        membership_status="Full Member",
        instructor=True,
    )
    # Member.save schedules _sync_groups via transaction.on_commit, which
    # never fires inside the tests' rolled-back transaction, so sync the
    # legacy instructor flag's group (and its can_record_instruction
    # permission) explicitly or the builder views return 403.
    instructor._sync_groups()
    return instructor


@pytest.mark.parametrize("weights", NOT_OBJECTS)
def test_builder_form_reads_weights_that_are_not_an_object_as_none(category, weights):
    form = TestBuilderForm(preset=weights)

    assert form.fields["weight_GF"].initial == 0


def test_builder_form_still_reads_an_object(category):
    assert TestBuilderForm(preset={"GF": 3}).fields["weight_GF"].initial == 3


@pytest.mark.parametrize("weights", [["GF", 3], "GF", 3])
def test_builder_page_opens_for_a_preset_whose_weights_are_not_an_object(
    client, instructor, category, weights
):
    TestPreset.objects.create(name="Broken", category_weights=weights)
    client.force_login(instructor)

    response = client.get(
        reverse("instructors:create-written-test"), {"preset": "Broken"}
    )

    assert response.status_code == 200
    assert response.context["form"].fields["weight_GF"].initial == 0


@pytest.mark.parametrize("weights", NOT_OBJECTS)
def test_clean_refuses_weights_that_are_not_an_object(db, weights):
    preset = TestPreset(name="Broken", category_weights=weights)

    with pytest.raises(ValidationError) as refused:
        preset.full_clean()

    messages = refused.value.message_dict["category_weights"]
    if weights is None:
        # The field itself refuses null, and the check is not made twice.
        assert messages == ["This field cannot be null."]
    else:
        assert len(messages) == 1
        assert messages[0].startswith("Enter a JSON object")


@pytest.mark.parametrize("weight", ["3", 2.5, -1, True, None, [1]])
def test_clean_refuses_a_count_that_is_not_a_whole_number_of_0_or_more(db, weight):
    preset = TestPreset(name="Broken", category_weights={"GF": weight, "OK": 2})

    with pytest.raises(ValidationError) as refused:
        preset.full_clean()

    (message,) = refused.value.message_dict["category_weights"]
    assert "GF" in message
    assert "OK" not in message


@pytest.mark.parametrize("weights", [{"GF": 0}, {"GF": 3, "RULES": 7}])
def test_clean_accepts_an_object_of_whole_numbers(db, weights):
    TestPreset(name="Fine", category_weights=weights).full_clean()


@pytest.mark.parametrize(
    "weights,total",
    [
        ({"GF": 3, "RULES": 7}, 10),
        ({"GF": 3, "RULES": "7", "X": True, "Y": None}, 3),
        ({"GF": -5, "RULES": 3}, 3),
        (["GF", 3], 0),
        ("GF", 0),
        (3, 0),
        (None, 0),
    ],
)
def test_total_questions_counts_only_whole_numbers(weights, total):
    assert TestPreset(category_weights=weights).get_total_questions() == total


@pytest.mark.parametrize("weights", [["GF", 3], "GF", {"GF": "3"}, {"GF": 2}])
def test_admin_lists_and_opens_a_preset_whatever_its_weights(client, category, weights):
    """A row with bad weights can be opened in the admin to correct it."""
    preset = TestPreset.objects.create(name="Any", category_weights=weights)
    admin_user = Member.objects.create_superuser(
        username="weights-admin", password="x", email="a@example.com"
    )
    client.force_login(admin_user)

    listing = client.get(reverse("admin:knowledgetest_testpreset_changelist"))
    change = client.get(
        reverse("admin:knowledgetest_testpreset_change", args=[preset.pk])
    )

    assert listing.status_code == 200
    assert change.status_code == 200
    shown = site._registry[TestPreset].formatted_weights(preset)
    assert ("Ground Fundamentals (GF): 2" in shown) == (weights == {"GF": 2})


def test_admin_form_refuses_weights_that_are_not_an_object(client, category):
    admin_user = Member.objects.create_superuser(
        username="weights-admin", password="x", email="a@example.com"
    )
    client.force_login(admin_user)

    response = client.post(
        reverse("admin:knowledgetest_testpreset_add"),
        {
            "name": "Broken",
            "description": "",
            "category_weights": '["GF", 3]',
            "is_active": "on",
            "sort_order": "100",
        },
    )

    assert response.status_code == 200
    assert "Enter a JSON object" in response.content.decode()
    assert not TestPreset.objects.filter(name="Broken").exists()


@pytest.mark.parametrize(
    "weights", [["GF", 3], "GF", {"GF": "3"}, {"GF": 2.5}, {"GF": -1}, {"GF": True}]
)
def test_admin_list_edits_save_although_a_row_holds_bad_weights(
    client, category, weights
):
    """The list's inline edits use a form without the weights field."""
    bad = TestPreset.objects.create(name="Bad", category_weights=weights, sort_order=1)
    good = TestPreset.objects.create(
        name="Good", category_weights={"GF": 2}, sort_order=2
    )
    TestPreset.objects.exclude(pk__in=[bad.pk, good.pk]).delete()
    admin_user = Member.objects.create_superuser(
        username="weights-admin", password="x", email="a@example.com"
    )
    client.force_login(admin_user)

    response = client.post(
        reverse("admin:knowledgetest_testpreset_changelist"),
        {
            "form-TOTAL_FORMS": "2",
            "form-INITIAL_FORMS": "2",
            "form-MIN_NUM_FORMS": "0",
            "form-MAX_NUM_FORMS": "1000",
            "form-0-id": str(bad.pk),
            "form-0-is_active": "on",
            "form-0-sort_order": "1",
            "form-1-id": str(good.pk),
            "form-1-is_active": "on",
            "form-1-sort_order": "7",
            "_save": "Save",
        },
    )

    assert response.status_code == 302
    good.refresh_from_db()
    bad.refresh_from_db()
    assert good.sort_order == 7
    assert bad.category_weights == weights


def test_admin_form_shows_one_message_when_the_field_itself_is_refused(
    client, category
):
    """A value the form field refuses is not checked a second time."""
    preset = TestPreset.objects.create(name="Old", category_weights=["GF", 3])
    admin_user = Member.objects.create_superuser(
        username="weights-admin", password="x", email="a@example.com"
    )
    client.force_login(admin_user)

    response = client.post(
        reverse("admin:knowledgetest_testpreset_change", args=[preset.pk]),
        {
            "name": "Old",
            "description": "",
            "category_weights": "{}",
            "is_active": "on",
            "sort_order": "100",
        },
    )

    assert response.status_code == 200
    errors = response.context["adminform"].form.errors["category_weights"]
    assert errors == ["This field is required."]


def test_full_clean_reports_the_weights_with_another_field_at_fault(db):
    preset = TestPreset(name="", category_weights=["GF", 3])

    with pytest.raises(ValidationError) as refused:
        preset.full_clean()

    assert set(refused.value.message_dict) == {"name", "category_weights"}


def test_full_clean_skips_the_weights_when_the_field_is_excluded(db):
    TestPreset(name="Skip", category_weights=["GF", 3]).full_clean(
        exclude=["category_weights"]
    )


@pytest.mark.parametrize("code", ["{x}", "<b>GF</b>", "{0}"])
def test_admin_shows_a_category_code_as_typed(client, category, code):
    """A code is data: braces are not a format field, a tag is not markup."""
    preset = TestPreset.objects.create(name="Odd code", category_weights={code: 2})
    admin_user = Member.objects.create_superuser(
        username="weights-admin", password="x", email="a@example.com"
    )
    client.force_login(admin_user)

    change = client.get(
        reverse("admin:knowledgetest_testpreset_change", args=[preset.pk])
    )

    assert change.status_code == 200
    shown = str(site._registry[TestPreset].formatted_weights(preset))
    assert "<b>" not in shown
    assert ("{x}" in shown) == (code == "{x}")
    assert shown.endswith(": 2")


def test_admin_separates_categories_with_a_line_break(category):
    QuestionCategory.objects.get_or_create(
        code="RULES", defaults={"description": "Rules"}
    )
    preset = TestPreset(name="Two", category_weights={"GF": 2, "RULES": 3})

    shown = str(site._registry[TestPreset].formatted_weights(preset))

    assert shown == "Ground Fundamentals (GF): 2<br>Rules (RULES): 3"


@pytest.mark.parametrize("weights", [["GF", 3], "GF", 3])
def test_the_other_builder_page_opens_for_such_a_preset_too(
    client, instructor, category, weights
):
    TestPreset.objects.create(name="Broken", category_weights=weights)
    client.force_login(instructor)

    response = client.get(reverse("knowledgetest:create"), {"preset": "Broken"})

    assert response.status_code == 200
    assert response.context["form"].fields["weight_GF"].initial == 0


def test_admin_distribution_leaves_out_a_count_that_is_true(category):
    preset = TestPreset(name="Flag", category_weights={"GF": True, "RULES": 2})

    shown = str(site._registry[TestPreset].formatted_weights(preset))

    assert "(GF)" not in shown
    assert "(RULES): 2" in shown


@pytest.mark.parametrize("weight", ["3", True, 2.5, None, -1])
def test_builder_form_reads_a_count_that_is_not_a_whole_number_as_none(
    category, weight
):
    form = TestBuilderForm(preset={"GF": weight})

    assert form.fields["weight_GF"].initial == 0
