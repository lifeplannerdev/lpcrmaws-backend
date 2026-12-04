"""Company isolation helpers for the asset-spaces API.

Users with the all-company read permission (or superusers) see every company and may
narrow with ?company=. Everyone else is restricted to their own company first;
objects of another company behave as if they do not exist (404).
"""
from accounts.permissions import has_dynamic_permission


def is_all_company(user):
    return bool(user.is_superuser or has_dynamic_permission(user, 'assets:read_any'))


def scope_to_company(qs, user, field='company'):
    if is_all_company(user):
        return qs
    return qs.filter(**{field: user.company})


def apply_company_param(qs, request, field='company'):
    """Optional ?company= narrowing, applied after scoping (can only narrow)."""
    company = request.query_params.get('company') if hasattr(request, 'query_params') else request.GET.get('company')
    if company and company.lower() != 'all':
        qs = qs.filter(**{field: company})
    return qs
