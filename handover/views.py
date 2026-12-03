from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import services
from .models import HandoverAuditLog, HandoverCase, HandoverCaseItem
from .permissions import HandoverAccess, HandoverManage, can_manage, visible_cases, visible_items
from .serializers import (
    CloseCaseSerializer, HandoverCaseSerializer, HandoverItemSerializer, OpenCaseSerializer, ResolveRowSerializer,
    SuccessorSerializer,
)


class HandoverItemViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
    mixins.UpdateModelMixin, viewsets.GenericViewSet,
):
    serializer_class = HandoverItemSerializer
    http_method_names = ['get', 'post', 'patch', 'head', 'options']

    def get_permissions(self):
        if self.action in ('create', 'partial_update'):
            return [HandoverManage()]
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


def _with_rows(queryset):
    rows = HandoverCaseItem.objects.select_related('item__credential', 'new_holder')
    return queryset.select_related('leaver', 'successor', 'opened_by').prefetch_related(Prefetch('rows', queryset=rows))


class HandoverCaseViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, viewsets.GenericViewSet,
):
    """Thin layer over handover.services: parse input, find the case, map HandoverError to a response."""

    serializer_class = HandoverCaseSerializer

    def get_permissions(self):
        if self.action == 'create':
            return [HandoverManage()]
        if self.action == 'signoff':
            return [IsAuthenticated()]  # the named successor may hold no handover permission
        return [HandoverAccess()]

    def get_queryset(self):
        user = self.request.user
        queryset = visible_cases(user)
        if self.action == 'signoff':
            queryset = HandoverCase.objects.filter(Q(pk__in=queryset) | Q(successor=user))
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
