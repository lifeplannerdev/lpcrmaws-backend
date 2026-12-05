from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from .models import Conversation, Message

User = get_user_model()


class ChatReplyToMessageTests(APITestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username="alice", password="Password123!")
        self.bob = User.objects.create_user(username="bob", password="Password123!")
        self.charlie = User.objects.create_user(username="charlie", password="Password123!")

        self.conv = Conversation.objects.create(type="DIRECT", created_by=self.alice)
        self.conv.participants.add(self.alice, self.bob)

        self.other_conv = Conversation.objects.create(type="DIRECT", created_by=self.alice)
        self.other_conv.participants.add(self.alice, self.charlie)

        self.msg_a = Message.objects.create(
            conversation=self.conv,
            sender=self.alice,
            text="Original message A",
        )
        self.other_msg = Message.objects.create(
            conversation=self.other_conv,
            sender=self.charlie,
            text="Secret message in other conversation",
        )

    @patch("chats.views.notify_new_message")
    def test_send_message_with_reply_to_succeeds_and_notifies(self, mock_notify):
        self.client.force_authenticate(user=self.bob)
        res = self.client.post(
            reverse("send-message"),
            {
                "conversation_id": self.conv.id,
                "text": "Replying to A",
                "reply_to": self.msg_a.id,
                "client_id": "opt-123",
            },
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        data = res.json()
        self.assertIsNotNone(data["reply_to"])
        self.assertEqual(data["reply_to"]["id"], self.msg_a.id)
        self.assertEqual(data["reply_to"]["sender"]["id"], self.alice.id)
        self.assertEqual(data["reply_to"]["sender"]["username"], "alice")
        self.assertEqual(data["reply_to"]["text"], "Original message A")
        self.assertIsNone(data["reply_to"]["file"])
        self.assertIn("created_at", data["reply_to"])

        mock_notify.assert_called_once()
        conv_arg, payload_arg = mock_notify.call_args[0]
        self.assertEqual(conv_arg, self.conv.id)
        self.assertEqual(payload_arg["reply_to"]["id"], self.msg_a.id)

    def test_message_list_includes_reply_to(self):
        reply_msg = Message.objects.create(
            conversation=self.conv,
            sender=self.bob,
            text="Reply B",
            reply_to=self.msg_a,
        )
        self.client.force_authenticate(user=self.alice)
        res = self.client.get(reverse("message-list", args=[self.conv.id]))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        items = res.json()
        by_id = {m["id"]: m for m in items}
        self.assertIsNone(by_id[self.msg_a.id]["reply_to"])
        self.assertEqual(by_id[reply_msg.id]["reply_to"]["id"], self.msg_a.id)
        self.assertEqual(by_id[reply_msg.id]["reply_to"]["text"], "Original message A")

    @patch("chats.views.notify_new_message")
    def test_reply_to_reply_does_not_nest_recursively(self, _mock_notify):
        msg_b = Message.objects.create(
            conversation=self.conv,
            sender=self.bob,
            text="Reply B",
            reply_to=self.msg_a,
        )
        self.client.force_authenticate(user=self.alice)
        res = self.client.post(
            reverse("send-message"),
            {
                "conversation_id": self.conv.id,
                "text": "Reply C",
                "reply_to": msg_b.id,
            },
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        data = res.json()
        self.assertEqual(data["reply_to"]["id"], msg_b.id)
        self.assertNotIn("reply_to", data["reply_to"])

    @patch("chats.views.notify_new_message")
    def test_reply_to_message_in_other_conversation_rejected(self, mock_notify):
        self.client.force_authenticate(user=self.alice)
        initial_count = Message.objects.filter(conversation=self.conv).count()
        res = self.client.post(
            reverse("send-message"),
            {
                "conversation_id": self.conv.id,
                "text": "Cross-conv leak attempt",
                "reply_to": self.other_msg.id,
            },
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Message.objects.filter(conversation=self.conv).count(), initial_count)
        mock_notify.assert_not_called()

    @patch("chats.views.notify_new_message")
    def test_reply_to_invalid_or_nonexistent_id_rejected(self, mock_notify):
        self.client.force_authenticate(user=self.alice)
        for bad_id in ("abc", 999999):
            res = self.client.post(
                reverse("send-message"),
                {
                    "conversation_id": self.conv.id,
                    "text": "Bad reply target",
                    "reply_to": bad_id,
                },
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        mock_notify.assert_not_called()

    @patch("utils.pusher.notify_message_deleted")
    def test_deleting_parent_message_sets_reply_to_null(self, mock_deleted):
        reply_msg = Message.objects.create(
            conversation=self.conv,
            sender=self.bob,
            text="Still here after parent delete",
            reply_to=self.msg_a,
        )
        self.client.force_authenticate(user=self.alice)
        del_res = self.client.delete(reverse("delete-message", args=[self.msg_a.id]))
        self.assertEqual(del_res.status_code, status.HTTP_204_NO_CONTENT)
        mock_deleted.assert_called_once_with(self.conv.id, self.msg_a.id)

        reply_msg.refresh_from_db()
        self.assertIsNone(reply_msg.reply_to)

        list_res = self.client.get(reverse("message-list", args=[self.conv.id]))
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        items = list_res.json()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], reply_msg.id)
        self.assertIsNone(items[0]["reply_to"])

    @patch("chats.views.notify_new_message")
    def test_reply_to_file_only_message(self, _mock_notify):
        uploaded = SimpleUploadedFile("notes.txt", b"hello file", content_type="text/plain")
        file_msg = Message.objects.create(
            conversation=self.conv,
            sender=self.alice,
            text=None,
            file=uploaded,
        )
        self.client.force_authenticate(user=self.bob)
        res = self.client.post(
            reverse("send-message"),
            {
                "conversation_id": self.conv.id,
                "text": "Got your file",
                "reply_to": file_msg.id,
            },
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        data = res.json()
        self.assertEqual(data["reply_to"]["id"], file_msg.id)
        self.assertIsNone(data["reply_to"]["text"])
        self.assertTrue(data["reply_to"]["file"])

    @patch("chats.views.notify_new_message")
    def test_send_message_without_reply_to_backwards_compatible(self, _mock_notify):
        self.client.force_authenticate(user=self.alice)
        res_omitted = self.client.post(
            reverse("send-message"),
            {"conversation_id": self.conv.id, "text": "Plain message"},
        )
        self.assertEqual(res_omitted.status_code, status.HTTP_201_CREATED)
        self.assertIsNone(res_omitted.json()["reply_to"])

        res_empty = self.client.post(
            reverse("send-message"),
            {"conversation_id": self.conv.id, "text": "Empty reply_to", "reply_to": ""},
        )
        self.assertEqual(res_empty.status_code, status.HTTP_201_CREATED)
        self.assertIsNone(res_empty.json()["reply_to"])


class ChatUnreadCountTests(APITestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username="alice_unread", password="Password123!")
        self.bob = User.objects.create_user(username="bob_unread", password="Password123!")
        self.charlie = User.objects.create_user(username="charlie_unread", password="Password123!")

        self.conv_ab = Conversation.objects.create(type="DIRECT", created_by=self.alice)
        self.conv_ab.participants.add(self.alice, self.bob)

        self.conv_ac = Conversation.objects.create(type="DIRECT", created_by=self.alice)
        self.conv_ac.participants.add(self.alice, self.charlie)

    def test_conversation_list_returns_accurate_unread_count_and_clears_on_read(self):
        # Bob sends 2 messages to Alice; Alice sends 1 message to Bob
        Message.objects.create(conversation=self.conv_ab, sender=self.bob, text="Hi Alice 1")
        Message.objects.create(conversation=self.conv_ab, sender=self.bob, text="Hi Alice 2")
        Message.objects.create(conversation=self.conv_ab, sender=self.alice, text="My own msg")
        # Charlie sends 1 message to Alice
        Message.objects.create(conversation=self.conv_ac, sender=self.charlie, text="Hey Alice")

        self.client.force_authenticate(user=self.alice)
        res = self.client.get(reverse("conversation-list"))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        by_id = {c["id"]: c for c in res.json()}
        self.assertEqual(by_id[self.conv_ab.id]["unread_count"], 2)
        self.assertEqual(by_id[self.conv_ac.id]["unread_count"], 1)

        # Mark conv_ab as read
        with patch("chats.views.notify_messages_read") as mock_read:
            read_res = self.client.post(
                reverse("message-read"),
                {"conversation_id": self.conv_ab.id},
                format="json",
            )
            self.assertEqual(read_res.status_code, status.HTTP_200_OK)
            mock_read.assert_called_once()

        res_after = self.client.get(reverse("conversation-list"))
        by_id_after = {c["id"]: c for c in res_after.json()}
        self.assertEqual(by_id_after[self.conv_ab.id]["unread_count"], 0)
        self.assertEqual(by_id_after[self.conv_ac.id]["unread_count"], 1)


class GroupUpdateTests(APITestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username="alice_grp", password="Password123!")
        self.bob = User.objects.create_user(username="bob_grp", password="Password123!")
        self.charlie = User.objects.create_user(username="charlie_grp", password="Password123!")
        self.group = Conversation.objects.create(type="GROUP", name="Old Name", created_by=self.alice)
        self.group.participants.add(self.alice, self.bob)

    @patch("chats.views.notify_group_updated")
    @patch("chats.views.notify_new_conversation")
    def test_update_group_name_and_members(self, mock_new_conv, mock_group_updated):
        self.client.force_authenticate(user=self.bob)
        res = self.client.patch(
            reverse("update-group", args=[self.group.id]),
            {
                "name": "Media Team Updated",
                "add_user_ids": [self.charlie.id],
                "remove_user_ids": [self.bob.id],
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        data = res.json()
        self.assertEqual(data["name"], "Media Team Updated")
        participant_ids = {p["id"] for p in data["participants"]}
        self.assertEqual(participant_ids, {self.alice.id, self.charlie.id})
        mock_new_conv.assert_called_once_with(self.charlie.id, self.group.id, "GROUP", name="Media Team Updated")
        mock_group_updated.assert_called_once()


class ChatMentionTests(APITestCase):
    def setUp(self):
        self.alice = User.objects.create_user(
            username="alice_m", password="Password123!", first_name="Alice", last_name="One"
        )
        self.bob = User.objects.create_user(
            username="bob_m", password="Password123!", first_name="Bob", last_name="Two"
        )
        self.outsider = User.objects.create_user(
            username="outsider_m", password="Password123!"
        )
        self.group = Conversation.objects.create(type="GROUP", name="Media Team", created_by=self.alice)
        self.group.participants.add(self.alice, self.bob)

    @patch("chats.views.notify_chat_mentions")
    @patch("chats.views.notify_new_message")
    def test_send_message_with_explicit_mentions_filters_to_participants(self, mock_new_msg, mock_mentions):
        self.client.force_authenticate(user=self.alice)
        res = self.client.post(
            reverse("send-message"),
            {
                "conversation_id": self.group.id,
                "text": "Hey @bob_m please check this",
                "mentions": f"[{self.bob.id}, {self.alice.id}, {self.outsider.id}]",
            },
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        data = res.json()
        mention_ids = [m["id"] for m in data["mentions"]]
        self.assertEqual(mention_ids, [self.bob.id])
        mock_new_msg.assert_called_once()
        mock_mentions.assert_called_once()
        _, _, notified_users = mock_mentions.call_args[0]
        self.assertEqual([u.id for u in notified_users], [self.bob.id])

    @patch("chats.views.notify_chat_mentions")
    @patch("chats.views.notify_new_message")
    def test_send_message_parses_at_username_from_text(self, _mock_new_msg, mock_mentions):
        self.client.force_authenticate(user=self.alice)
        res = self.client.post(
            reverse("send-message"),
            {
                "conversation_id": self.group.id,
                "text": "Ping @BOB_M and @outsider_m",
            },
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        data = res.json()
        self.assertEqual([m["id"] for m in data["mentions"]], [self.bob.id])
        mock_mentions.assert_called_once()

    @patch("chats.views.notify_chat_mentions")
    @patch("chats.views.notify_new_message")
    def test_unread_mention_count_in_conversation_list(self, _mock_new_msg, _mock_mentions):
        self.client.force_authenticate(user=self.alice)
        self.client.post(
            reverse("send-message"),
            {"conversation_id": self.group.id, "text": "Hello @bob_m"},
        )
        self.client.post(
            reverse("send-message"),
            {"conversation_id": self.group.id, "text": "Another message without mention"},
        )

        self.client.force_authenticate(user=self.bob)
        res = self.client.get(reverse("conversation-list"))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        conv_data = res.json()[0]
        self.assertEqual(conv_data["unread_count"], 2)
        self.assertEqual(conv_data["unread_mention_count"], 1)

        with patch("chats.views.notify_messages_read"):
            self.client.post(
                reverse("message-read"),
                {"conversation_id": self.group.id},
                format="json",
            )

        res_after = self.client.get(reverse("conversation-list"))
        conv_after = res_after.json()[0]
        self.assertEqual(conv_after["unread_count"], 0)
        self.assertEqual(conv_after["unread_mention_count"], 0)


class ConversationUnreadCountTests(APITestCase):
    """Regression: a message read by me must stay read when other members read it too."""

    def setUp(self):
        self.alice = User.objects.create_user(username="alice_u", password="Password123!")
        self.bob = User.objects.create_user(username="bob_u", password="Password123!")
        self.charlie = User.objects.create_user(username="charlie_u", password="Password123!")
        self.conv = Conversation.objects.create(type="GROUP", name="Media", created_by=self.alice)
        self.conv.participants.add(self.alice, self.bob, self.charlie)
        self.msg = Message.objects.create(conversation=self.conv, sender=self.alice, text="Good")

    def _unread(self, user):
        self.client.force_authenticate(user=user)
        res = self.client.get(reverse("conversation-list"))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        row = next(c for c in res.json() if c["id"] == self.conv.id)
        return row["unread_count"], row["unread_mention_count"]

    def test_unread_until_read(self):
        self.assertEqual(self._unread(self.bob)[0], 1)
        self.assertEqual(self._unread(self.charlie)[0], 1)

    def test_read_stays_read_when_other_member_also_reads(self):
        self.msg.read_by.add(self.bob)
        self.msg.read_by.add(self.charlie)
        self.assertEqual(self._unread(self.bob), (0, 0))
        self.assertEqual(self._unread(self.charlie), (0, 0))

    def test_only_reader_cleared_others_still_unread(self):
        self.msg.read_by.add(self.bob)
        self.msg.mentions.add(self.charlie)
        self.msg.read_by.add(self.alice)  # a third reader row
        self.assertEqual(self._unread(self.bob)[0], 0)
        self.assertEqual(self._unread(self.charlie), (1, 1))
