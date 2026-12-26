"""URL routes for the written-test app (namespace ``knowledgetest``).

``manage2soar.urls`` includes these at the site root, so the paths carry no
app prefix. The ``quiz-review`` route is served by
``instructors.views.WrittenTestReviewView``; the others by
``knowledgetest.views``.
"""

from django.urls import path

from instructors.views import WrittenTestReviewView

from .views import (
    CreateWrittenTestView,
    InstructorRecentTestsView,
    MemberWrittenTestHistoryView,
    PendingTestsView,
    QuestionBankListView,
    QuestionCreateView,
    QuestionEditView,
    QuestionPreviewFragmentView,
    QuestionRetireToggleView,
    WrittenTestAssignmentDeleteView,
    WrittenTestAttemptDeleteView,
    WrittenTestResultView,
    WrittenTestStartView,
    WrittenTestSubmitView,
)

app_name = "knowledgetest"

urlpatterns = [
    path("create/", CreateWrittenTestView.as_view(), name="create"),
    path("tests/<int:pk>/start/", WrittenTestStartView.as_view(), name="quiz-start"),
    path("tests/<int:pk>/submit/", WrittenTestSubmitView.as_view(), name="quiz-submit"),
    path("attempt/<int:pk>/", WrittenTestResultView.as_view(), name="quiz-result"),
    path(
        "attempt/<int:pk>/delete/",
        WrittenTestAttemptDeleteView.as_view(),
        name="quiz-attempt-delete",
    ),
    path("pending/", PendingTestsView.as_view(), name="quiz-pending"),
    path(
        "history/", MemberWrittenTestHistoryView.as_view(), name="member-test-history"
    ),
    path(
        "instructor/recent/",
        InstructorRecentTestsView.as_view(),
        name="instructor-recent-tests",
    ),
    path(
        "tests/<int:pk>/review/<int:student_pk>/",
        WrittenTestReviewView.as_view(),
        name="quiz-review",
    ),
    path(
        "assignments/<int:pk>/delete/",
        WrittenTestAssignmentDeleteView.as_view(),
        name="assignment-delete",
    ),
    # Question bank management (issue #1193).  Every endpoint is guarded by
    # has_question_bank_management_access inside the view; the fragments are
    # loaded into the editor modal via AJAX.
    path("question-bank/", QuestionBankListView.as_view(), name="question-bank"),
    path(
        "question-bank/new/",
        QuestionCreateView.as_view(),
        name="question-create",
    ),
    path(
        "question-bank/<int:qnum>/preview/",
        QuestionPreviewFragmentView.as_view(),
        name="question-preview",
    ),
    path(
        "question-bank/<int:qnum>/edit/",
        QuestionEditView.as_view(),
        name="question-edit",
    ),
    path(
        "question-bank/<int:qnum>/retire/",
        QuestionRetireToggleView.as_view(),
        name="question-retire",
    ),
]
