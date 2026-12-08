from django.contrib.admin.apps import AdminConfig


class VersaBillAdminConfig(AdminConfig):
    default_site = "VirsaBill.admin_site.MintyAdminSite"
