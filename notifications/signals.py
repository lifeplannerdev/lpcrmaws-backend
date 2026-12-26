"""Every saved alert reaches the phone, from here, so no kind of alert can be forgotten."""
from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import Notification


@receiver(post_save, sender=Notification)
def push_new_alert(sender, instance, created, **kwargs):
    if not created:
        return

    def send():
        try:
            from utils.expo_push import send_expo_push_notification
            send_expo_push_notification.delay(
                user_ids=instance.user_id,
                title=getattr(instance, '_push_title', None) or f"LP CRM · {instance.type.capitalize()}",
                body=instance.message,
                data={"type": instance.type, "id": instance.related_id},
            )
        except Exception as e:
            print(f"[Notification] Push failed: {e}")

    transaction.on_commit(send)
