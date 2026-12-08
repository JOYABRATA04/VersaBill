from django.core.exceptions import ValidationError
from unfold.forms import AuthenticationForm
from unfold.sites import UnfoldAdminSite


class MintyAdminAuthenticationForm(AuthenticationForm):
    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not user.is_superuser:
            raise ValidationError(self.error_messages["invalid_login"], code="invalid_login")


class MintyAdminSite(UnfoldAdminSite):
    login_form = MintyAdminAuthenticationForm

    def has_permission(self, request):
        return super().has_permission(request) and request.user.is_superuser
