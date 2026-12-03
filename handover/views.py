import re

from cryptography.fernet import InvalidToken
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404
from django.views.decorators.debug import sensitive_variables
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import get_object_or_404 as drf_get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import services
from .models import OPEN_CASE_STATUSES, HandoverAuditLog, HandoverCase, HandoverCaseItem, HandoverItem
from .permissions import (
    HandoverAccess, HandoverManage, HandoverViewAll, all_companies, can_manage, can_reveal, visible_cases, visible_items,
)
from .serializers import (
    CloseCaseSerializer, HandoverAuditLogSerializer, HandoverCaseSerializer, HandoverItemSerializer,
    OpenCaseSerializer, ResolveRowSerializer, RevealSerializer, SuccessorSerializer,
)

NOT_ALLOWED = 'Not allowed.'
REVEALABLE_STATUSES = ('IN_PROGRESS', 'AWAITING_SIGNOFF')


def _reachable_cases(user):
    """Cases the user can see, plus any case that names them as successor (who may hold no handover permission)."""
    return HandoverCase.objects.filter(Q(pk__in=visible_cases(user)) | Q(successor=user))


class HandoverItemViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
    mixins.UpdateModelMixin, viewsets.GenericViewSet,
):
    serializer_class = HandoverItemSerializer
    http_method_names = ['get', 'post', 'patch', 'head', 'options']

    def get_permissions(self):
        if self.action in ('create', 'partial_update'):
            return [HandoverManage()]
        if self.action == 'reveal':
            return [IsAuthenticated()]  # scope (404) is checked before every permission (403)
        return [HandoverAccess()]

    def get_queryset(self):
        queryset = visible_items(self.request.user).select_related('holder', 'credential', 'asset')
        params = self.request.query_params
        if params.get('holder') and not params['holder'].isdigit():
            raise serializers.ValidationError({'holder': 'Must be an integer id.'})
        for name in ('holder', 'item_type', 'status'):
            if params.get(name):
                queryset = queryset.filter(**{name: params[name]})
        return queryset.order_by('-created_at', '-id')

    @action(detail=True, methods=['post'])
    @sensitive_variables('password')
    def reveal(self, request, pk=None):
        user = request.user
        body = RevealSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        case = get_object_or_404(_reachable_cases(user), pk=body.validated_data['case'])
        # The successor may hold no view permission, so an item is also reachable as a row of the case.
        reachable_items = HandoverItem.objects.filter(
            Q(pk__in=visible_items(user)) | Q(case_rows__case=case),
        ).select_related('credential').distinct()
        item = drf_get_object_or_404(reachable_items, pk=pk)  # also 404s on a non-numeric pk
        # One generic 403 for every denial so the response does not say which condition failed.
        if not (
            can_reveal(user)
            and case.status in REVEALABLE_STATUSES
            and (user.is_superuser or user.pk in (case.opened_by_id, case.successor_id))
            and item.credential_id is not None
            and case.rows.filter(item=item).exists()
        ):
            raise PermissionDenied(NOT_ALLOWED)
        try:
            password = item.credential.get_password()
        except (InvalidToken, ValueError):
            return Response({'detail': 'Credential cannot be decrypted.'}, status=status.HTTP_409_CONFLICT)
        # The audit row is written first: if it fails the request fails and the password is never returned.
        HandoverAuditLog.objects.create(
            user=user, action='REVEAL_SECRET', case=case, item=item, ip=request.META.get('REMOTE_ADDR'),
        )
        response = Response({'password': password})
        response['Cache-Control'] = 'no-store'
        response['Pragma'] = 'no-cache'
        return response


def _filter_status(queryset, value):
    if not value:
        return queryset
    if value == 'open':
        return queryset.filter(status__in=OPEN_CASE_STATUSES)
    if value not in dict(HandoverCase.STATUS_CHOICES):
        raise serializers.ValidationError({'status': 'Unknown status.'})
    return queryset.filter(status=value)


def _with_rows(queryset):
    rows = HandoverCaseItem.objects.select_related('item__credential', 'item__asset', 'item__holder', 'new_holder')
    return queryset.select_related('leaver', 'successor', 'opened_by').prefetch_related(Prefetch('rows', queryset=rows))


class HandoverCaseViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, viewsets.GenericViewSet,
):
    """Thin layer over handover.services: parse input, find the case, map HandoverError to a response."""

    serializer_class = HandoverCaseSerializer

    def get_permissions(self):
        if self.action == 'create':
            return [HandoverManage()]
        if self.action in ('retrieve', 'signoff'):
            return [IsAuthenticated()]  # the named successor may hold no handover permission
        return [HandoverAccess()]

    def get_queryset(self):
        user = self.request.user
        if self.action in ('retrieve', 'signoff'):
            queryset = _reachable_cases(user)
        else:
            queryset = visible_cases(user)
        if self.action == 'list':
            queryset = _filter_status(queryset, self.request.query_params.get('status'))
        return _with_rows(queryset).order_by('-opened_at', '-id')

    def handle_exception(self, exc):
        if isinstance(exc, services.HandoverError):
            return Response({'detail': exc.message}, status=exc.status_code)
        return super().handle_exception(exc)

    def _managed_case(self):
        case = self.get_object()  # 404 outside the user's scope first, then 403
        if not can_manage(self.request.user):
            raise PermissionDenied()
        return case

    def _input(self, serializer_class):
        serializer = serializer_class(data=self.request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def _case_response(self, case, status_code=status.HTTP_200_OK, **extra):
        fresh = _with_rows(HandoverCase.objects.filter(pk=case.pk)).get()
        return Response({**HandoverCaseSerializer(fresh).data, **extra}, status=status_code)

    def create(self, request, *args, **kwargs):
        case = services.open_case(request.user, **self._input(OpenCaseSerializer))
        return self._case_response(case, status.HTTP_201_CREATED)

    def retrieve(self, request, *args, **kwargs):
        case = self.get_object()
        HandoverAuditLog.objects.create(user=request.user, action='VIEW_CASE', case=case)
        return Response(self.get_serializer(case).data)

    @action(detail=True, methods=['post'])
    def successor(self, request, pk=None):
        case = services.set_successor(request.user, self._managed_case(), self._input(SuccessorSerializer)['successor'])
        return self._case_response(case)

    @action(detail=True, methods=['post'], url_path=r'items/(?P<row_id>\d+)/resolve')
    def resolve(self, request, pk=None, row_id=None):
        case = self._managed_case()
        row = get_object_or_404(case.rows.all(), pk=row_id)
        services.resolve_row(request.user, row, **self._input(ResolveRowSerializer))
        return self._case_response(case)

    @action(detail=True, methods=['post'], url_path='add-item')
    def add_item(self, request, pk=None):
        case = self._managed_case()
        data = request.data.dict() if hasattr(request.data, 'dict') else dict(request.data)
        data['holder'] = case.leaver_id  # always held by the leaver; company follows the holder
        serializer = HandoverItemSerializer(data=data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        services.add_item_to_case(request.user, case, serializer.validated_data)
        return self._case_response(case, status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='request-signoff')
    def request_signoff(self, request, pk=None):
        return self._case_response(services.request_signoff(request.user, self._managed_case()))

    @action(detail=True, methods=['post'])
    def signoff(self, request, pk=None):
        return self._case_response(services.sign_off(request.user, self.get_object()))

    @action(detail=True, methods=['post'])
    def close(self, request, pk=None):
        case, deactivated = services.close_case(
            request.user, self._managed_case(), **self._input(CloseCaseSerializer),
        )
        return self._case_response(case, leaver_deactivated=deactivated)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        return self._case_response(services.cancel_case(request.user, self._managed_case()))


class HandoverAuditLogViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    serializer_class = HandoverAuditLogSerializer
    permission_classes = [HandoverViewAll]

    def get_queryset(self):
        user = self.request.user
        queryset = HandoverAuditLog.objects.select_related('user')
        if not all_companies(user):
            # Rows whose case and item are both gone have no company and are all-companies only.
            queryset = queryset.filter(Q(case__company=user.company) | Q(item__company=user.company))
        params = self.request.query_params
        for name in ('case', 'item'):
            value = params.get(name)
            if value:
                if not re.fullmatch(r'[0-9]+', value):
                    raise serializers.ValidationError({name: 'Must be an integer id.'})
                queryset = queryset.filter(**{f'{name}_id': value})
        action_filter = params.get('action')
        if action_filter:
            if action_filter not in dict(HandoverAuditLog.ACTION_CHOICES):
                raise serializers.ValidationError({'action': 'Unknown action.'})
            queryset = queryset.filter(action=action_filter)
        return queryset.order_by('-created_at', '-id')
