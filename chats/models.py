from django.db import models
from django.conf import settings


User = settings.AUTH_USER_MODEL


class Conversation(models.Model):
    CONVERSATION_TYPE = (
        ("DIRECT", "Direct"),
        ("GROUP", "Group"),
    )
    type = models.CharField(max_length=10, choices=CONVERSATION_TYPE)
    name = models.CharField(max_length=255, blank=True, null=True)
    participants = models.ManyToManyField(User)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name="created_conversations"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.type} - {self.id}"


class Message(models.Model):
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name="messages"
    )
    sender = models.ForeignKey(User, on_delete=models.CASCADE)
    text = models.TextField(blank=True, null=True)

    file = models.FileField(upload_to='chats/messages/', blank=True, null=True, verbose_name='file')
    reply_to = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replies",
    )

    client_id = models.CharField(max_length=255, blank=True, null=True)
    delivered_to = models.ManyToManyField(User, related_name="delivered_messages", blank=True)
    read_by = models.ManyToManyField(User, related_name="read_messages", blank=True)
    mentions = models.ManyToManyField(User, related_name="mentioned_in_messages", blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['conversation', '-created_at'], name='chat_msg_conv_time_idx')]

    def __str__(self):
        return f"Message {self.id} by {self.sender}"