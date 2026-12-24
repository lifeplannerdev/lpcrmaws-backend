"""The app's calls must not cost more queries as the data grows."""
import gzip
import json
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import requests
from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Role
from chats.models import Conversation, Message
from hr.models import Penalty
from leads.models import FollowUp, Lead, WebhookLog
from leads.tasks import process_meta_webhook
from tasks.models import Task

User = get_user_model()


class Data(APITestCase):
    def setUp(self):
        # Tests must never send live events: settings carry real Pusher keys as defaults.
        quiet = patch('utils.pusher.pusher_client', None)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.me = User.objects.create_superuser(username='boss', password='x', email='b@x.test')
        self.role = Role.objects.create(name='CM')
        self.made = 0

    def add(self, n):
        for _ in range(n):
            i = self.made = self.made + 1
            u = User.objects.create_user(username=f'u{i}', password='x')
            u.db_roles.add(self.role)
            Task.objects.create(title=f't{i}', assigned_to=u, assigned_by=self.me, deadline=date.today() + timedelta(days=3))
            lead = Lead.objects.create(name=f'l{i}', phone=f'90000{i:05d}', assigned_to=u, assigned_by=self.me)
            FollowUp.objects.create(lead=lead, phone_number=lead.phone, follow_up_date=timezone.localtime().date(), assigned_to=u)
            Penalty.objects.create(user=u, act='late', month='December', date=date.today())
            chat = Conversation.objects.create(type='DIRECT', created_by=self.me)
            chat.participants.add(self.me, u)
            Message.objects.create(conversation=chat, sender=u, text='first')
            Message.objects.create(conversation=chat, sender=u, text=f'latest {i}').read_by.add(u)

    def get(self, url, **headers):
        # A fresh user each time, so no permission cache carries over between calls.
        self.client.force_authenticate(User.objects.get(pk=self.me.pk))
        response = self.client.get('/api/' + url, **headers)
        self.assertEqual(response.status_code, 200, url)
        return response

    def queries(self, url):
        with CaptureQueriesContext(connection) as seen:
            self.get(url)
        return len(seen.captured_queries)


class QueryCounts(Data):
    def assert_flat(self, url):
        self.add(2)
        few = self.queries(url)
        self.add(6)
        self.assertEqual(self.queries(url), few, url)

    def test_conversations(self): self.assert_flat('conversations/')
    def test_followups_today(self): self.assert_flat('followups/today/')
    def test_tasks(self): self.assert_flat('tasks/')
    def test_pending_tasks(self): self.assert_flat('tasks/pending/')
    def test_task_employees(self): self.assert_flat('employees/list/')
    def test_chat_people(self): self.assert_flat('employees-list/')
    def test_penalties(self): self.assert_flat('penalties/')

    def test_messages(self):
        self.add(1)
        chat = Conversation.objects.get()
        url = f'messages/{chat.id}/'
        few = self.queries(url)
        for k in range(6):
            Message.objects.create(conversation=chat, sender=User.objects.get(username='u1'), text=str(k))
        self.assertEqual(self.queries(url), few)


class ChatList(Data):
    def test_latest_message_unread_count_and_role(self):
        self.add(2)
        empty = Conversation.objects.create(type='GROUP', name='new', created_by=self.me)
        empty.participants.add(self.me)
        data = self.get('conversations/').json()
        by_text = {c['last_message']['text']: c for c in data if c['last_message']}
        self.assertEqual(set(by_text), {'latest 1', 'latest 2'})
        self.assertEqual(by_text['latest 1']['unread_count'], 2)
        self.assertEqual(by_text['latest 1']['last_message']['sender']['role'], 'CM')
        self.assertIsNone(next(c for c in data if c['name'] == 'new')['last_message'])

    def test_a_person_with_two_roles_keeps_the_first_one(self):
        self.add(1)
        User.objects.get(username='u1').db_roles.add(Role.objects.create(name='AAA'))
        person = next(p for p in self.get('employees-list/').json() if p['username'] == 'u1')
        self.assertEqual(person['role'], 'CM')


class MessagePages(Data):
    def setUp(self):
        super().setUp()
        self.chat = Conversation.objects.create(type='DIRECT', created_by=self.me)
        self.chat.participants.add(self.me)
        self.ids = [Message.objects.create(conversation=self.chat, sender=self.me, text=str(k)).id for k in range(7)]
        Message.objects.update(created_at=timezone.now())  # equal times: the id decides

    def ids_of(self, query=''):
        return [m['id'] for m in self.get(f'messages/{self.chat.id}/{query}').json()]

    def test_without_limit_everything_comes_as_before(self):
        self.assertEqual(self.ids_of(), self.ids)

    def test_newest_then_older_oldest_first(self):
        self.assertEqual(self.ids_of('?limit=3'), self.ids[-3:])
        self.assertEqual(self.ids_of(f'?limit=3&before={self.ids[-3]}'), self.ids[1:4])
        self.assertEqual(self.ids_of(f'?limit=3&before={self.ids[1]}'), self.ids[:1])

    def test_bad_values_are_ignored_and_another_chat_stays_closed(self):
        self.assertEqual(self.ids_of('?limit=abc&before=xyz'), self.ids)
        self.assertEqual(self.ids_of('?limit=-4'), self.ids)
        other = Conversation.objects.create(type='DIRECT', created_by=self.me)
        secret = Message.objects.create(conversation=other, sender=self.me, text='s')
        self.assertNotIn(secret.id, self.ids_of(f'?limit=3&before={secret.id}'))

    def test_a_deleted_anchor_still_reads_what_is_older(self):
        Message.objects.filter(id=self.ids[3]).delete()
        self.assertEqual(self.ids_of(f'?limit=2&before={self.ids[3]}'), self.ids[1:3])

    def test_odd_numbers_do_not_break_it_and_a_page_has_a_maximum(self):
        for query in ('?limit=%C2%B2', '?before=%C2%B2', '?limit=' + '9' * 30, '?before=' + '9' * 30):
            self.assertEqual(self.ids_of(query), self.ids, query)
        Message.objects.bulk_create(
            [Message(conversation=self.chat, sender=self.me, text='x') for _ in range(120)])
        self.assertEqual(len(self.ids_of('?limit=5000')), 100)


class Transport(Data):
    def test_answers_are_compressed_when_asked(self):
        self.add(3)
        response = self.get('tasks/', HTTP_ACCEPT_ENCODING='gzip')
        self.assertEqual(response.headers.get('Content-Encoding'), 'gzip')
        self.assertEqual(json.loads(gzip.decompress(response.content))['count'], 3)

    @override_settings(META_ACCESS_TOKEN='t')
    def test_the_meta_call_gives_up_after_a_while(self):
        from leads.tasks import process_meta_webhook
        payload = {'entry': [{'changes': [{'field': 'leadgen', 'value': {'leadgen_id': '1'}}]}]}
        with patch('leads.tasks.requests.get') as get:
            get.return_value.status_code = 404
            process_meta_webhook(None, payload)
        self.assertEqual(get.call_args.kwargs.get('timeout'), 10)


def leadgen(*ids):
    return {'entry': [{'changes': [{'field': 'leadgen', 'value': {'leadgen_id': i}} for i in ids]}]}


def answer(leadgen_id, status=200):
    reply = MagicMock(status_code=status)
    reply.json.return_value = {'field_data': [
        {'name': 'full_name', 'values': [f'Lead {leadgen_id}']},
        {'name': 'phone_number', 'values': [f'98{leadgen_id:>08}']},
    ]}
    return reply


@override_settings(META_ACCESS_TOKEN='secret-token')
class MetaRetry(APITestCase):
    def setUp(self):
        quiet = patch('utils.pusher.pusher_client', None)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.log = WebhookLog.objects.create(source='META', payload=leadgen('1', '2'))

    def run_task(self, side_effect, retries=0):
        with patch('leads.tasks.requests.get', side_effect=side_effect), \
                patch.object(process_meta_webhook, 'retry', side_effect=Retry()) as retry:
            process_meta_webhook.push_request(retries=retries)
            try:
                process_meta_webhook.run(self.log.id, leadgen('1', '2'))
            except Retry:
                pass
            finally:
                process_meta_webhook.pop_request()
        self.log.refresh_from_db()
        return retry

    def test_only_the_lead_that_timed_out_is_tried_again(self):
        timeout = requests.ConnectTimeout('https://graph.facebook.com/v19.0/1?access_token=secret-token')
        retry = self.run_task([timeout, answer('2')])
        self.assertEqual(list(Lead.objects.values_list('name', flat=True)), ['Lead 2'])
        self.assertEqual(retry.call_args.kwargs['args'], [self.log.id, leadgen('1')])
        self.assertEqual(retry.call_args.kwargs['countdown'], 60)
        self.assertFalse(self.log.processed)
        self.assertNotIn('secret-token', self.log.error_message)

    def test_a_busy_or_broken_meta_is_tried_again_later_each_time(self):
        retry = self.run_task([answer('1', 503), answer('2', 429)], retries=2)
        self.assertEqual(retry.call_args.kwargs['args'], [self.log.id, leadgen('1', '2')])
        self.assertEqual(retry.call_args.kwargs['countdown'], 240)

    def test_after_the_last_try_the_log_keeps_the_missing_lead(self):
        retry = self.run_task([requests.ReadTimeout(), answer('2')], retries=5)
        retry.assert_not_called()
        self.assertFalse(self.log.processed)
        self.assertIn('1', self.log.error_message)

    def test_success_clears_an_earlier_error(self):
        self.log.error_message = 'earlier'
        self.log.save()
        retry = self.run_task([answer('1'), answer('2')], retries=1)
        retry.assert_not_called()
        self.assertTrue(self.log.processed)
        self.assertIsNone(self.log.error_message)
