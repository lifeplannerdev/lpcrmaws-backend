import json
import re

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework import status

from django.shortcuts import get_object_or_404
from django.contrib.auth import get_user_model
from django.db.models import Prefetch, Count, Q, Max, OuterRef, Subquery, IntegerField
from django.db.models.functions import Coalesce

from .models import Conversation, Message
from .serializers import ConversationSerializer, MessageSerializer
from utils.pusher import pusher_client
from utils import notify_new_message, notify_new_conversation
from utils.pusher import (
    notify_messages_delivered,
    notify_messages_read,
    notify_group_updated,
    notify_chat_mentions,
)

User = get_user_model()


def _parse_mention_ids(data):
    """Extract integer user IDs from request.data['mentions'] (JSON array, list, or CSV)."""
    raw_values = data.getlist("mentions") if hasattr(data, "getlist") else data.get("mentions")
    if not raw_values:
        return set()
    if not isinstance(raw_values, (list, tuple)):
        raw_values = [raw_values]

    ids = set()
    for val in raw_values:
        if isinstance(val, int):
            ids.add(val)
            continue
        if isinstance(val, str):
            stripped = val.strip()
            if not stripped:
                continue
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, list):
                        for item in parsed:
                            if str(item).isdigit():
                                ids.add(int(item))
                        continue
                except (ValueError, TypeError):
                    pass
            for part in stripped.split(","):
                part = part.strip()
                if part.isdigit():
                    ids.add(int(part))
        elif str(val).isdigit():
            ids.add(int(val))
    return ids


#  Conversation List
class ConversationListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        # Unread counts use per-conversation subqueries. Negating a multi-valued
        # relation (~Q(messages__read_by=user)) inside Count() matches rows of OTHER
        # readers, so a message read by me reappeared as unread once anyone else read it.
        unread_msgs = (
            Message.objects.filter(conversation=OuterRef("pk"))
            .exclude(sender=request.user)
            .exclude(read_by=request.user)
            .order_by()
        )

        def _count_subquery(queryset):
            return Coalesce(
                Subquery(
                    queryset.values("conversation")
                    .annotate(c=Count("id"))
                    .values("c")[:1],
                    output_field=IntegerField(),
                ),
                0,
            )

        # Only the newest message of each conversation is shown, so only that one is read.
        newest = Message.objects.filter(conversation=OuterRef("pk")).order_by("-created_at", "-id").values("id")[:1]
        newest_ids = Conversation.objects.filter(participants=request.user).values_list(Subquery(newest), flat=True)

        qs = (
            Conversation.objects.filter(participants=request.user)
            .annotate(
                unread_count=_count_subquery(unread_msgs),
                unread_mention_count=_count_subquery(unread_msgs.filter(mentions=request.user)),
                last_activity=Coalesce(Max("messages__created_at"), "created_at"),
            )
            .prefetch_related(
                "participants__db_roles",
                Prefetch(
                    "messages",
                    queryset=Message.objects.filter(id__in=newest_ids).select_related(
                        "sender", "reply_to", "reply_to__sender"
                    ).prefetch_related(
                        "sender__db_roles", "reply_to__sender__db_roles", "mentions__db_roles", "delivered_to", "read_by"
                    ),
                ),
            )
            .order_by("-last_activity")
        )

        serializer = ConversationSerializer(qs, many=True, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)


#  Message List
class MessageListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, conversation_id):
        conversation = get_object_or_404(
            Conversation,
            id=conversation_id,
            participants=request.user
        )

        messages = Message.objects.filter(
            conversation=conversation
        ).select_related(
            "sender", "reply_to", "reply_to__sender"
        ).prefetch_related(
            "sender__db_roles", "reply_to__sender__db_roles", "mentions", "mentions__db_roles", "delivered_to", "read_by"
        ).order_by("created_at", "id")

        # Optional paging: the newest `limit` messages older than `before`. Without them, everything.
        def number(name):
            value = request.query_params.get(name, "")
            return int(value) if value.isdecimal() and len(value) < 19 else 0

        before, limit = number("before"), min(number("limit"), 100)
        if before:
            anchor = Message.objects.filter(conversation=conversation, id=before).first()
            messages = messages.filter(
                Q(created_at__lt=anchor.created_at) | Q(created_at=anchor.created_at, id__lt=anchor.id)
            ) if anchor else messages.filter(id__lt=before)  # deleted meanwhile
        if limit:
            messages = list(messages.reverse()[:limit])[::-1]

        serializer = MessageSerializer(messages, many=True, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)


#  Send Message
class SendMessageView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        conversation_id = request.data.get("conversation_id")
        text = request.data.get("text", "").strip()
        file = request.FILES.get("file")
        client_id = request.data.get("client_id")
        reply_to_id = request.data.get("reply_to")
        if reply_to_id in (None, "", "null", "undefined"):
            reply_to_id = None

        if not conversation_id or not str(conversation_id).isdigit():
            return Response(
                {"error": "Valid conversation_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not text and not file:
            return Response(
                {"error": "Message must have text or a file"},
                status=status.HTTP_400_BAD_REQUEST
            )

        conversation = get_object_or_404(
            Conversation,
            id=conversation_id,
            participants=request.user
        )

        reply_to_msg = None
        if reply_to_id is not None:
            if not str(reply_to_id).isdigit():
                return Response(
                    {"error": "Invalid reply_to message ID"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            reply_to_msg = Message.objects.filter(
                id=int(reply_to_id),
                conversation=conversation,
            ).first()
            if not reply_to_msg:
                return Response(
                    {"error": "Replied message not found in this conversation"},
                    status=status.HTTP_400_BAD_REQUEST
                )

        message = Message.objects.create(
            conversation=conversation,
            sender=request.user,
            text=text or None,
            file=file,
            reply_to=reply_to_msg,
            client_id=client_id
        )

        # Resolve @mentions from explicit `mentions` IDs and `@username` tokens in text
        mentioned_ids = _parse_mention_ids(request.data)
        text_usernames = set(
            u.lower() for u in re.findall(r"(?:^|\s)@([A-Za-z0-9_.-]+)", text)
        ) if text else set()

        participants = list(conversation.participants.exclude(id=request.user.id))
        mentioned_users = [
            p for p in participants
            if p.id in mentioned_ids or (p.username and p.username.lower() in text_usernames)
        ]
        if mentioned_users:
            message.mentions.set(mentioned_users)

        # Re-fetch with sender, reply_to, and mentions relations to avoid N+1
        message = Message.objects.select_related(
            "sender", "reply_to", "reply_to__sender"
        ).prefetch_related(
            "sender__db_roles", "reply_to__sender__db_roles", "mentions", "mentions__db_roles", "delivered_to", "read_by"
        ).get(id=message.id)

        serialized_message = MessageSerializer(message, context={'request': request}).data

        # 🔔 Notify all participants via Pusher
        notify_new_message(conversation.id, serialized_message)
        if mentioned_users:
            notify_chat_mentions(conversation, message, mentioned_users)

        return Response(serialized_message, status=status.HTTP_201_CREATED)


class DeleteMessageView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, message_id):
        message = get_object_or_404(Message, id=message_id)
        
        # Only the sender can delete their message
        if message.sender != request.user:
            return Response(
                {"error": "You can only delete your own messages"},
                status=status.HTTP_403_FORBIDDEN
            )
            
        conversation_id = message.conversation.id
        message.delete()
        
        # Notify clients
        from utils.pusher import notify_message_deleted
        notify_message_deleted(conversation_id, message_id)
        
        return Response({"status": "deleted"}, status=status.HTTP_204_NO_CONTENT)


#  Create Direct Conversation
class CreateDirectConversationView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        other_user_id = request.data.get("user_id")

        if not other_user_id:
            return Response(
                {"error": "user_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        other_user = get_object_or_404(User, id=other_user_id, is_active=True)

        if other_user == request.user:
            return Response(
                {"error": "Cannot create conversation with yourself"},
                status=status.HTTP_400_BAD_REQUEST
            )

        existing = Conversation.objects.filter(
            type="DIRECT",
            participants=request.user
        ).filter(participants=other_user).first()

        if existing:
            return Response(
                {"conversation_id": existing.id},
                status=status.HTTP_200_OK
            )

        conversation = Conversation.objects.create(
            type="DIRECT",
            created_by=request.user
        )
        conversation.participants.add(request.user, other_user)

        # 🔔 Notify the other user
        notify_new_conversation(other_user.id, conversation.id, "DIRECT")

        return Response(
            {"conversation_id": conversation.id},
            status=status.HTTP_201_CREATED
        )


class MessageDeliveredView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        conversation_id = request.data.get("conversation_id")
        if not conversation_id:
            return Response({"error": "Conversation ID required"}, status=400)
            
        try:
            conversation = Conversation.objects.get(id=conversation_id, participants=request.user)
            messages = conversation.messages.exclude(sender=request.user).exclude(delivered_to=request.user)
            if messages.exists():
                message_ids = []
                for msg in messages:
                    msg.delivered_to.add(request.user)
                    message_ids.append(msg.id)
                notify_messages_delivered(conversation.id, request.user.id, message_ids)
            return Response({"status": "ok"})
        except Conversation.DoesNotExist:
            return Response({"error": "Conversation not found"}, status=404)


class MessageReadView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        conversation_id = request.data.get("conversation_id")
        if not conversation_id:
            return Response({"error": "Conversation ID required"}, status=400)
            
        try:
            conversation = Conversation.objects.get(id=conversation_id, participants=request.user)
            messages = conversation.messages.exclude(sender=request.user).exclude(read_by=request.user)
            if messages.exists():
                message_ids = []
                for msg in messages:
                    msg.read_by.add(request.user)
                    msg.delivered_to.add(request.user)
                    message_ids.append(msg.id)
                notify_messages_read(conversation.id, request.user.id, message_ids)
            return Response({"status": "ok"})
        except Conversation.DoesNotExist:
            return Response({"error": "Conversation not found"}, status=404)


#  Create Group Conversation
class CreateGroupConversationView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        name = request.data.get("name")
        user_ids = request.data.get("user_ids", [])

        if not name:
            return Response(
                {"error": "Group name required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        conversation = Conversation.objects.create(
            type="GROUP",
            name=name,
            created_by=request.user
        )

        users = User.objects.filter(id__in=user_ids, is_active=True)
        conversation.participants.add(request.user, *users)

        # 🔔 Notify each added member
        for user in users:
            notify_new_conversation(user.id, conversation.id, "GROUP", name=name)

        return Response(
            {"conversation_id": conversation.id},
            status=status.HTTP_201_CREATED
        )


#  Update Group Conversation (name & members)
class UpdateGroupConversationView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, conversation_id):
        conversation = get_object_or_404(
            Conversation,
            id=conversation_id,
            type="GROUP",
            participants=request.user,
        )

        name = request.data.get("name")
        add_user_ids = request.data.get("add_user_ids")
        remove_user_ids = request.data.get("remove_user_ids")
        user_ids = request.data.get("user_ids")

        if name is not None:
            cleaned_name = str(name).strip()
            if not cleaned_name:
                return Response(
                    {"error": "Group name cannot be empty"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            conversation.name = cleaned_name
            conversation.save(update_fields=["name"])

        newly_added_ids = []
        actually_removed_ids = []

        if user_ids is not None:
            target_users = list(User.objects.filter(id__in=user_ids, is_active=True))
            existing_ids = set(conversation.participants.values_list("id", flat=True))
            target_ids = {u.id for u in target_users}
            if not target_ids:
                return Response(
                    {"error": "Group must have at least one member"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            newly_added_ids = list(target_ids - existing_ids)
            actually_removed_ids = list(existing_ids - target_ids)
            conversation.participants.set(target_users)
        else:
            if add_user_ids:
                users_to_add = list(User.objects.filter(id__in=add_user_ids, is_active=True))
                existing_ids = set(conversation.participants.values_list("id", flat=True))
                newly_added_ids = [u.id for u in users_to_add if u.id not in existing_ids]
                if users_to_add:
                    conversation.participants.add(*users_to_add)

            if remove_user_ids:
                existing_ids = set(conversation.participants.values_list("id", flat=True))
                to_remove = [uid for uid in remove_user_ids if uid in existing_ids]
                if to_remove:
                    if len(existing_ids - set(to_remove)) == 0:
                        return Response(
                            {"error": "Group must have at least one member"},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    conversation.participants.remove(*to_remove)
                    actually_removed_ids = to_remove

        # Re-fetch for clean serialization
        conversation = (
            Conversation.objects.prefetch_related("participants")
            .get(id=conversation.id)
        )
        serialized = ConversationSerializer(conversation, context={"request": request}).data

        for uid in newly_added_ids:
            notify_new_conversation(uid, conversation.id, "GROUP", name=conversation.name)

        participant_ids = list(conversation.participants.values_list("id", flat=True))
        notify_group_updated(
            conversation.id,
            serialized,
            participant_ids,
            removed_user_ids=actually_removed_ids,
        )

        return Response(serialized, status=status.HTTP_200_OK)


#  Employee List
class EmployeeListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        users = User.objects.filter(is_active=True).prefetch_related('db_roles').order_by('username')
        # Exclude the requesting user
        # users = users.exclude(id=request.user.id) # Already handled in frontend possibly, but fine.
        from .serializers import UserSerializer
        data = UserSerializer(users, many=True).data
        return Response(data, status=status.HTTP_200_OK)


#  Pusher Auth
class PusherAuthView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        channel_name = request.data.get('channel_name')
        socket_id = request.data.get('socket_id')

        if not channel_name or not socket_id:
            return Response(
                {'error': 'channel_name and socket_id are required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not pusher_client:
            return Response(
                {'error': 'Pusher not initialized'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        if channel_name.startswith('private-user-'):
            user_id = channel_name.split('private-user-')[-1]
            if str(request.user.id) != user_id:
                return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)

        elif channel_name.startswith('private-chat-'):
            chat_id = channel_name.split('private-chat-')[-1]
            if not chat_id.isdigit():
                return Response({'error': 'Invalid channel'}, status=status.HTTP_400_BAD_REQUEST)

            is_participant = Conversation.objects.filter(
                id=int(chat_id),
                participants=request.user
            ).exists()

            if not is_participant:
                return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)
                
        elif channel_name == 'private-leads-updates':
            # Anyone authenticated can listen to leads updates
            pass

        else:
            return Response({'error': 'Channel not allowed'}, status=status.HTTP_403_FORBIDDEN)

        try:
            auth = pusher_client.authenticate(
                channel=channel_name,
                socket_id=socket_id
            )
            return Response(auth, status=status.HTTP_200_OK)
        except Exception as e:
            print(f"[Pusher] Auth error: {e}")
            return Response({'error': 'Auth failed'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)