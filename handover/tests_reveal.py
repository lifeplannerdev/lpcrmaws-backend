from unittest import mock

from django.contrib.auth import get_user_model

from handover.models import HandoverAuditLog, HandoverCase, HandoverCaseItem
from handover.tests_cases import PLAINTEXT, CaseApiTestBase, make_user, results

User = get_user_model()
AUDIT_URL = '/api/handover/audit/'
GENERIC = {'detail': 'Not allowed.'}


class RevealTestBase(CaseApiTestBase):
    def setUp(self):
        super().setUp()
        self.revealer = make_user('rev', 'FDS', ['handover:manage', 'handover:reveal_secrets'])
        self.credential = self._credential(self.manager)
        self.item = self._item(self.leaver, 'Portal login', item_type='LOGIN', credential=self.credential)
        self.case = self._open_as(self.revealer)

    def _open_as(self, user, **body):
        self._auth(user)
        response = self.client.post('/api/handover/cases/', {'leaver': self.leaver.id, **body}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def _reveal(self, item=None, case=None, body=None):
        item = item or self.item
        payload = {'case': (case or self.case)['id']} if body is None else body
        return self.client.post(f'/api/handover/items/{item.id}/reveal/', payload, format='json')

    def _count_reveals(self):
        return HandoverAuditLog.objects.filter(action='REVEAL_SECRET').count()


class RevealTests(RevealTestBase):
    def test_reveal_returns_password_and_audits(self):
        self._auth(self.revealer)
        response = self._reveal()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {'password': PLAINTEXT})
        log = HandoverAuditLog.objects.get(action='REVEAL_SECRET')
        self.assertEqual((log.user_id, log.case_id, log.item_id), (self.revealer.id, self.case['id'], self.item.id))
        self.assertEqual(log.ip, '127.0.0.1')

    def test_reveal_response_is_no_store(self):
        self._auth(self.revealer)
        response = self._reveal()
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response['Pragma'], 'no-cache')

    def _name_successor(self, successor):
        self._auth(self.revealer)
        response = self.client.post(
            f"/api/handover/cases/{self.case['id']}/successor/", {'successor': successor.id}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_successor_with_view_own_can_reveal_for_own_case(self):
        successor = make_user('succ2', 'FDS', ['handover:view_own', 'handover:reveal_secrets'])
        self._name_successor(successor)
        self._auth(successor)
        response = self._reveal()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {'password': PLAINTEXT})
        log = HandoverAuditLog.objects.get(action='REVEAL_SECRET')
        self.assertEqual((log.user_id, log.case_id, log.item_id), (successor.id, self.case['id'], self.item.id))

    def test_successor_with_only_reveal_permission_can_reveal(self):
        successor = make_user('succ4', 'FDS', ['handover:reveal_secrets'])
        self._name_successor(successor)
        self._auth(successor)
        response = self._reveal()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {'password': PLAINTEXT})
        self.assertEqual(self._count_reveals(), 1)

    def test_reveal_only_successor_gets_404_for_foreign_company_item(self):
        successor = make_user('succ5', 'FDS', ['handover:reveal_secrets'])
        self._name_successor(successor)
        foreign = self._item(make_user('flv2', 'FLAG'), 'f', item_type='LOGIN', credential=self.credential)
        self._auth(successor)
        self.assertEqual(self._reveal(item=foreign).status_code, 404)
        self.assertEqual(self._count_reveals(), 0)

    def test_reveal_only_successor_gets_404_for_item_outside_case_and_scope(self):
        successor = make_user('succ6', 'FDS', ['handover:reveal_secrets'])
        self._name_successor(successor)
        outsider = self._item(make_user('lv5', 'FDS'), 'o', item_type='LOGIN', credential=self.credential)
        self._auth(successor)
        self.assertEqual(self._reveal(item=outsider).status_code, 404)  # not a case row and not in view scope
        self.assertEqual(self._count_reveals(), 0)

    def test_view_all_successor_gets_generic_403_for_item_not_in_case(self):
        successor = make_user('succ7', 'FDS', ['handover:view_all', 'handover:reveal_secrets'])
        self._name_successor(successor)
        outsider = self._item(make_user('lv6', 'FDS'), 'o', item_type='LOGIN', credential=self.credential)
        self._auth(successor)
        response = self._reveal(item=outsider)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), GENERIC)
        self.assertEqual(self._count_reveals(), 0)

    def test_successor_with_view_all_can_reveal(self):
        successor = make_user('succ3', 'FDS', ['handover:view_all', 'handover:reveal_secrets'])
        self._name_successor(successor)
        self._auth(successor)
        response = self._reveal()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {'password': PLAINTEXT})

    def test_reveal_denied_without_permission(self):
        leaver2 = make_user('lv3', 'FDS')
        item = self._item(leaver2, 'k', item_type='LOGIN', credential=self.credential)
        self._auth(self.manager)  # manager opens this case but lacks reveal_secrets
        case = self.client.post('/api/handover/cases/', {'leaver': leaver2.id}, format='json').json()
        response = self._reveal(item=item, case=case)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), GENERIC)
        self.assertEqual(self._count_reveals(), 0)

    def test_reveal_denied_for_non_participant(self):
        other = make_user('other', 'FDS', ['handover:view_all', 'handover:reveal_secrets'])
        self._auth(other)
        response = self._reveal()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), GENERIC)
        self.assertEqual(self._count_reveals(), 0)

    def test_reveal_denied_when_case_closed(self):
        HandoverCase.objects.filter(pk=self.case['id']).update(status='CLOSED')
        self._auth(self.revealer)
        response = self._reveal()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), GENERIC)
        self.assertEqual(self._count_reveals(), 0)

    def test_reveal_denied_for_item_not_in_case(self):
        outsider = self._item(make_user('lv4', 'FDS'), 'z', item_type='LOGIN', credential=self.credential)
        self._auth(self.revealer)
        response = self._reveal(item=outsider)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), GENERIC)
        self.assertEqual(self._count_reveals(), 0)

    def test_reveal_denied_for_item_without_credential(self):
        note = self._item(self.leaver, 'plain note')
        HandoverCaseItem.objects.create(case_id=self.case['id'], item=note)
        self._auth(self.revealer)
        response = self._reveal(item=note)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), GENERIC)
        self.assertEqual(self._count_reveals(), 0)

    def test_reveal_404_for_cross_company_item(self):
        foreign_leaver = make_user('flv', 'FLAG')
        foreign = self._item(foreign_leaver, 'f', item_type='LOGIN', credential=self.credential)
        self._auth(self.revealer)
        self.assertEqual(self._reveal(item=foreign).status_code, 404)
        self.assertEqual(self._count_reveals(), 0)

    def test_reveal_404_for_non_numeric_item_id(self):
        self._auth(self.revealer)
        response = self.client.post('/api/handover/items/abc/reveal/', {'case': self.case['id']}, format='json')
        self.assertEqual(response.status_code, 404)

    def test_reveal_404_for_unknown_case(self):
        self._auth(self.revealer)
        response = self._reveal(body={'case': 999999})
        self.assertEqual(response.status_code, 404)

    def test_reveal_bad_body_is_400(self):
        self._auth(self.revealer)
        self.assertEqual(self._reveal(body={}).status_code, 400)
        self.assertEqual(self._reveal(body={'case': 'abc'}).status_code, 400)

    def test_reveal_does_not_audit_when_decryption_fails(self):
        self._auth(self.revealer)
        with mock.patch('credentials.models.Credential.get_password', side_effect=ValueError('boom')):
            response = self._reveal()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {'detail': 'Credential cannot be decrypted.'})
        self.assertEqual(self._count_reveals(), 0)

    def test_reveal_fails_when_audit_write_fails(self):
        self._auth(self.revealer)
        with mock.patch('handover.views.HandoverAuditLog.objects.create', side_effect=RuntimeError('db down')):
            with self.assertLogs('django.request', 'ERROR') as logs, self.assertRaises(RuntimeError):
                self._reveal()  # propagates: no response, so no password, is produced
        self.assertEqual(self._count_reveals(), 0)
        self.assertNotIn(PLAINTEXT, ' '.join(logs.output))


class AuditTests(RevealTestBase):
    def test_audit_rows_contain_no_password(self):
        self._auth(self.revealer)
        self.assertEqual(self._reveal().status_code, 200)
        response = self.client.get(AUDIT_URL)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(PLAINTEXT, response.content.decode())
        row = next(r for r in results(response) if r['action'] == 'REVEAL_SECRET')
        self.assertEqual(
            set(row), {'id', 'action', 'user', 'user_name', 'case', 'item', 'ip', 'created_at'},
        )
        self.assertEqual(row['item'], self.item.id)

    def test_audit_scoped_by_company(self):
        flag_user = make_user('flagger', 'FLAG', ['handover:manage'])
        flag_leaver = make_user('flaglv', 'FLAG')
        self._auth(flag_user)
        flag_case = self.client.post('/api/handover/cases/', {'leaver': flag_leaver.id}, format='json').json()
        orphan = HandoverAuditLog.objects.create(user=self.manager, action='CANCEL')

        self._auth(self.revealer)
        mine = {r['id'] for r in results(self.client.get(AUDIT_URL))}
        self.assertTrue(mine)
        self.assertFalse(HandoverAuditLog.objects.filter(pk__in=mine, case_id=flag_case['id']).exists())
        self.assertNotIn(orphan.id, mine)

        all_user = make_user('allco', 'FDS', ['handover:view_all', 'handover:all_companies'])
        self._auth(all_user)
        everything = {r['id'] for r in results(self.client.get(AUDIT_URL))}
        self.assertTrue(HandoverAuditLog.objects.filter(pk__in=everything, case_id=flag_case['id']).exists())
        self.assertIn(orphan.id, everything)

    def test_audit_forbidden_for_view_own_user(self):
        self._auth(make_user('own', 'FDS', ['handover:view_own']))
        self.assertEqual(self.client.get(AUDIT_URL).status_code, 403)

    def test_audit_filters(self):
        self._auth(self.revealer)
        self._reveal()
        by_action = results(self.client.get(AUDIT_URL, {'action': 'REVEAL_SECRET'}))
        self.assertEqual([r['action'] for r in by_action], ['REVEAL_SECRET'])
        by_case = results(self.client.get(AUDIT_URL, {'case': self.case['id']}))
        self.assertTrue(by_case and all(r['case'] == self.case['id'] for r in by_case))
        by_item = results(self.client.get(AUDIT_URL, {'item': self.item.id}))
        self.assertEqual([r['item'] for r in by_item], [self.item.id])

    def test_audit_filters_reject_bad_input(self):
        self._auth(self.revealer)
        for params in ({'case': 'x'}, {'item': '1;2'}, {'case': '-1'}, {'action': 'NOPE'}):
            self.assertEqual(self.client.get(AUDIT_URL, params).status_code, 400, params)
