from django.contrib.auth import get_user_model
from django.db.models import Q
from django.http import Http404
from rest_framework import serializers

from accounts.permissions import has_dynamic_permission
from credentials.models import Credential

from .models import HandoverItem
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
        credential = obj.credential
        if credential is None:
            return None
        return {'title': credential.title, 'username': credential.username, 'web_mail': credential.web_mail}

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
