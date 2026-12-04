"""Asset-spaces API: floors, rooms, assets, move / quantity, handovers and the activity log.

Every write goes through hr.asset_services / hr.asset_handover_services so each change is
logged. Company isolation comes first (see hr.asset_scope); objects of another company are
404. Views must NOT be wrapped in transaction.atomic(): a stale handover accept/reject
commits CANCELLED and then raises AssetError 409 after its own atomic block.
(ATOMIC_REQUESTS is not enabled in the project settings.)
"""
import re

from django.core.exceptions import ObjectDoesNotExist, ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.utils.dateparse import parse_date
from rest_framework import generics, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import has_dynamic_permission
from django.contrib.auth import get_user_model

from . import asset_handover_services as handovers
from . import asset_services as services
from .asset_scope import apply_company_param, is_all_company, scope_to_company
from .asset_services import AssetError
from .models import Asset, AssetHandover, AssetLog, Floor, Location
from .permissions import (
    HasAssetEditPermission,
    HasAssetPermission,
    HasAssetViewLogPermission,
    HasHandoverPermission,
)
from .serializers import (
    AssetHandoverSerializer,
    AssetLogSerializer,
    AssetSerializer,
    FloorSerializer,
    LocationSerializer,
)

User = get_user_model()
_MISSING = object()
ASSET_SELECT = (
    'category', 'assigned_to', 'assigned_location', 'assigned_location__branch',
    'assigned_location__assigned_to', 'branch',
)


class AssetApiErrorsMixin:
    """AssetError -> its status code, missing rows -> 404, Django ValidationError -> 400."""

    def handle_exception(self, exc):
        if isinstance(exc, AssetError):
            return Response({'detail': exc.message}, status=exc.status_code)
        if isinstance(exc, ObjectDoesNotExist):
            return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
        if isinstance(exc, DjangoValidationError):
            return Response({'detail': '; '.join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)
        return super().handle_exception(exc)


def parse_int_param(request, name):
    """Read an optional integer id query param; anything but ASCII digits is a 400."""
    raw = request.query_params.get(name) if hasattr(request, 'query_params') else request.GET.get(name)
    if raw in (None, ''):
        return None
    if not re.fullmatch(r'[0-9]+', raw):
        raise serializers.ValidationError({name: 'Must be an integer id.'})
    return int(raw)


def parse_choice_param(request, name, choices):
    raw = request.query_params.get(name) if hasattr(request, 'query_params') else request.GET.get(name)
    if not raw:
        return None
    if raw not in {code for code, _ in choices}:
        raise serializers.ValidationError({name: 'Unknown value.'})
    return raw


def scoped_assets(request):
    return scope_to_company(Asset.objects.all(), request.user)


def scoped_locations(request):
    return scope_to_company(Location.objects.all(), request.user)


# --------------------------------------------------------------------------- floors / rooms

class FloorViewSet(AssetApiErrorsMixin, viewsets.ModelViewSet):
    queryset = Floor.objects.select_related('branch')
    serializer_class = FloorSerializer
    permission_classes = [HasAssetPermission]

    def get_queryset(self):
        qs = scope_to_company(super().get_queryset(), self.request.user, field='branch__company')
        qs = apply_company_param(qs, self.request, field='branch__company')
        branch = parse_int_param(self.request, 'branch')
        if branch is not None:
            qs = qs.filter(branch_id=branch)
        return qs


class LocationViewSet(AssetApiErrorsMixin, viewsets.ModelViewSet):
    queryset = Location.objects.all()
    serializer_class = LocationSerializer
    permission_classes = [HasAssetPermission]

    def get_queryset(self):
        qs = scope_to_company(super().get_queryset(), self.request.user)
        qs = qs.select_related('branch', 'floor', 'floor__branch', 'assigned_to')
        qs = apply_company_param(qs, self.request)
        branch_id = parse_int_param(self.request, 'branch_id')
        if branch_id is not None:
            qs = qs.filter(branch_id=branch_id)
        floor_id = parse_int_param(self.request, 'floor_id')
        if floor_id is not None:
            qs = qs.filter(floor_id=floor_id)
        return qs

    def perform_create(self, serializer):
        extra = {}
        if 'company' not in serializer.validated_data and not is_all_company(self.request.user):
            extra['company'] = self.request.user.company
        serializer.save(**extra)

    def perform_destroy(self, instance):
        # Lock the room row so a concurrent move into it cannot slip between guard and delete.
        with transaction.atomic():
            locked = Location.objects.select_for_update().get(pk=instance.pk)
            services.delete_location_guard(locked)
            locked.delete()

    @action(detail=False, methods=['get'])
    def summary(self, request):
        qs = self.get_queryset().prefetch_related('assets__category')
        summary_data = []
        for loc in qs:
            all_assets = list(loc.assets.all())
            category_counts = {}
            for asset in all_assets:
                cat_name = asset.category.name if asset.category else 'Uncategorized'
                category_counts[cat_name] = category_counts.get(cat_name, 0) + 1

            general_assets_count = sum(1 for a in all_assets if a.assigned_to_id is None)
            summary_data.append({
                "id": loc.id,
                "name": loc.name,
                "company": loc.company,
                "branch_id": loc.branch_id,
                "floor_id": loc.floor_id,
                "floor_name": loc.floor.name if loc.floor_id else None,
                "asset_counts": category_counts,
                "total_assets": len(all_assets),
                "general_assets_count": general_assets_count,
            })
        return Response(summary_data)


# --------------------------------------------------------------------------- assets

def apply_asset_edit(actor, asset, changes):
    """Apply an edit request to an asset, one service call per change.

    Mapping (all inside one transaction so a failure rolls the whole edit back):
      * whitelisted descriptive fields (name, serial, category, notes, ...) -> update_asset
      * assigned_location changed -> move_asset (the new room also sets the branch)
      * assigned_to changed -> assign_to_holder; cleared -> return_to_pool when the asset
        has no room, otherwise release_holder
      * quantity / status / company changes -> 400 naming the field (use adjust-quantity,
        move or handover); unchanged values echoed back by the UI are ignored
      * branch: ignored when the room changes, otherwise a change is a 400
    Returns the asset after the last change (a move can merge into another line).
    """
    changes = dict(changes)
    new_location = changes.pop('assigned_location', _MISSING)
    new_holder = changes.pop('assigned_to', _MISSING)
    new_branch = changes.pop('branch', _MISSING)
    for field in ('quantity', 'status', 'company'):
        if field in changes:
            if changes.pop(field) != getattr(asset, field):
                raise AssetError(f'Field "{field}" cannot be edited here.', 400)

    def pk_of(obj):
        return obj.pk if obj is not None else None

    location_changed = new_location is not _MISSING and pk_of(new_location) != asset.assigned_location_id
    if location_changed and new_location is None:
        raise AssetError('Field "assigned_location" cannot be cleared here; hand the asset to the pool.', 400)
    if new_branch is not _MISSING and not location_changed and pk_of(new_branch) != asset.branch_id:
        raise AssetError('Field "branch" cannot be edited here.', 400)
    holder_changed = new_holder is not _MISSING and pk_of(new_holder) != asset.assigned_to_id
    diff = {k: v for k, v in changes.items() if getattr(asset, k) != v}

    current = asset
    with transaction.atomic():
        if diff:
            current = services.update_asset(actor, current, **diff)
        if location_changed:
            current = services.move_asset(actor, current, new_location, reason='Edited via API')
        if holder_changed:
            if new_holder is not None:
                current = handovers.assign_to_holder(actor, current, new_holder, reason='Edited via API')
            elif current.assigned_location_id is None:
                current = handovers.return_to_pool(actor, current, 'Edited via API')
            else:
                current = services.release_holder(actor, current, reason='Edited via API')
    return current


def _check_create_scope(user, data):
    """Force/validate the company of a new asset and the rooms/people/branch it references."""
    if not is_all_company(user):
        company = data.setdefault('company', user.company)
        if company != user.company:
            raise AssetError('You cannot create assets for another company.', 400)
    company = data.get('company', 'LP')
    location = data.get('assigned_location')
    if location is not None and location.company != company:
        raise AssetError('Room belongs to a different company.', 400)
    branch = data.get('branch')
    if branch is not None and branch.company != company:
        raise AssetError('Branch belongs to a different company.', 400)
    holder = data.get('assigned_to')
    if holder is not None and getattr(holder, 'company', None) != company:
        raise AssetError('Holder belongs to a different company.', 400)


class AssetListCreateAPI(AssetApiErrorsMixin, APIView):
    permission_classes = [HasAssetPermission]

    def get(self, request):
        assets = scoped_assets(request).select_related(*ASSET_SELECT)

        if not (has_dynamic_permission(request.user, 'assets:read_any') or
                has_dynamic_permission(request.user, 'assets:read_tenant')):
            assets = assets.filter(assigned_to=request.user)

        assets = apply_company_param(assets, request)

        assigned_to = parse_int_param(request, "assigned_to")
        if assigned_to is not None:
            assets = assets.filter(assigned_to_id=assigned_to)

        general_only = request.GET.get("general_only")
        if general_only and general_only.lower() in ('true', '1'):
            assets = assets.filter(assigned_to__isnull=True)

        location_id = parse_int_param(request, "location_id")
        if location_id is None:
            location_id = parse_int_param(request, "cabin_id")
        if location_id is not None:
            assets = assets.filter(assigned_location_id=location_id)

        category_id = parse_int_param(request, "category_id")
        if category_id is not None:
            assets = assets.filter(category_id=category_id)

        status_filter = parse_choice_param(request, "status", Asset.STATUS_CHOICES)
        if status_filter:
            assets = assets.filter(status=status_filter)
        if request.GET.get("pool", "").lower() in ('true', '1'):
            assets = assets.filter(status='IN_POOL')
        if request.GET.get("needs_verification", "").lower() in ('true', '1'):
            assets = assets.filter(status='NEEDS_VERIFICATION')

        search = request.GET.get("search")
        if search:
            assets = assets.filter(
                Q(name__icontains=search) |
                Q(serial_number__icontains=search) |
                Q(asset_tag__icontains=search) |
                Q(category__name__icontains=search) |
                Q(provider__icontains=search)
            )

        serializer = AssetSerializer(assets, many=True, context={'request': request})
        return Response({
            "count": assets.count(),
            "results": serializer.data
        })

    def post(self, request):
        """Create via create_asset (logged CREATED). Accepts assigned_location, assigned_to,
        branch, quantity and status, which are only writable on creation."""
        serializer = AssetSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        _check_create_scope(request.user, data)
        asset = services.create_asset(request.user, **data)
        asset = Asset.objects.select_related(*ASSET_SELECT).get(pk=asset.pk)
        return Response(AssetSerializer(asset, context={'request': request}).data,
                        status=status.HTTP_201_CREATED)


class AssetDetailAPI(AssetApiErrorsMixin, APIView):
    permission_classes = [HasAssetPermission]

    def _get_asset(self, request, pk):
        return scoped_assets(request).select_related(*ASSET_SELECT).get(pk=pk)

    def get(self, request, pk):
        asset = self._get_asset(request, pk)
        if not (has_dynamic_permission(request.user, 'assets:read_any') or
                has_dynamic_permission(request.user, 'assets:read_tenant')):
            if asset.assigned_to != request.user:
                return Response({"error": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
        return Response(AssetSerializer(asset, context={'request': request}).data)

    def put(self, request, pk):
        asset = self._get_asset(request, pk)
        serializer = AssetSerializer(asset, data=request.data, partial=True, context={'request': request})
        serializer.is_valid(raise_exception=True)
        result = apply_asset_edit(request.user, asset, serializer.validated_data)
        result = self._get_asset(request, result.pk)
        return Response(AssetSerializer(result, context={'request': request}).data)

    patch = put

    def delete(self, request, pk):
        asset = self._get_asset(request, pk)
        services.delete_asset(request.user, asset)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AssetMoveAPI(AssetApiErrorsMixin, APIView):
    permission_classes = [HasAssetEditPermission]

    def post(self, request, pk):
        asset = scoped_assets(request).get(pk=pk)
        to_location = scoped_locations(request).get(pk=_int_or_404(request.data.get('to_location')))
        result = services.move_asset(
            request.user, asset, to_location,
            quantity=request.data.get('quantity'), reason=request.data.get('reason') or '',
        )
        result = Asset.objects.select_related(*ASSET_SELECT).get(pk=result.pk)
        return Response(AssetSerializer(result, context={'request': request}).data)


class AssetAdjustQuantityAPI(AssetApiErrorsMixin, APIView):
    permission_classes = [HasAssetEditPermission]

    def post(self, request, pk):
        asset = scoped_assets(request).get(pk=pk)
        result = services.adjust_quantity(
            request.user, asset, request.data.get('quantity'), request.data.get('reason') or '',
        )
        result = Asset.objects.select_related(*ASSET_SELECT).get(pk=result.pk)
        return Response(AssetSerializer(result, context={'request': request}).data)


def _int_or_404(value):
    try:
        if isinstance(value, bool):
            raise ValueError
        return int(value)
    except (TypeError, ValueError):
        raise Location.DoesNotExist


# --------------------------------------------------------------------------- handovers

class HandoverCreateSerializer(serializers.Serializer):
    asset = serializers.IntegerField()
    quantity = serializers.IntegerField(min_value=1, default=1)
    to_holder = serializers.IntegerField(required=False, allow_null=True)
    to_location = serializers.IntegerField(required=False, allow_null=True)
    reason = serializers.CharField(required=False, allow_blank=True, default='')
    no_recipient_reason = serializers.CharField(required=False, allow_blank=True, default='')
    no_recipient_note = serializers.CharField(required=False, allow_blank=True, default='')


def _scoped_handovers(request):
    return scope_to_company(
        AssetHandover.objects.select_related('asset', 'from_holder', 'from_location', 'to_holder',
                                             'to_location', 'initiated_by', 'accepted_by'),
        request.user,
    )


class AssetHandoverListCreateAPI(AssetApiErrorsMixin, generics.ListCreateAPIView):
    """List: users with assets:handover see their company's handovers, others only those
    addressed to or started by themselves. Create needs assets:handover."""
    permission_classes = [HasHandoverPermission]
    serializer_class = AssetHandoverSerializer

    def get_queryset(self):
        user = self.request.user
        qs = apply_company_param(_scoped_handovers(self.request), self.request)
        if not has_dynamic_permission(user, 'assets:handover'):
            qs = qs.filter(Q(to_holder=user) | Q(initiated_by=user))
        status_filter = parse_choice_param(self.request, 'status', AssetHandover.STATUS_CHOICES)
        if status_filter:
            qs = qs.filter(status=status_filter)
        asset = parse_int_param(self.request, 'asset')
        if asset is not None:
            qs = qs.filter(asset_id=asset)
        return qs

    def create(self, request, *args, **kwargs):
        body = HandoverCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        d = body.validated_data
        asset = scoped_assets(request).get(pk=d['asset'])
        to_holder = User.objects.get(pk=d['to_holder']) if d.get('to_holder') else None
        to_location = scoped_locations(request).get(pk=d['to_location']) if d.get('to_location') else None
        handover = handovers.start_handover(
            request.user, asset, d['quantity'], to_holder=to_holder, to_location=to_location,
            reason=d['reason'] or d['no_recipient_note'],
            no_recipient_reason=d['no_recipient_reason'],
        )
        handover = _scoped_handovers(request).get(pk=handover.pk)
        return Response(AssetHandoverSerializer(handover).data, status=status.HTTP_201_CREATED)


class _HandoverActionAPI(AssetApiErrorsMixin, APIView):
    permission_classes = [IsAuthenticated]
    recipient_allowed = False

    def run(self, request, handover):
        raise NotImplementedError

    def post(self, request, pk):
        handover = _scoped_handovers(request).get(pk=pk)
        allowed = has_dynamic_permission(request.user, 'assets:handover') or (
            self.recipient_allowed and handover.to_holder_id == request.user.pk
        )
        if not allowed:
            return Response({'detail': 'You do not have permission to do this.'},
                            status=status.HTTP_403_FORBIDDEN)
        result = self.run(request, handover)
        result = _scoped_handovers(request).get(pk=result.pk)
        return Response(AssetHandoverSerializer(result).data)


class AssetHandoverAcceptAPI(_HandoverActionAPI):
    recipient_allowed = True

    def run(self, request, handover):
        return handovers.accept_handover(request.user, handover)


class AssetHandoverRejectAPI(_HandoverActionAPI):
    recipient_allowed = True

    def run(self, request, handover):
        return handovers.reject_handover(request.user, handover, note=request.data.get('note') or '')


class AssetHandoverCancelAPI(_HandoverActionAPI):
    def run(self, request, handover):
        return handovers.cancel_handover(request.user, handover)


# --------------------------------------------------------------------------- log

class AssetLogListAPI(AssetApiErrorsMixin, generics.ListAPIView):
    """Read-only activity log, newest first. Write methods are 405."""
    permission_classes = [HasAssetViewLogPermission]
    serializer_class = AssetLogSerializer

    def get_queryset(self):
        p = self.request.query_params
        qs = scope_to_company(
            AssetLog.objects.select_related('actor', 'from_location', 'to_location', 'from_holder', 'to_holder'),
            self.request.user,
        )
        qs = apply_company_param(qs, self.request)
        asset = parse_int_param(self.request, 'asset')
        if asset is not None:
            qs = qs.filter(asset_id=asset)
        location = parse_int_param(self.request, 'location')
        if location is not None:
            qs = qs.filter(Q(from_location_id=location) | Q(to_location_id=location))
        holder = parse_int_param(self.request, 'holder')
        if holder is not None:
            qs = qs.filter(Q(from_holder_id=holder) | Q(to_holder_id=holder))
        action_filter = parse_choice_param(self.request, 'action', AssetLog.ACTION_CHOICES)
        if action_filter:
            qs = qs.filter(action=action_filter)
        for param, lookup in (('date_from', 'created_at__date__gte'), ('date_to', 'created_at__date__lte')):
            if p.get(param):
                try:
                    value = parse_date(p[param])
                except ValueError:
                    value = None
                if value is None:
                    raise serializers.ValidationError({param: 'Use a valid date as YYYY-MM-DD.'})
                qs = qs.filter(**{lookup: value})
        return qs.order_by('-created_at', '-id')
