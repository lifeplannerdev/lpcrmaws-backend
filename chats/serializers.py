from rest_framework import serializers
from .models import Conversation, Message
from django.contrib.auth import get_user_model

User = get_user_model()


class UserSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()
    full_name = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "username", "full_name", "role", "is_active"]

    def get_full_name(self, obj):
        full = (obj.get_full_name() or "").strip()
        return full or obj.username

    def get_role(self, obj):
        # .all() so a prefetch is used; the lowest id is what .first() picked.
        first_role = min(obj.db_roles.all(), key=lambda r: r.pk, default=None)
        return first_role.name if first_role else (obj.team or "")


def _get_message_file_url(obj, context):
    if obj.file:
        request = context.get("request")
        if request:
            return request.build_absolute_uri(obj.file.url)
        return obj.file.url
    return None


class ReplyToMessageSerializer(serializers.ModelSerializer):
    sender = UserSerializer(read_only=True)
    file = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = ["id", "sender", "text", "file", "created_at"]

    def get_file(self, obj):
        return _get_message_file_url(obj, self.context)


class MessageSerializer(serializers.ModelSerializer):
    sender = UserSerializer()
    file = serializers.SerializerMethodField()
    reply_to = ReplyToMessageSerializer(read_only=True)
    mentions = UserSerializer(many=True, read_only=True)

    class Meta:
        model = Message
        fields = ["id", "client_id", "sender", "text", "file", "reply_to", "mentions", "delivered_to", "read_by", "created_at"]

    def get_file(self, obj):
        return _get_message_file_url(obj, self.context)


class ConversationSerializer(serializers.ModelSerializer):
    participants = UserSerializer(many=True, read_only=True)
    last_message = serializers.SerializerMethodField()
    unread_count = serializers.SerializerMethodField()
    unread_mention_count = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = ["id", "type", "name", "participants", "last_message", "unread_count", "unread_mention_count", "created_by"]

    def get_unread_count(self, obj):
        if hasattr(obj, "unread_count"):
            return obj.unread_count
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            return 0
        return obj.messages.exclude(sender=request.user).exclude(read_by=request.user).count()

    def get_unread_mention_count(self, obj):
        if hasattr(obj, "unread_mention_count"):
            return obj.unread_mention_count
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            return 0
        return (
            obj.messages.filter(mentions=request.user)
            .exclude(sender=request.user)
            .exclude(read_by=request.user)
            .count()
        )

    def get_last_message(self, obj):
        # Uses prefetched messages — no extra DB query
        prefetched = obj.messages.all()
        if not prefetched:
            return None
        # Get the latest from already-fetched queryset (sorted in view)
        last = prefetched[0]
        return MessageSerializer(last, context=self.context).data