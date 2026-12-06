from django.contrib.admin.apps import AdminConfig


class VersaBillAdminConfig(AdminConfig):
    default_site = "unfold.sites.UnfoldAdminSite"
