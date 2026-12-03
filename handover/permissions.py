from django.db.models import Q
from rest_framework.permissions import BasePermission

from accounts.permissions import has_dynamic_permission

from .models import HandoverCase, HandoverItem


def _is_authenticated(user):
    return bool(user and user.is_authenticated)


def can_manage(user):
    return has_dynamic_permission(user, 'handover:manage')


def can_view_all(user):
    return has_dynamic_permission(user, 'handover:view_all') or can_manage(user)


def can_view_own(user):
    return has_dynamic_permission(user, 'handover:view_own')


def can_signoff(user):
    return has_dynamic_permission(user, 'handover:signoff')


def can_reveal(user):
    return has_dynamic_permission(user, 'handover:reveal_secrets')


def all_companies(user):
    return has_dynamic_permission(user, 'handover:all_companies')


def _scoped(queryset, user):
    if not all_companies(user):
        queryset = queryset.filter(company=user.company)
    return queryset


def visible_items(user):
    if not _is_authenticated(user):
        return HandoverItem.objects.none()
    queryset = _scoped(HandoverItem.objects.all(), user)
    if can_view_all(user):
        return queryset
    if can_view_own(user):
        return queryset.filter(holder=user)
    return HandoverItem.objects.none()


def visible_cases(user):
    if not _is_authenticated(user):
        return HandoverCase.objects.none()
    queryset = _scoped(HandoverCase.objects.all(), user)
    if can_view_all(user):
        return queryset
    if can_view_own(user):
        return queryset.filter(Q(leaver=user) | Q(successor=user))
    return HandoverCase.objects.none()


class HandoverAccess(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return _is_authenticated(user) and (can_view_own(user) or can_view_all(user))


class HandoverManage(BasePermission):
    def has_permission(self, request, view):
        return can_manage(request.user)


class HandoverViewAll(BasePermission):
    def has_permission(self, request, view):
        return _is_authenticated(request.user) and can_view_all(request.user)
