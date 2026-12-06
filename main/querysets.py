
from django.core.exceptions import PermissionDenied
from django.db.models import Q


def workspace_queryset(
    queryset,
    request,
    *,
    organisation_field="organisation",
    outlet_field=None,
    outlet_scope="selected",
    include_shared=False,
):
    """
    Restrict a queryset to the current user's workspace.

    organisation_field:
        The organisation FK field or relationship path.

    outlet_field:
        The outlet FK field or relationship path.
        Use None for organisation-wide records.

    outlet_scope:
        "selected" = only the currently selected outlet.
        "allowed"  = all outlets assigned to the membership.

    include_shared:
        Include records where outlet is NULL, if the model
        intentionally supports organisation-wide shared records.
    """

    membership = getattr(request, "workspace_membership", None)
    organisation = getattr(request, "workspace_organisation", None)

    if not membership or not organisation:
        raise PermissionDenied("An active organisation workspace is required.")

    # Always restrict records to the current organisation.
    queryset = queryset.filter(
        **{organisation_field: organisation}
    )

    if not outlet_field:
        return queryset

    if outlet_scope == "selected":
        outlet = getattr(request, "workspace_outlet", None)

        if not outlet:
            raise PermissionDenied("No active outlet is selected.")

        return queryset.filter(**{outlet_field: outlet})

    if outlet_scope == "allowed":
        outlets = getattr(request, "workspace_outlets", None)

        if outlets is None:
            raise PermissionDenied("Outlet access could not be verified.")

        if include_shared:
            queryset = queryset.filter(
                Q(**{f"{outlet_field}__in": outlets})
                | Q(**{f"{outlet_field}__isnull": True})
            )
        else:
            queryset = queryset.filter(
                **{f"{outlet_field}__in": outlets}
            )

        return queryset

    raise ValueError(
        "outlet_scope must be either 'selected' or 'allowed'."
    )
