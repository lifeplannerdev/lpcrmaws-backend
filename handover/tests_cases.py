import logging

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from credentials.models import Credential
from handover.models import HandoverAuditLog, HandoverCase, HandoverCaseItem, HandoverItem

User = get_user_model()
URL = '/api/handover/cases/'
PLAINTEXT = 'S3cretPW!'


def make_user(username, company='FDS', permissions=None, **extra):
    return User.objects.create_user(
        username=username, password='Password123!', company=company, permissions=permissions or [], **extra,
    )


def results(response):
    data = response.json()
    return data['results'] if isinstance(data, dict) and 'results' in data else data


@override_settings(FERNET_KEY=Fernet.generate_key().decode())
class CaseApiTestBase(APITestCase):
    def setUp(self):
        logging.disable(logging.WARNING)  # expected 4xx request logs
        self.addCleanup(logging.disable, logging.NOTSET)
        self.manager = make_user('mgr', 'FDS', ['handover:manage'])
        self.leaver = make_user('leaver', 'FDS')
        self.successor = make_user('succ', 'FDS')

    def _auth(self, user):
        self.client.force_authenticate(User.objects.get(pk=user.pk))

    def _item(self, holder, title='t', item_type='NOTE', status='ACTIVE', **extra):
        return HandoverItem.objects.create(
            company=holder.company, holder=holder, item_type=item_type, title=title, status=status,
            created_by=self.manager, **extra,
        )

    def _credential(self, creator):
        credential = Credential(title='Portal', username='u', web_mail='u@x.com', created_by=creator)
        credential.set_password(PLAINTEXT)
        credential.save()
        return credential

    def _open(self, leaver=None, successor=None, **extra):
        self._auth(self.manager)
        body = {'leaver': (leaver or self.leaver).id, **extra}
        if successor is not None:
            body['successor'] = successor.id
        response = self.client.post(URL, body, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def _resolve(self, case_id, row_id, **body):
        return self.client.post(f'{URL}{case_id}/items/{row_id}/resolve/', body, format='json')

    def _post(self, case_id, action, body=None):
        return self.client.post(f'{URL}{case_id}/{action}/', body or {}, format='json')

    def _ready_case(self, item_type='NOTE', credential=None, **open_extra):
        """Open a case with one item, reassign it to the successor, request sign-off and sign off."""
        item = self._item(self.leaver, 'thing', item_type=item_type, credential=credential)
        case = self._open(successor=self.successor, **open_extra)
        row_id = case['rows'][0]['id']
        response = self._resolve(case['id'], row_id, action='REASSIGN', rotation_confirmed=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self._post(case['id'], 'request-signoff').status_code, 200)
        self._auth(self.successor)
        self.assertEqual(self._post(case['id'], 'signoff').status_code, 200)
        self._auth(self.manager)
        return case['id'], item


class OpenCaseTests(CaseApiTestBase):
    def test_open_case_builds_checklist_from_active_items(self):
        login = self._item(self.leaver, 'Portal login', item_type='LOGIN')
        note = self._item(self.leaver, 'Duties note')
        self._item(self.leaver, 'Old', status='RETIRED')
        self._item(self.successor, 'Not the leaver')
        case = self._open(last_working_day='2026-12-31', reason='Resigned')

        self.assertEqual(case['status'], 'IN_PROGRESS')
        self.assertEqual(case['company'], 'FDS')
        self.assertEqual(case['outstanding_count'], 2)
        rows = case['rows']
        self.assertEqual([row['item'] for row in rows], sorted([login.id, note.id]))
        by_item = {row['item']: row for row in rows}
        self.assertEqual(by_item[login.id]['title_snapshot'], 'Portal login')
        self.assertEqual(by_item[login.id]['type_snapshot'], 'LOGIN')
        self.assertTrue(all(row['action'] == 'PENDING' for row in rows))
        self.assertTrue(HandoverAuditLog.objects.filter(action='OPEN', case_id=case['id']).exists())

    def test_leaver_cannot_be_own_successor(self):
        self._auth(self.manager)
        response = self.client.post(URL, {'leaver': self.leaver.id, 'successor': self.leaver.id}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(HandoverCase.objects.exists())

    def test_inactive_successor_rejected(self):
        self.successor.is_active = False
        self.successor.save()
        self._auth(self.manager)
        response = self.client.post(URL, {'leaver': self.leaver.id, 'successor': self.successor.id}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(HandoverCase.objects.exists())

    def test_second_open_case_for_same_leaver_rejected(self):
        self._open()
        response = self.client.post(URL, {'leaver': self.leaver.id}, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(HandoverCase.objects.count(), 1)

    def test_open_requires_manage(self):
        self._auth(make_user('viewer', 'FDS', ['handover:view_all']))
        response = self.client.post(URL, {'leaver': self.leaver.id}, format='json')
        self.assertEqual(response.status_code, 403)

    def test_leaver_in_other_company_is_404(self):
        flag_leaver = make_user('flag-leaver', 'FLAG')
        self._auth(self.manager)
        response = self.client.post(URL, {'leaver': flag_leaver.id}, format='json')
        self.assertEqual(response.status_code, 404)
        self.assertFalse(HandoverCase.objects.exists())


class CaseScopeTests(CaseApiTestBase):
    def test_cross_company_case_is_404(self):
        flag_manager = make_user('flag-mgr', 'FLAG', ['handover:manage'])
        flag_leaver = make_user('flag-leaver', 'FLAG')
        self._auth(flag_manager)
        response = self.client.post(URL, {'leaver': flag_leaver.id}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        flag_case_id = response.json()['id']

        self._auth(self.manager)
        self.assertEqual(results(self.client.get(URL)), [])
        self.assertEqual(self.client.get(f'{URL}{flag_case_id}/').status_code, 404)
        self.assertEqual(self._post(flag_case_id, 'cancel').status_code, 404)
        self.assertEqual(HandoverCase.objects.get(pk=flag_case_id).status, 'IN_PROGRESS')

    def test_retrieve_writes_view_audit_row(self):
        case = self._open()
        response = self.client.get(f'{URL}{case["id"]}/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(HandoverAuditLog.objects.filter(action='VIEW_CASE', case_id=case['id']).exists())

    def test_view_own_user_sees_case_but_cannot_manage_it(self):
        case = self._open()
        leaver = User.objects.get(pk=self.leaver.pk)
        leaver.permissions = ['handover:view_own']
        leaver.save()
        self._auth(leaver)
        self.assertEqual(self.client.get(f'{URL}{case["id"]}/').status_code, 200)
        self.assertEqual(self._post(case['id'], 'cancel').status_code, 403)


class ResolveTests(CaseApiTestBase):
    def test_reassign_defaults_to_successor_and_retire_clears_holder(self):
        self._item(self.leaver, 'a')
        case = self._open(successor=self.successor)
        row_id = case['rows'][0]['id']
        response = self._resolve(case['id'], row_id, action='REASSIGN', note='hand over')
        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()['rows'][0]
        self.assertEqual(row['new_holder'], self.successor.id)
        self.assertEqual(row['resolved_by'], self.manager.id)
        self.assertEqual(response.json()['outstanding_count'], 0)
        self.assertTrue(HandoverAuditLog.objects.filter(action='REASSIGN', case_id=case['id']).exists())

        response = self._resolve(case['id'], row_id, action='RETIRE')
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['rows'][0]['new_holder'])

    def test_reassign_without_any_holder_rejected(self):
        self._item(self.leaver, 'a')
        case = self._open()
        response = self._resolve(case['id'], case['rows'][0]['id'], action='REASSIGN')
        self.assertEqual(response.status_code, 400)

    def test_resolve_rejected_when_case_not_in_progress(self):
        self._item(self.leaver, 'a')
        case = self._open()
        self.assertEqual(self._post(case['id'], 'cancel').status_code, 200)
        response = self._resolve(case['id'], case['rows'][0]['id'], action='RETIRE')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(HandoverCaseItem.objects.get().action, 'PENDING')

    def test_add_item_creates_register_item_and_row(self):
        case = self._open()
        response = self._post(case['id'], 'add-item', {
            'item_type': 'PHONE', 'title': 'Office SIM', 'phone_number': '+911234', 'holder': self.successor.id,
        })
        self.assertEqual(response.status_code, 201, response.content)
        item = HandoverItem.objects.get(title='Office SIM')
        self.assertEqual(item.holder, self.leaver)
        self.assertEqual(item.company, 'FDS')
        self.assertEqual(item.created_by, self.manager)
        self.assertEqual([row['item'] for row in response.json()['rows']], [item.id])
        self.assertEqual(response.json()['rows'][0]['action'], 'PENDING')

        self._post(case['id'], 'cancel')
        response = self._post(case['id'], 'add-item', {'item_type': 'NOTE', 'title': 'late'})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(HandoverItem.objects.filter(title='late').exists())

    def test_set_successor(self):
        case = self._open()
        response = self._post(case['id'], 'successor', {'successor': self.successor.id})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['successor'], self.successor.id)
        response = self._post(case['id'], 'successor', {'successor': self.leaver.id})
        self.assertEqual(response.status_code, 400)


class SignoffTests(CaseApiTestBase):
    def test_request_signoff_blocked_with_pending_rows(self):
        self._item(self.leaver, 'a')
        case = self._open(successor=self.successor)
        response = self._post(case['id'], 'request-signoff')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(HandoverCase.objects.get().status, 'IN_PROGRESS')

    def test_request_signoff_blocked_until_rotation_confirmed(self):
        self._item(self.leaver, 'Portal', item_type='LOGIN')
        case = self._open(successor=self.successor)
        row_id = case['rows'][0]['id']
        self.assertEqual(self._resolve(case['id'], row_id, action='REASSIGN').status_code, 200)
        self.assertEqual(self._post(case['id'], 'request-signoff').status_code, 400)
        self.assertEqual(HandoverCase.objects.get().status, 'IN_PROGRESS')

        self._resolve(case['id'], row_id, action='REASSIGN', rotation_confirmed=True)
        response = self._post(case['id'], 'request-signoff')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['status'], 'AWAITING_SIGNOFF')

    def test_only_successor_or_signoff_perm_can_sign_off(self):
        self._item(self.leaver, 'a')
        case = self._open(successor=self.successor)
        self._resolve(case['id'], case['rows'][0]['id'], action='RETIRE')
        self.assertEqual(self._post(case['id'], 'request-signoff').status_code, 200)

        self._auth(make_user('viewer', 'FDS', ['handover:view_all']))
        self.assertEqual(self._post(case['id'], 'signoff').status_code, 403)
        self._auth(self.manager)
        self.assertEqual(self._post(case['id'], 'signoff').status_code, 403)
        self.assertIsNone(HandoverCase.objects.get().signed_off_by)

        self._auth(self.successor)  # no handover permissions at all, but named successor
        response = self._post(case['id'], 'signoff')
        self.assertEqual(response.status_code, 200, response.content)
        case_obj = HandoverCase.objects.get()
        self.assertEqual(case_obj.signed_off_by, self.successor)
        self.assertIsNotNone(case_obj.signed_off_at)
        self.assertTrue(HandoverAuditLog.objects.filter(action='SIGNOFF', case=case_obj).exists())

    def test_signoff_permission_holder_can_sign_off(self):
        self._item(self.leaver, 'a')
        case = self._open(successor=self.successor)
        self._resolve(case['id'], case['rows'][0]['id'], action='RETIRE')
        self._post(case['id'], 'request-signoff')
        self._auth(make_user('signer', 'FDS', ['handover:signoff', 'handover:view_all']))
        self.assertEqual(self._post(case['id'], 'signoff').status_code, 200)


class CloseTests(CaseApiTestBase):
    def test_close_transfers_items_and_vault_ownership(self):
        credential = self._credential(self.leaver)
        case_id, item = self._ready_case(item_type='LOGIN', credential=credential)
        retired = HandoverItem.objects.create(
            company='FDS', holder=self.leaver, item_type='NOTE', title='gone', created_by=self.manager,
        )
        HandoverCaseItem.objects.create(
            case_id=case_id, item=retired, action='RETIRE', title_snapshot='gone', type_snapshot='NOTE',
        )
        response = self._post(case_id, 'close')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['status'], 'CLOSED')
        self.assertFalse(response.json()['leaver_deactivated'])

        item.refresh_from_db()
        self.assertEqual(item.holder, self.successor)
        self.assertEqual(item.status, 'TRANSFERRED')
        retired.refresh_from_db()
        self.assertEqual(retired.status, 'RETIRED')
        self.assertEqual(retired.holder, self.leaver)
        credential.refresh_from_db()
        self.assertEqual(credential.created_by, self.successor)
        self.assertIn(self.successor, credential.shared_users.all())
        case = HandoverCase.objects.get(pk=case_id)
        self.assertIsNotNone(case.closed_at)
        self.assertTrue(HandoverAuditLog.objects.filter(action='CLOSE', case=case).exists())

    def test_close_requires_signoff(self):
        self._item(self.leaver, 'a')
        case = self._open(successor=self.successor)
        self._resolve(case['id'], case['rows'][0]['id'], action='RETIRE')
        self._post(case['id'], 'request-signoff')
        self.assertEqual(self._post(case['id'], 'close').status_code, 409)
        self.assertEqual(HandoverItem.objects.get().status, 'ACTIVE')

    def test_close_twice_returns_409_and_changes_nothing(self):
        case_id, item = self._ready_case()
        self.assertEqual(self._post(case_id, 'close').status_code, 200)
        closed_at = HandoverCase.objects.get(pk=case_id).closed_at
        item.refresh_from_db()
        item.holder = self.manager
        item.save()  # a later register edit must not be undone by a second close

        response = self._post(case_id, 'close')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(HandoverCase.objects.get(pk=case_id).closed_at, closed_at)
        item.refresh_from_db()
        self.assertEqual(item.holder, self.manager)
        self.assertEqual(HandoverAuditLog.objects.filter(action='CLOSE', case_id=case_id).count(), 1)

    def test_close_with_unrotated_login_returns_409_atomic(self):
        credential = self._credential(self.leaver)
        case_id, item = self._ready_case(item_type='NOTE')
        login = self._item(self.leaver, 'Portal', item_type='LOGIN', credential=credential)
        HandoverCaseItem.objects.create(
            case_id=case_id, item=login, action='REASSIGN', new_holder=self.successor,
            title_snapshot='Portal', type_snapshot='LOGIN', rotation_confirmed=False,
        )
        response = self._post(case_id, 'close')
        self.assertEqual(response.status_code, 409)
        case = HandoverCase.objects.get(pk=case_id)
        self.assertEqual(case.status, 'AWAITING_SIGNOFF')
        self.assertIsNone(case.closed_at)
        item.refresh_from_db()
        login.refresh_from_db()
        credential.refresh_from_db()
        self.assertEqual((item.holder, item.status), (self.leaver, 'ACTIVE'))
        self.assertEqual((login.holder, login.status), (self.leaver, 'ACTIVE'))
        self.assertEqual(credential.created_by, self.leaver)
        self.assertFalse(credential.shared_users.exists())

    def test_deactivate_needs_flag_and_confirm(self):
        case_id, _ = self._ready_case()  # flag not set
        response = self._post(case_id, 'close', {'confirm_deactivate': True})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['leaver_deactivated'])
        self.assertTrue(User.objects.get(pk=self.leaver.pk).is_active)

        second_leaver = make_user('leaver2', 'FDS')
        self.leaver = second_leaver
        case_id, _ = self._ready_case(deactivate_leaver_on_close=True)
        response = self._post(case_id, 'close')  # flag set, no confirmation
        self.assertEqual(response.status_code, 200)
        self.assertTrue(User.objects.get(pk=second_leaver.pk).is_active)

        third_leaver = make_user('leaver3', 'FDS')
        self.leaver = third_leaver
        case_id, _ = self._ready_case(deactivate_leaver_on_close=True)
        response = self._post(case_id, 'close', {'confirm_deactivate': True})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['leaver_deactivated'])
        self.assertFalse(User.objects.get(pk=third_leaver.pk).is_active)

    def test_deactivate_never_hits_superuser_or_actor(self):
        self.leaver = make_user('boss', 'FDS', is_superuser=True)
        case_id, _ = self._ready_case(deactivate_leaver_on_close=True)
        response = self._post(case_id, 'close', {'confirm_deactivate': True})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['leaver_deactivated'])
        self.assertTrue(User.objects.get(pk=self.leaver.pk).is_active)

        self.leaver = self.manager  # the closer is also the leaver
        case_id, _ = self._ready_case(deactivate_leaver_on_close=True)
        response = self._post(case_id, 'close', {'confirm_deactivate': True})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['leaver_deactivated'])
        self.assertTrue(User.objects.get(pk=self.manager.pk).is_active)


class CancelAndLeakTests(CaseApiTestBase):
    def test_cancel_leaves_register_unchanged(self):
        credential = self._credential(self.leaver)
        item = self._item(self.leaver, 'Portal', item_type='LOGIN', credential=credential)
        case = self._open(successor=self.successor)
        self._resolve(case['id'], case['rows'][0]['id'], action='REASSIGN', rotation_confirmed=True)
        response = self._post(case['id'], 'cancel')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['status'], 'CANCELLED')
        item.refresh_from_db()
        credential.refresh_from_db()
        self.assertEqual((item.holder, item.status), (self.leaver, 'ACTIVE'))
        self.assertEqual(credential.created_by, self.leaver)
        self.assertFalse(credential.shared_users.exists())
        self.assertTrue(HandoverAuditLog.objects.filter(action='CANCEL', case_id=case['id']).exists())
        self.assertEqual(self._post(case['id'], 'cancel').status_code, 409)

    def test_cancel_closed_case_rejected(self):
        case_id, _ = self._ready_case()
        self._post(case_id, 'close')
        self.assertEqual(self._post(case_id, 'cancel').status_code, 409)
        self.assertEqual(HandoverCase.objects.get(pk=case_id).status, 'CLOSED')

    def test_case_json_has_no_password_or_fernet_token(self):
        credential = self._credential(self.manager)
        self._item(self.leaver, 'Portal', item_type='LOGIN', credential=credential)
        case = self._open(successor=self.successor)
        self._auth(self.manager)
        for url in (URL, f'{URL}{case["id"]}/'):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(PLAINTEXT.encode(), response.content)
            self.assertNotIn(credential.encrypted_password.encode(), response.content)
        row = self.client.get(f'{URL}{case["id"]}/').json()['rows'][0]
        self.assertEqual(row['credential_summary'], {'title': 'Portal', 'username': 'u', 'web_mail': 'u@x.com'})
