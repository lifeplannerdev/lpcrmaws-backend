from rest_framework import mixins, serializers, viewsets

from .permissions import HandoverAccess, HandoverManage, visible_items
from .serializers import HandoverItemSerializer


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
