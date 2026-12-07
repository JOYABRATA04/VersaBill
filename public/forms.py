import uuid

from django import forms

from main.models import HotLeadMaster


class ContactEnquiryForm(forms.ModelForm):
    submission_id = forms.UUIDField(initial=uuid.uuid4, widget=forms.HiddenInput)
    consent = forms.BooleanField(
        label="I agree that Minty may use these details to respond to my enquiry.",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    class Meta:
        model = HotLeadMaster
        fields = ("name", "email", "phone", "business", "subject", "message", "consent")
        labels = {
            "name": "Your name",
            "email": "Work email",
            "phone": "Phone number",
            "business": "Business type",
            "subject": "What would you like to discuss?",
            "message": "Your message",
        }
        widgets = {
            "name": forms.TextInput(attrs={
                "class": "form-control form-control-vb", "autocomplete": "name",
                "placeholder": "e.g. Priya Sharma",
            }),
            "email": forms.EmailInput(attrs={
                "class": "form-control form-control-vb", "autocomplete": "email",
                "placeholder": "you@business.com",
            }),
            "phone": forms.TextInput(attrs={
                "class": "form-control form-control-vb", "autocomplete": "tel",
                "placeholder": "Your contact number", "type": "tel",
            }),
            "business": forms.Select(attrs={"class": "form-select form-select-vb"}),
            "subject": forms.Select(attrs={"class": "form-select form-select-vb"}),
            "message": forms.Textarea(attrs={
                "class": "form-control form-control-vb", "rows": 5, "maxlength": 3000,
                "placeholder": "Tell us a little about your business and what you need...",
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, placeholder in (
            ("business", "Select business type"),
            ("subject", "Choose an enquiry type"),
        ):
            field = self.fields[name]
            field.choices = [
                (value, label if value else placeholder) for value, label in field.choices
            ]
