from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import AppPermission, Role, User
from reports.models import DailyReport
from reports.rules import has_evening, is_lead_user

BLOCK = '[Daily Leads Snapshot]\n[]\n\n[Evening Report]\n'
FILL = 'Fill in the evening report before sending.'
CLOSED = 'This report can no longer be edited.'


def person(name, role, perms=()):
    user = User.objects.create_user(username=name, password='x')
    r, _ = Role.objects.get_or_create(name=role)
    for p in perms:
        r.permissions.add(AppPermission.objects.get_or_create(name=p)[0])
    user.db_roles.add(r)
    return user


@override_settings(EVENING_RULE_FROM=timezone.datetime(2026, 1, 1).date())
class EveningRule(TestCase):
    def setUp(self):
        self.seller = person('seller', 'ADM_EXEC', ['leads:read_own'])
        self.office = person('office', 'ACCOUNTS')
        self.today = timezone.localdate()

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def create(self, user, **body):
        return self.api(user).post('/api/reports/create/', {'name': user.username, **body}, format='multipart')

    def edit(self, report, **body):
        return self.api(report.user).patch(f'/api/reports/{report.id}/edit/', body, format='multipart')

    def old(self, user=None, days=1, **fields):
        values = {'report_text': BLOCK + 'calls', 'next_day_agenda': 'plan', 'name': 'r', **fields}
        return DailyReport.objects.create(user=user or self.seller, report_date=self.today - timedelta(days=days), **values)

    def test_what_counts_as_an_evening_report(self):
        for empty in (None, '  ', BLOCK, BLOCK + '  \n', '[Daily Leads Snapshot]\n[{"a":"[Evening Report]"}]', '[{"id":1}]'):
            self.assertFalse(has_evening(empty), empty)
        for full in (BLOCK + 'did calls', BLOCK.replace('\n', '\r\n') + 'x', 'plain text', '[urgent] calls done'):
            self.assertTrue(has_evening(full), full)

    def test_who_is_a_lead_user(self):
        self.assertTrue(is_lead_user(self.seller))
        self.assertFalse(is_lead_user(self.office))
        self.assertFalse(is_lead_user(person('doc', 'DOCUMENTATION', ['leads:read_own'])))
        self.assertFalse(is_lead_user(person('ops', 'OPS', ['leads:read_own'])))

    def test_a_closed_day_cannot_be_redone_with_a_new_report(self):
        self.old()
        again = self.create(self.seller, report_text=BLOCK + 'new', report_date=self.today - timedelta(days=1))
        self.assertEqual(again.status_code, 400)
        self.assertEqual(again.data['detail'], CLOSED)
        self.assertEqual(self.create(self.seller, report_text=BLOCK + 'today').status_code, 201)

    def test_percentage_counts_lead_text_only(self):
        self.assertEqual(self.old(report_text=BLOCK).completion_percentage, 50)
        self.assertEqual(self.old(report_text=BLOCK + 'x').completion_percentage, 100)

    def test_old_reports_keep_percentage(self):
        with override_settings(EVENING_RULE_FROM=self.today):
            self.assertEqual(self.old(report_text=BLOCK).completion_percentage, 100)

    def test_no_agenda_copy(self):
        self.old(self.office, next_day_agenda='yesterday plan')
        res = self.create(self.office, report_text='done')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertFalse(res.data['next_day_agenda'])
        self.assertEqual(res.data['completion_percentage'], 50)

    def test_submitted_at_waits_for_text(self):
        res = self.create(self.office, next_day_agenda='plan')
        self.assertIsNone(res.data['report_submitted_at'])
        report = DailyReport.objects.get(id=res.data['id'])
        self.assertIsNotNone(self.edit(report, report_text='done').data['report_submitted_at'])

    def test_lead_user_must_fill_the_box(self):
        for body in ({'next_day_agenda': 'plan'}, {'report_text': BLOCK, 'next_day_agenda': 'plan'}, {}):
            res = self.create(self.seller, **body)
            self.assertEqual((res.status_code, res.data.get('detail')), (400, FILL), body)
        self.assertEqual(self.create(self.seller, report_text=BLOCK + 'calls').status_code, 201)
        self.assertEqual(self.create(self.office, next_day_agenda='plan').status_code, 201)

    def test_lead_edit_cannot_empty_the_box(self):
        report = self.old(days=0)
        res = self.edit(report, report_text=BLOCK)
        self.assertEqual((res.status_code, res.data['detail']), (400, FILL))

    def test_same_day_edit_then_closed(self):
        self.assertEqual(self.edit(self.old(days=0), report_text=BLOCK + 'more').status_code, 200)
        res = self.edit(self.old(), report_text=BLOCK + 'late')
        self.assertEqual((res.status_code, res.data['detail']), (403, CLOSED))

    def test_closed_report_takes_no_file_and_no_new_date(self):
        report = self.old()
        res = self.edit(report, attached_files=SimpleUploadedFile('a.xlsx', b'x'))
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.edit(report, report_date=str(self.today)).status_code, 403)
        today = self.old(days=0)
        self.edit(today, report_date=str(self.today + timedelta(days=5)))
        today.refresh_from_db()
        self.assertEqual(today.report_date, self.today)

    def test_rejected_half_of_an_old_report_only(self):
        report = self.old(days=7, report_status='rejected')
        self.assertEqual(self.edit(report, next_day_agenda='changed').status_code, 403)
        # An old website tab sends the other half back unchanged, with Windows line ends.
        res = self.edit(report, report_text=BLOCK.replace('\n', '\r\n') + 'fixed', next_day_agenda='plan')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['report_status'], 'pending')

    def test_approved_half_is_never_changed(self):
        report = self.old(days=0, agenda_status='approved', next_day_agenda='line one\nline two')
        self.assertEqual(self.edit(report, next_day_agenda='other').status_code, 403)
        res = self.edit(report, next_day_agenda='line one\r\nline two', report_text=BLOCK + 'new')
        self.assertEqual(res.status_code, 200, res.data)

    def test_can_edit_fields(self):
        def flags(report):
            data = self.api(report.user).get(f'/api/reports/{report.id}/').data
            return data['can_edit_report'], data['can_edit_agenda']
        self.assertEqual(flags(self.old(days=0)), (True, True))
        self.assertEqual(flags(self.old()), (False, False))
        self.assertEqual(flags(self.old(agenda_status='rejected')), (False, True))
