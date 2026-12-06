
from django.contrib import messages
from django.db.models import Max
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render

from .models import MenuCategoryMaster
from .access_control import has_permission


# =========================================================
# CATEGORY ICON DETECTION
# =========================================================

def get_category_icon(category_name):
    """
    Automatically detect a Bootstrap icon from the category name.
    No AI or external API required.
    """

    name = category_name.lower().strip()

    icon_rules = {
        "bi-egg-fried": [
            "noodle",
            "maggi",
            "chowmein",
            "chow mein",
            "pasta",
            "starter",
            "chicken",
            "meat",
            "fish",
        ],

        "bi-pie-chart": [
            "pizza",
            "pie",
        ],

        "bi-cup-straw": [
            "beverage",
            "drink",
            "juice",
            "coffee",
            "tea",
            "shake",
            "smoothie",
        ],

        "bi-cake2": [
            "dessert",
            "cake",
            "sweet",
            "bakery",
            "ice cream",
        ],

        "bi-bowl-hot": [
            "rice",
            "biryani",
            "thali",
            "main course",
            "curry",
            "meal",
        ],

        "bi-leaf": [
            "healthy",
            "salad",
            "vegetable",
            "vegan",
            "vegetarian",
        ],

        "bi-basket": [
            "grocery",
            "snack",
            "bread",
        ],
    }

    for icon_class, keywords in icon_rules.items():
        if any(keyword in name for keyword in keywords):
            return icon_class

    return "bi-grid"


# =========================================================
# VALIDATION
# =========================================================

def validate_category_data(name, organisation, category=None):

    name = name.strip()

    if not name:
        raise ValueError("Please enter a category name.")

    if len(name) > 120:
        raise ValueError(
            "Category name cannot exceed 120 characters."
        )

    duplicate_categories = MenuCategoryMaster.objects.filter(
        organisation=organisation,
        name__iexact=name,
    )

    if category:
        duplicate_categories = duplicate_categories.exclude(
            pk=category.pk
        )

    if duplicate_categories.exists():
        raise ValueError("This category already exists.")

    return name

# =========================================================
# CATEGORY MANAGEMENT PAGE
# =========================================================

def categories_page(request):

    organisation = request.workspace_organisation
    membership = request.workspace_membership

    # -----------------------------------------------------
    # HANDLE FORM SUBMISSIONS
    # -----------------------------------------------------

    if request.method == "POST":

        if not has_permission(membership, "products.manage"):
            return HttpResponseForbidden(
                "You do not have permission to manage categories."
            )

        action = request.POST.get("action")

        # -------------------------------------------------
        # CREATE CATEGORY
        # -------------------------------------------------

        if action == "create":

            name = request.POST.get("name", "")

            try:
                name = validate_category_data(
                    name,
                    organisation,
                )

                last_order = MenuCategoryMaster.objects.filter(
                    organisation=organisation
                ).aggregate(
                    maximum=Max("display_order")
                )["maximum"] or 0

                MenuCategoryMaster.objects.create(
                    organisation=organisation,
                    name=name,
                    display_order=last_order + 1,
                )

                messages.success(
                    request,
                    f"Category '{name}' created successfully.",
                )

            except ValueError as error:
                messages.error(request, str(error))

            return redirect("main:categories")

        # -------------------------------------------------
        # UPDATE CATEGORY
        # -------------------------------------------------

        elif action == "update":

            category_id = request.POST.get("category_id")

            category = get_object_or_404(
                MenuCategoryMaster,
                pk=category_id,
                organisation=organisation,
            )

            name = request.POST.get("name", "")

            try:
                name = validate_category_data(
                    name,
                    organisation,
                    category,
                )

                category.name = name
                category.save()

                messages.success(
                    request,
                    f"Category '{name}' updated successfully.",
                )

            except ValueError as error:
                messages.error(request, str(error))

            return redirect("main:categories")

        # -------------------------------------------------
        # ACTIVATE / DEACTIVATE CATEGORY
        # -------------------------------------------------

        elif action == "toggle":

            category_id = request.POST.get("category_id")

            category = get_object_or_404(
                MenuCategoryMaster,
                pk=category_id,
                organisation=organisation,
            )

            category.is_active = not category.is_active
            category.save(update_fields=["is_active", "updated_at"])

            status = "activated" if category.is_active else "deactivated"

            messages.success(
                request,
                f"Category '{category.name}' {status} successfully.",
            )

            return redirect("main:categories")

        messages.error(request, "Invalid category action.")
        return redirect("main:categories")

    # -----------------------------------------------------
    # FETCH CATEGORY DATA
    # -----------------------------------------------------

    categories = MenuCategoryMaster.objects.filter(
        organisation=organisation
    ).order_by("display_order", "name")

    # Attach automatically detected icons for the template.
    for category in categories:
        category.icon_class = get_category_icon(category.name)

    total_categories = categories.count()

    active_categories = categories.filter(
        is_active=True
    ).count()

    inactive_categories = total_categories - active_categories

    context = {
        "page_name": "categories",

        "categories": categories,

        "total_categories": total_categories,
        "active_categories": active_categories,
        "inactive_categories": inactive_categories,

        "can_manage_categories": has_permission(
            membership,
            "products.manage",
        ),
    }

    return render(
        request,
        "main/categories.html",
        context,
    )
