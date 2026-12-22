from django.core.exceptions import ValidationError
from django.urls import path
from unfold.forms import AuthenticationForm
from unfold.sites import UnfoldAdminSite


class MintyAdminAuthenticationForm(AuthenticationForm):
    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not user.is_superuser:
            raise ValidationError(self.error_messages["invalid_login"], code="invalid_login")


class MintyAdminSite(UnfoldAdminSite):
    login_form = MintyAdminAuthenticationForm

    def get_urls(self):
        from main.admin_pos_logs import pos_logs

        return [path("pos-logs/", self.admin_view(pos_logs), name="pos_logs"), *super().get_urls()]

    def has_permission(self, request):
        return super().has_permission(request) and request.user.is_superuser
