from django.contrib.auth import get_user_model
from django.db.models import Q
from django.http import Http404
from rest_framework import serializers

from accounts.permissions import has_dynamic_permission
from credentials.models import Credential

from .models import HandoverAuditLog, HandoverCase, HandoverCaseItem, HandoverItem
from .permissions import all_companies

User = get_user_model()

REQUIRED_BY_TYPE = {'PHONE': 'phone_number', 'FILE': 'file', 'LINK': 'url'}


def credential_visible_to(user, credential):
    # Same rule as credentials.views.CredentialViewSet.get_queryset.
    if user.is_superuser or has_dynamic_permission(user, 'credentials:manage'):
        return True
    query = Q(created_by=user) | Q(shared_users=user)
    if user.db_roles.exists():
        query |= Q(shared_roles__in=user.db_roles.all())
    return Credential.objects.filter(query, pk=credential.pk).exists()


def credential_summary(credential):
    if credential is None:
        return None
    return {'title': credential.title, 'username': credential.username, 'web_mail': credential.web_mail}


class HandoverItemSerializer(serializers.ModelSerializer):
    holder_name = serializers.SerializerMethodField()
    credential_summary = serializers.SerializerMethodField()
    asset_summary = serializers.SerializerMethodField()
    file_url = serializers.SerializerMethodField()
    file = serializers.FileField(write_only=True, required=False, allow_null=True)

    class Meta:
        model = HandoverItem
        fields = [
            'id', 'company', 'holder', 'holder_name', 'item_type', 'title', 'details', 'status',
            'credential', 'credential_summary', 'asset', 'asset_summary', 'phone_number', 'phone_kind',
            'voxbay_ref', 'url', 'file', 'file_url', 'created_at',
        ]
        read_only_fields = ['id', 'company', 'created_at']

    def get_holder_name(self, obj):
        return obj.holder.get_full_name() or obj.holder.get_username()

    def get_credential_summary(self, obj):
        return credential_summary(obj.credential)

    def get_asset_summary(self, obj):
        asset = obj.asset
        if asset is None:
            return None
        return {'name': asset.name, 'serial_number': asset.serial_number}

    def get_file_url(self, obj):
        return obj.file.url if obj.file else None

    def validate_holder(self, holder):
        if self.instance is not None:
            if holder != self.instance.holder:
                raise serializers.ValidationError('Holder cannot be changed here.')
            return holder
        user = self.context['request'].user
        if not all_companies(user) and holder.company != user.company:
            raise Http404
        return holder

    def validate_credential(self, credential):
        if credential is not None and not credential_visible_to(self.context['request'].user, credential):
            raise serializers.ValidationError('You do not have access to this credential.')
        return credential

    def validate(self, attrs):
        def current(name):
            if name in attrs:
                return attrs[name]
            return getattr(self.instance, name, None) if self.instance is not None else None

        asset = attrs.get('asset')
        if asset is not None and not all_companies(self.context['request'].user):
            holder = self.instance.holder if self.instance is not None else attrs['holder']
            if asset.company != holder.company:
                raise Http404

        required = REQUIRED_BY_TYPE.get(current('item_type'))
        if required and not current(required):
            raise serializers.ValidationError({required: 'This field is required for this item type.'})
        return attrs

    def create(self, validated_data):
        validated_data['company'] = validated_data['holder'].company
        validated_data['created_by'] = self.context['request'].user
        return super().create(validated_data)


def _name(user):
    if user is None:
        return None
    return user.get_full_name() or user.get_username()


class HandoverCaseItemSerializer(serializers.ModelSerializer):
    new_holder_name = serializers.SerializerMethodField()
    credential_summary = serializers.SerializerMethodField()

    class Meta:
        model = HandoverCaseItem
        fields = [
            'id', 'item', 'title_snapshot', 'type_snapshot', 'action', 'new_holder', 'new_holder_name', 'note',
            'rotation_confirmed', 'resolved_by', 'resolved_at', 'credential_summary',
        ]
        read_only_fields = fields

    def get_new_holder_name(self, obj):
        return _name(obj.new_holder)

    def get_credential_summary(self, obj):
        return credential_summary(obj.item.credential)


class HandoverCaseSerializer(serializers.ModelSerializer):
    leaver_name = serializers.SerializerMethodField()
    successor_name = serializers.SerializerMethodField()
    opened_by_name = serializers.SerializerMethodField()
    rows = serializers.SerializerMethodField()
    outstanding_count = serializers.SerializerMethodField()

    class Meta:
        model = HandoverCase
        fields = [
            'id', 'company', 'leaver', 'leaver_name', 'successor', 'successor_name', 'last_working_day', 'reason',
            'notes', 'status', 'opened_by', 'opened_by_name', 'opened_at', 'signed_off_by', 'signed_off_at',
            'closed_at', 'deactivate_leaver_on_close', 'rows', 'outstanding_count',
        ]
        read_only_fields = fields

    def _rows(self, obj):
        # Sorted in Python so a prefetch is used as-is; HandoverCaseItem has no default ordering.
        return sorted(obj.rows.all(), key=lambda row: row.id)

    def get_leaver_name(self, obj):
        return _name(obj.leaver)

    def get_successor_name(self, obj):
        return _name(obj.successor)

    def get_opened_by_name(self, obj):
        return _name(obj.opened_by)

    def get_rows(self, obj):
        return HandoverCaseItemSerializer(self._rows(obj), many=True).data

    def get_outstanding_count(self, obj):
        return sum(1 for row in self._rows(obj) if row.action == 'PENDING')


class OpenCaseSerializer(serializers.Serializer):
    leaver = serializers.PrimaryKeyRelatedField(queryset=User.objects.all())
    successor = serializers.PrimaryKeyRelatedField(queryset=User.objects.all(), required=False, allow_null=True)
    last_working_day = serializers.DateField(required=False, allow_null=True)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=255)
    notes = serializers.CharField(required=False, allow_blank=True)
    deactivate_leaver_on_close = serializers.BooleanField(required=False, default=False)


class SuccessorSerializer(serializers.Serializer):
    successor = serializers.PrimaryKeyRelatedField(queryset=User.objects.all())


class ResolveRowSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=['REASSIGN', 'RETIRE'])
    new_holder = serializers.PrimaryKeyRelatedField(queryset=User.objects.all(), required=False, allow_null=True)
    note = serializers.CharField(required=False, allow_blank=True, default='')
    rotation_confirmed = serializers.BooleanField(required=False, allow_null=True, default=None)


class CloseCaseSerializer(serializers.Serializer):
    confirm_deactivate = serializers.BooleanField(required=False, default=False)


class RevealSerializer(serializers.Serializer):
    case = serializers.IntegerField(min_value=1)


class HandoverAuditLogSerializer(serializers.ModelSerializer):
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = HandoverAuditLog
        fields = ['id', 'action', 'user', 'user_name', 'case', 'item', 'ip', 'created_at']
        read_only_fields = fields

    def get_user_name(self, obj):
        return _name(obj.user)
