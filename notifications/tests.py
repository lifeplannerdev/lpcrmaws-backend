from unittest import mock

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase

from leads.models import Lead, RemarkHistory
from notifications.models import Notification

SENDER = 'utils.expo_push.send_expo_push_notification.delay'


def person(name, **fields):
    return get_user_model().objects.create_user(username=name, password='x', **fields)


class EveryAlertPushes(TestCase):
    def setUp(self):
        self.user = person('asha')
        patcher = mock.patch(SENDER)
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    def save(self, **fields):
        with self.captureOnCommitCallbacks(execute=True):
            return Notification.objects.create(user=self.user, type='fee', message='m', **fields)

    def test_a_saved_alert_pushes_once(self):
        self.save(related_id=7)
        self.send.assert_called_once_with(
            user_ids=self.user.id, title='LP CRM · Fee', body='m', data={'type': 'fee', 'id': 7})

    def test_save_notification_keeps_its_title_and_pushes_once(self):
        from utils.pusher import save_notification
        with self.captureOnCommitCallbacks(execute=True):
            save_notification(self.user.id, 'task', 'do it', related_id=3, title='New Task Assigned')
        self.send.assert_called_once_with(
            user_ids=self.user.id, title='New Task Assigned', body='do it', data={'type': 'task', 'id': 3})

    def test_editing_or_reading_an_alert_sends_nothing(self):
        alert = self.save()
        self.send.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            alert.is_read = True
            alert.save()
            list(Notification.objects.all())
        self.send.assert_not_called()

    def test_a_rolled_back_alert_sends_nothing(self):
        with self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    Notification.objects.create(user=self.user, type='fee', message='m')
                    raise ValueError
            except ValueError:
                pass
        self.send.assert_not_called()

    def test_a_failing_sender_keeps_the_alert(self):
        self.send.side_effect = RuntimeError('down')
        self.save()
        self.assertEqual(Notification.objects.count(), 1)

    def test_fee_alerts_push(self):
        from fees.views import _notify_users
        with self.captureOnCommitCallbacks(execute=True):
            _notify_users([self.user], 'fee', 'paid')
        self.send.assert_called_once()

    def test_fee_plan_and_payment_alerts_push(self):
        from types import SimpleNamespace
        from fees.serializers import _notify_fee_stakeholders
        account = SimpleNamespace(company=self.user.company, student=SimpleNamespace(trainer=self.user))
        with self.captureOnCommitCallbacks(execute=True):
            _notify_fee_stakeholders(account, 'plan assigned')
        self.send.assert_called_once()

    def test_a_mention_in_a_lead_remark_pushes(self):
        author = person('sam')
        lead = Lead.objects.create(name='Ravi', phone='9000000001')
        with mock.patch('leads.signals.trigger_pusher'), self.captureOnCommitCallbacks(execute=True):
            RemarkHistory.objects.create(lead=lead, new_remarks='call @asha', changed_by=author)
        mine = [c for c in self.send.call_args_list if c.kwargs['user_ids'] == self.user.id]
        self.assertEqual(len(mine), 1)


class DueSummaryAndList(TestCase):
    def due(self, count, company='FLAG'):
        from datetime import timedelta
        from types import SimpleNamespace
        from django.utils import timezone
        day = timezone.localdate() + timedelta(days=3)
        return [SimpleNamespace(balance_amount=500, due_date=day,
                                account=SimpleNamespace(company=company, student=SimpleNamespace(name=f's{i}')))
                for i in range(count)], day

    def run_job(self, installments):
        from fees import tasks
        with mock.patch.object(tasks.FeeInstallment.objects, 'filter') as found, \
                mock.patch.object(tasks, 'has_dynamic_permission', return_value=True), mock.patch(SENDER):
            found.return_value.select_related.return_value = installments
            tasks.send_daily_fee_reminders()

    def test_one_due_installment_keeps_todays_text(self):
        person('asha', company='FLAG')
        installments, day = self.due(1)
        self.run_job(installments)
        self.assertEqual(list(Notification.objects.values_list('message', flat=True)),
                         [f"Reminder: Fee installment of 500 for s0 is due on {day}."])

    def test_several_due_make_one_alert_per_person(self):
        person('asha', company='FLAG')
        person('ben', company='FLAG')
        installments, day = self.due(5)
        self.run_job(installments)
        self.assertEqual(list(Notification.objects.values_list('message', flat=True)),
                         [f"5 fee installments are due on {day}."] * 2)

    def test_people_are_summarised_within_their_own_company(self):
        person('asha', company='FLAG')
        person('leo', company='LP')
        flag, day = self.due(2, 'FLAG')
        lp, _ = self.due(3, 'LP')
        self.run_job(flag + lp)
        got = dict(Notification.objects.values_list('user__username', 'message'))
        self.assertEqual(got, {'asha': f"2 fee installments are due on {day}.",
                               'leo': f"3 fee installments are due on {day}."})

    def test_list_returns_newest_100_only(self):
        from rest_framework.test import APIClient
        user = person('asha')
        Notification.objects.bulk_create(
            [Notification(user=user, type='fee', message=str(i)) for i in range(101)])
        client = APIClient()
        client.force_authenticate(user)
        data = client.get('/api/notifications/').data
        self.assertEqual(len(data), 100)
        self.assertEqual(set(data[0]), {'id', 'type', 'message', 'by', 'is_read', 'related_id', 'time'})


class SenderTokens(TestCase):
    def test_a_deactivated_person_gets_nothing(self):
        from notifications.models import DevicePushToken
        from utils.expo_push import _send_expo_push_sync
        gone = person('gone', is_active=False)
        DevicePushToken.objects.create(user=gone, token='ExponentPushToken[x]')
        with mock.patch('utils.expo_push.requests.post') as post:
            _send_expo_push_sync(gone.id, 't', 'b')
        post.assert_not_called()
