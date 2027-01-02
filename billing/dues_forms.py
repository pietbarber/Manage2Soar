"""The month and income account picker for the Monthly Dues page."""

from datetime import date

from django import forms

from billing.dues import default_dues_account, recent_months
from billing.ledger_services import member_books_live
from billing.models import Account


class DuesMonthForm(forms.Form):
    """Which month to charge, and the income account once the books are live."""

    month = forms.TypedChoiceField(coerce=date.fromisoformat)
    book_account = forms.ModelChoiceField(
        queryset=Account.objects.none(), label="Income account"
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        months = recent_months()
        self.fields["month"].choices = [
            (month.isoformat(), f"{month:%B %Y}") for month in months
        ]
        self.fields["month"].initial = months[0].isoformat()
        if member_books_live():
            field = self.fields["book_account"]
            field.queryset = Account.objects.filter(
                is_active=True, type=Account.Type.INCOME
            )
            field.initial = default_dues_account()
        else:
            del self.fields["book_account"]
