from django.urls import path

from . import marketing, views

urlpatterns = [
    path("", marketing.marketing_page, {"page": "home"}, name="home"),
    path("about/", marketing.marketing_page, {"page": "about"}, name="about"),
    path("pricing/", marketing.marketing_page, {"page": "pricing"}, name="pricing"),
    path("contact/", views.contact, name="contact"),
    path("privacy-policy/", marketing.marketing_page, {"page": "privacy_policy"}, name="privacy_policy"),
    path("terms-of-service/", marketing.marketing_page, {"page": "terms_of_service"}, name="terms_of_service"),
    path("robots.txt", marketing.robots, name="public_robots"),
    path("sitemap.xml", marketing.sitemap, name="public_sitemap"),
]
