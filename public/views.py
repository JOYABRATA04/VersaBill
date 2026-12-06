from django.shortcuts import render

# Create your views here.

def index(request):
    return render(request, 'public/index.html')

def about(request):
    return render(request, 'public/about.html')

def pricing(request):
    return render(request, 'public/pricing.html')

def contact(request):
    return render(request, 'public/contact.html')

def privacy_policy(request):
    return render(request, 'public/privacy-policy.html')

def terms_of_service(request):
    return render(request, 'public/terms.html')
