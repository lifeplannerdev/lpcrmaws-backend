import logging
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import InMemoryStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from mailcenter.models import EmailAttachment, EmailMessage, MailAccount

User = get_user_model()


class FakeGmail:
    """Stands in for the Gmail API: records which mailbox each message left from."""
    sent_from = []

    def __init__(self, account):
        self.account = account

    def send_raw(self, raw, thread_id=None):
        self.sent_from.append(self.account.email)
        return {'id': f'gmail-{len(self.sent_from)}', 'threadId': 'thread-1'}

    def get_message_headers(self, message_id):
        return {}

    def delete_draft(self, draft_id):
        pass


class MailAccessTestBase(APITestCase):
    def setUp(self):
        logging.disable(logging.WARNING)  # expected 4xx request logs
        self.addCleanup(logging.disable, logging.NOTSET)
        FakeGmail.sent_from = []
        gmail = patch('mailcenter.services.GmailClient', FakeGmail)
        gmail.start()
        self.addCleanup(gmail.stop)
        storage = patch.object(EmailAttachment._meta.get_field('file'), 'storage', InMemoryStorage())
        storage.start()
        self.addCleanup(storage.stop)

        self.boss = self._user('boss')
        self.colleague = self._user('colleague')
        self.outsider = self._user('outsider')
        self.admin = self._user('admin', ['mail:manage'])
        self.boss_box = self._account('boss@example.com', self.boss, self.colleague)
        self.outsider_box = self._account('outsider@example.com', self.outsider)
        self.draft = self._message(self.boss, self.boss_box)

    def _user(self, username, permissions=('mail:use',)):
        return User.objects.create_user(
            username=username, password='Password123!', company='LP', permissions=list(permissions))

    def _account(self, email, *users):
        account = MailAccount.objects.create(
            email=email, status=MailAccount.STATUS_CONNECTED, module_scope=MailAccount.SCOPE_EXECUTIVE)
        account.assigned_users.set(users)
        return account

    def _message(self, author, account, **extra):
        return EmailMessage.objects.create(**{
            'created_by': author, 'account': account, 'to': ['x@example.com'],
            'subject': 'Original', 'body_html': '<p>Hello</p>', **extra})


class SendNowAccessTests(MailAccessTestBase):
    url = '/api/mail/messages/send_now/'

    def _send(self, user, **data):
        self.client.force_authenticate(user)
        return self.client.post(self.url, data, format='json')

    def test_cannot_send_another_users_draft(self):
        for key in ('id', 'draft_id'):
            response = self._send(self.outsider, **{key: self.draft.pk, 'subject': 'Hijacked'})
            self.assertEqual(response.status_code, 404, response.content)
        self.draft.refresh_from_db()
        self.assertEqual(
            (self.draft.subject, self.draft.state, self.draft.created_by), ('Original', 'draft', self.boss))
        self.assertEqual(FakeGmail.sent_from, [])

    def test_cannot_take_over_another_users_draft_through_own_mailbox(self):
        response = self._send(self.outsider, id=self.draft.pk, account=self.outsider_box.pk)
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(FakeGmail.sent_from, [])

    def test_own_draft_cannot_leave_from_a_mailbox_the_user_may_not_use(self):
        mine = self._message(self.outsider, self.boss_box)
        response = self._send(self.outsider, id=mine.pk)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(FakeGmail.sent_from, [])

    def test_owner_can_send_own_draft(self):
        response = self._send(self.boss, id=self.draft.pk, account=self.boss_box.pk)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(FakeGmail.sent_from, ['boss@example.com'])

    def test_colleague_on_the_same_mailbox_can_send_the_draft(self):
        response = self._send(self.colleague, id=self.draft.pk)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(FakeGmail.sent_from, ['boss@example.com'])

    def test_mail_admin_can_send_any_draft(self):
        response = self._send(self.admin, id=self.draft.pk)
        self.assertEqual(response.status_code, 200, response.content)

    def test_new_message_without_draft_id_still_sends(self):
        response = self._send(
            self.outsider, account=self.outsider_box.pk, to=['x@example.com'], subject='Hi', body_html='<p>a</p>')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(FakeGmail.sent_from, ['outsider@example.com'])


class AttachmentAccessTests(MailAccessTestBase):
    url = '/api/mail/attachments/'

    def _attachment(self, message):
        attachment = EmailAttachment(message=message, filename='secret.txt')
        attachment.file.save('secret.txt', ContentFile(b'secret'), save=True)
        return attachment

    def _add(self, user, message):
        self.client.force_authenticate(user)
        return self.client.post(self.url, {
            'message': message.pk, 'filename': 'a.txt', 'file': SimpleUploadedFile('a.txt', b'a')}, format='multipart')

    def _download(self, user, attachment):
        self.client.force_authenticate(None)
        return self.client.get(f'{self.url}{attachment.pk}/download/', {'token': str(AccessToken.for_user(user))})

    def test_cannot_add_to_another_users_draft(self):
        self.assertEqual(self._add(self.outsider, self.draft).status_code, 400)
        self.assertFalse(self.draft.attachments.exists())

    def test_cannot_delete_another_users_attachment(self):
        attachment = self._attachment(self.draft)
        self.client.force_authenticate(self.outsider)
        self.assertEqual(self.client.delete(f'{self.url}{attachment.pk}/').status_code, 404)
        self.assertTrue(EmailAttachment.objects.filter(pk=attachment.pk).exists())

    def test_cannot_download_another_users_attachment(self):
        attachment = self._attachment(self.draft)
        self.assertEqual(self._download(self.outsider, attachment).status_code, 404)

    def test_people_who_can_see_the_message_can_add_download_and_delete(self):
        for user in (self.boss, self.colleague, self.admin):
            added = self._add(user, self.draft)
            self.assertEqual(added.status_code, 201, added.content)
            attachment = EmailAttachment.objects.get(pk=added.data['id'])
            self.assertEqual(self._download(user, attachment).status_code, 302)
            self.client.force_authenticate(user)
            self.assertEqual(self.client.delete(f'{self.url}{attachment.pk}/').status_code, 204)

    def test_author_can_download_after_the_mailbox_was_removed(self):
        attachment = self._attachment(self._message(self.outsider, None, state='sent'))
        self.assertEqual(self._download(self.outsider, attachment).status_code, 302)

    def test_malformed_attachment_id_is_not_found(self):
        token = str(AccessToken.for_user(self.boss))
        self.assertEqual(self.client.get(f'{self.url}undefined/download/', {'token': token}).status_code, 404)
