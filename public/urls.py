from django.urls import path
from public import views

urlpatterns = [
    path('', views.index, name="home"),
    path('about/', views.about, name="about"),
    path('pricing/', views.pricing, name="pricing"),
    path('contact/', views.contact, name = 'contact'),
    path('privacy-policy/', views.privacy_policy, name = 'privacy_policy'),
    path('terms-of-service/', views.terms_of_service, name = 'terms_of_service'),
]