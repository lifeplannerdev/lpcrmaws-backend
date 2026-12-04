from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from hr import asset_handover_services as hs
from hr import asset_services as svc
from hr.models import Asset, AssetCategory, AssetHandover, AssetLog, Branch, Floor, Location

User = get_user_model()
ALL_ASSET_PERMS = [
    'assets:read_tenant', 'assets:create', 'assets:edit_tenant', 'assets:delete_any',
]


class AssetApiTests(APITestCase):
    def setUp(self):
        def mk(name, company='LP', perms=()):
            return User.objects.create_user(
                username=name, password='Password123!', company=company, permissions=list(perms))

        self.admin = mk('api_admin', perms=ALL_ASSET_PERMS + ['assets:handover', 'assets:view_log'])
        self.plain = mk('api_plain', perms=['assets:read_tenant'])
        self.recipient = mk('api_recipient')
        self.manager = mk('api_manager')
        self.holder = mk('api_holder')
        self.other_admin = mk('api_flag_admin', company='FLAG', perms=ALL_ASSET_PERMS + ['assets:handover', 'assets:view_log'])
        self.branch = Branch.objects.create(name='Kochi', company='LP')
        self.branch2 = Branch.objects.create(name='Other', company='LP')
        self.flag_branch = Branch.objects.create(name='Flag Br', company='FLAG')
        self.room = Location.objects.create(name='Room A', company='LP', branch=self.branch, assigned_to=self.manager)
        self.room2 = Location.objects.create(name='Room B', company='LP', branch=self.branch)
        self.flag_room = Location.objects.create(name='Flag Room', company='FLAG', branch=self.flag_branch)
        self.unit_cat = AssetCategory.objects.create(name='Laptop')
        self.bulk_cat = AssetCategory.objects.create(name='Chair')
        self.client.force_authenticate(self.admin)

    def unit(self, room=None):
        return svc.create_asset(self.admin, name='Lap', company='LP', category=self.unit_cat,
                                assigned_location=room or self.room)

    def bulk(self, qty=5, room=None):
        return svc.create_asset(self.admin, name='Chairs', company='LP', category=self.bulk_cat,
                                quantity=qty, assigned_location=room or self.room)

    # ---- floors / rooms
    def test_floor_crud_company_scoped(self):
        r = self.client.post('/api/floors/', {'branch': self.branch.pk, 'name': 'Ground', 'level': 0}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['branch_details']['name'], 'Kochi')
        fid = r.data['id']
        Floor.objects.create(branch=self.flag_branch, name='Flag floor')
        other = Floor.objects.get(branch=self.flag_branch)

        listing = self.client.get('/api/floors/')
        self.assertEqual([f['id'] for f in listing.data['results']], [fid])
        self.assertEqual(self.client.get(f'/api/floors/?branch={self.branch.pk}').data['count'], 1)
        self.assertEqual(self.client.get(f'/api/floors/?branch={self.branch2.pk}').data['count'], 0)
        self.assertEqual(self.client.get('/api/floors/?company=FLAG').data['count'], 0)
        self.assertEqual(self.client.get(f'/api/floors/{other.pk}/').status_code, 404)
        bad = self.client.post('/api/floors/', {'branch': self.flag_branch.pk, 'name': 'X'}, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.client.patch(f'/api/floors/{fid}/', {'name': 'Basement'}, format='json').data['name'], 'Basement')
        self.assertEqual(self.client.delete(f'/api/floors/{fid}/').status_code, 204)

    def test_location_floor_must_match_branch_and_summary_has_floor(self):
        floor = Floor.objects.create(branch=self.branch, name='First')
        wrong = Floor.objects.create(branch=self.branch2, name='Wrong')
        r = self.client.patch(f'/api/locations/{self.room.pk}/', {'floor': wrong.pk}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        r = self.client.patch(f'/api/locations/{self.room.pk}/', {'floor': floor.pk}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['floor_details']['name'], 'First')
        row = [x for x in self.client.get('/api/locations/summary/').json() if x['id'] == self.room.pk][0]
        self.assertEqual((row['floor_id'], row['floor_name']), (floor.pk, 'First'))

    def test_delete_nonempty_room_409(self):
        self.unit()
        r = self.client.delete(f'/api/locations/{self.room.pk}/')
        self.assertEqual(r.status_code, 409)
        self.assertTrue(Location.objects.filter(pk=self.room.pk).exists())
        self.assertEqual(self.client.delete(f'/api/locations/{self.room2.pk}/').status_code, 204)

    # ---- assets
    def test_asset_create_via_api_logs_and_accepts_ui_fields(self):
        r = self.client.post('/api/assets/', {
            'name': 'Desk', 'category': self.bulk_cat.pk, 'assigned_location': self.room.pk,
            'branch': self.branch.pk, 'quantity': 4,
        }, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual((r.data['quantity'], r.data['status']), (4, 'IN_USE'))
        self.assertTrue(r.data['asset_tag'])
        self.assertEqual(AssetLog.objects.get(asset_id=r.data['id']).action, 'CREATED')
        flag = self.client.post('/api/assets/', {'name': 'X', 'company': 'FLAG'}, format='json')
        self.assertEqual(flag.status_code, 400)

    def test_asset_edit_via_api_writes_log(self):
        a = self.unit()
        r = self.client.patch(f'/api/assets/{a.pk}/', {'name': 'Renamed', 'notes': 'n'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['name'], 'Renamed')
        self.assertEqual(list(AssetLog.objects.filter(asset=a).values_list('action', flat=True)), ['EDITED', 'CREATED'])
        # echoing unchanged values is fine, changed quantity/status is a 400 naming the field
        ok = self.client.put(f'/api/assets/{a.pk}/', {'quantity': 1, 'status': 'IN_USE'}, format='json')
        self.assertEqual(ok.status_code, 200)
        bad = self.client.patch(f'/api/assets/{a.pk}/', {'status': 'RETIRED'}, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertIn('status', bad.data['detail'])

    def test_asset_edit_location_and_holder_use_services(self):
        a = self.unit()
        r = self.client.patch(f'/api/assets/{a.pk}/', {'assigned_location': self.room2.pk}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['assigned_location'], self.room2.pk)
        r = self.client.patch(f'/api/assets/{a.pk}/', {'assigned_to': self.holder.pk}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['assigned_to'], self.holder.pk)
        r = self.client.patch(f'/api/assets/{a.pk}/', {'assigned_to': None}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNone(r.data['assigned_to'])
        self.assertEqual(r.data['assigned_location'], self.room2.pk)
        self.assertEqual(
            list(AssetLog.objects.filter(asset=a).order_by('id').values_list('action', flat=True)),
            ['CREATED', 'MOVED', 'ASSIGNED', 'RETURNED'])

    def test_asset_delete_via_api_logs(self):
        a = self.unit()
        self.assertEqual(self.client.delete(f'/api/assets/{a.pk}/').status_code, 204)
        self.assertTrue(AssetLog.objects.filter(action='DELETED', asset_label__startswith='Lap').exists())

    def test_asset_list_filters(self):
        pooled = self.unit()
        hs.return_to_pool(self.admin, pooled, 'spare')
        flagged = self.unit()
        Asset.objects.filter(pk=flagged.pk).update(status='NEEDS_VERIFICATION')
        normal = self.unit()
        ids = lambda q: {x['id'] for x in self.client.get('/api/assets/' + q).data['results']}
        self.assertEqual(ids('?pool=true'), {pooled.pk})
        self.assertEqual(ids('?needs_verification=true'), {flagged.pk})
        self.assertEqual(ids('?status=IN_USE'), {normal.pk})

    def test_move_endpoint_split(self):
        a = self.bulk(qty=5)
        r = self.client.post(f'/api/assets/{a.pk}/move/', {'to_location': self.room2.pk, 'quantity': 2, 'reason': 'need'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['quantity'], r.data['assigned_location']), (2, self.room2.pk))
        a.refresh_from_db()
        self.assertEqual(a.quantity, 3)
        too_many = self.client.post(f'/api/assets/{a.pk}/move/', {'to_location': self.room2.pk, 'quantity': 9}, format='json')
        self.assertEqual(too_many.status_code, 400)
        self.assertEqual(self.client.post(f'/api/assets/{a.pk}/move/', {'to_location': 99999}, format='json').status_code, 404)
        self.client.force_authenticate(self.plain)
        self.assertEqual(self.client.post(f'/api/assets/{a.pk}/move/', {'to_location': self.room2.pk}, format='json').status_code, 403)

    def test_adjust_quantity_endpoint(self):
        a = self.bulk(qty=5)
        r = self.client.post(f'/api/assets/{a.pk}/adjust-quantity/', {'quantity': 8, 'reason': 'recount'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['quantity'], 8)
        no_reason = self.client.post(f'/api/assets/{a.pk}/adjust-quantity/', {'quantity': 9}, format='json')
        self.assertEqual(no_reason.status_code, 400)

    # ---- handovers
    def test_handover_create_without_recipient_uses_fallback_and_returns_fallback_field(self):
        a = self.unit()
        hs.assign_to_holder(self.admin, a, self.holder)
        r = self.client.post('/api/asset-handovers/', {
            'asset': a.pk, 'quantity': 1, 'no_recipient_reason': 'EMPLOYEE_LEFT', 'reason': 'left company',
        }, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual((r.data['status'], r.data['fallback']), ('COMPLETED', 'SPACE_MANAGER'))
        self.assertEqual(r.data['asset_name'], 'Lap')
        a.refresh_from_db()
        self.assertEqual(a.assigned_to_id, self.manager.pk)
        missing = self.client.post('/api/asset-handovers/', {'asset': a.pk, 'quantity': 1}, format='json')
        self.assertEqual(missing.status_code, 400)

    def test_recipient_can_accept_without_handover_permission(self):
        a = self.unit()
        hs.assign_to_holder(self.admin, a, self.holder)
        r = self.client.post('/api/asset-handovers/', {'asset': a.pk, 'quantity': 1, 'to_holder': self.recipient.pk}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['status'], 'PENDING')
        hid = r.data['id']
        self.client.force_authenticate(self.plain)
        self.assertEqual(self.client.post(f'/api/asset-handovers/{hid}/accept/').status_code, 403)
        self.client.force_authenticate(self.recipient)
        self.assertEqual(self.client.post('/api/asset-handovers/', {'asset': a.pk, 'quantity': 1}, format='json').status_code, 403)
        mine = self.client.get('/api/asset-handovers/')
        self.assertEqual([h['id'] for h in mine.data['results']], [hid])
        done = self.client.post(f'/api/asset-handovers/{hid}/accept/')
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual(done.data['status'], 'COMPLETED')
        a.refresh_from_db()
        self.assertEqual(a.assigned_to_id, self.recipient.pk)

    def test_reject_cancel_and_stale_accept_commits_cancelled(self):
        a = self.unit()
        hs.assign_to_holder(self.admin, a, self.holder)
        hid = self.client.post('/api/asset-handovers/', {'asset': a.pk, 'quantity': 1, 'to_holder': self.recipient.pk}, format='json').data['id']
        self.client.force_authenticate(self.recipient)
        r = self.client.post(f'/api/asset-handovers/{hid}/reject/', {'note': 'not mine'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['status'], 'REJECTED')
        self.assertEqual(r.data['fallback'], 'SPACE_MANAGER')
        # cancel
        b = self.unit()
        hs.assign_to_holder(self.admin, b, self.holder)
        self.client.force_authenticate(self.admin)
        cid = self.client.post('/api/asset-handovers/', {'asset': b.pk, 'quantity': 1, 'to_holder': self.recipient.pk}, format='json').data['id']
        self.assertEqual(self.client.post(f'/api/asset-handovers/{cid}/cancel/').data['status'], 'CANCELLED')
        # stale accept: asset moves holder meanwhile
        c = self.unit()
        hs.assign_to_holder(self.admin, c, self.holder)
        sid = self.client.post('/api/asset-handovers/', {'asset': c.pk, 'quantity': 1, 'to_holder': self.recipient.pk}, format='json').data['id']
        hs.assign_to_holder(self.admin, c, self.manager)
        self.client.force_authenticate(self.recipient)
        stale = self.client.post(f'/api/asset-handovers/{sid}/accept/')
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(AssetHandover.objects.get(pk=sid).status, 'CANCELLED')

    # ---- log
    def test_log_endpoint_permission_and_filters(self):
        a = self.unit()
        b = self.unit(room=self.room2)
        svc.move_asset(self.admin, a, self.room2, reason='x')
        self.client.force_authenticate(self.plain)
        self.assertEqual(self.client.get('/api/asset-log/').status_code, 403)
        self.client.force_authenticate(self.admin)
        r = self.client.get('/api/asset-log/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['count'], 3)
        newest = r.data['results'][0]
        self.assertEqual(newest['action'], 'MOVED')
        self.assertEqual((newest['actor_name'], newest['from_location_name'], newest['to_location_name']),
                         ('api_admin', 'Room A', 'Room B'))
        get = lambda q: self.client.get('/api/asset-log/' + q)
        self.assertEqual(get(f'?asset={b.pk}').data['count'], 1)
        self.assertEqual(get('?action=MOVED').data['count'], 1)
        self.assertEqual(get(f'?location={self.room.pk}').data['count'], 1)  # the move out of Room A
        hs.assign_to_holder(self.admin, b, self.holder)
        self.assertEqual(get(f'?holder={self.holder.pk}').data['count'], 1)
        self.assertEqual(get('?date_from=2999-01-01').data['count'], 0)
        self.assertEqual(get('?date_to=2000-01-01').data['count'], 0)
        self.assertEqual(get('?date_from=2000-01-01&date_to=2999-01-01').data['count'], 4)
        self.assertEqual(get('?date_from=nope').status_code, 400)

    def test_log_has_no_write_methods(self):
        for method in ('post', 'put', 'patch', 'delete'):
            r = getattr(self.client, method)('/api/asset-log/', {}, format='json')
            self.assertEqual(r.status_code, 405, method)

    # ---- isolation
    def test_cross_company_404(self):
        a = self.unit()
        h = hs.start_handover(self.admin, a, 1, to_holder=self.recipient)
        self.client.force_authenticate(self.other_admin)
        self.assertEqual(self.client.get(f'/api/assets/{a.pk}/').status_code, 404)
        self.assertEqual(self.client.patch(f'/api/assets/{a.pk}/', {'name': 'x'}, format='json').status_code, 404)
        self.assertEqual(self.client.delete(f'/api/assets/{a.pk}/').status_code, 404)
        self.assertEqual(self.client.post(f'/api/assets/{a.pk}/move/', {'to_location': self.flag_room.pk}, format='json').status_code, 404)
        self.assertEqual(self.client.post(f'/api/assets/{a.pk}/adjust-quantity/', {'quantity': 1, 'reason': 'r'}, format='json').status_code, 404)
        self.assertEqual(self.client.get(f'/api/locations/{self.room.pk}/').status_code, 404)
        for verb in ('accept', 'reject', 'cancel'):
            self.assertEqual(self.client.post(f'/api/asset-handovers/{h.pk}/{verb}/').status_code, 404, verb)
        start = self.client.post('/api/asset-handovers/', {'asset': a.pk, 'quantity': 1, 'no_recipient_reason': 'SPARE'}, format='json')
        self.assertEqual(start.status_code, 404)
        self.assertEqual(self.client.get('/api/assets/').data['count'], 0)
        self.assertEqual(self.client.get('/api/asset-handovers/').data['count'], 0)
        self.assertEqual(self.client.get('/api/asset-log/').data['count'], 0)
        self.assertEqual(self.client.get('/api/locations/').data['count'], 1)  # only the FLAG room

    def test_release_holder_service_logs_returned(self):
        a = self.unit()
        hs.assign_to_holder(self.admin, a, self.holder)
        svc.release_holder(self.admin, a, reason='r')
        a.refresh_from_db()
        self.assertIsNone(a.assigned_to_id)
        self.assertEqual(AssetLog.objects.filter(asset=a).first().action, 'RETURNED')
        with self.assertRaises(svc.AssetError):
            svc.release_holder(self.admin, a)

    # ---- bad query input
    def test_bad_query_params_are_400(self):
        urls = [
            '/api/floors/?branch=', '/api/locations/?branch_id=', '/api/locations/?floor_id=',
            '/api/assets/?assigned_to=', '/api/assets/?location_id=', '/api/assets/?cabin_id=',
            '/api/assets/?category_id=', '/api/asset-handovers/?asset=',
            '/api/asset-log/?asset=', '/api/asset-log/?location=', '/api/asset-log/?holder=',
        ]
        for url in urls:
            if url.endswith('='):
                for bad in ('abc', '1.5', '-1', '\u00b2', '\u0663'):
                    r = self.client.get(url + bad)
                    self.assertEqual(r.status_code, 400, url + bad)
                self.assertEqual(self.client.get(url + '1').status_code, 200, url)
        for url in ('/api/assets/?status=BOGUS', '/api/asset-handovers/?status=BOGUS',
                    '/api/asset-log/?action=BOGUS'):
            self.assertEqual(self.client.get(url).status_code, 400, url)
        self.assertEqual(self.client.get('/api/assets/?status=IN_USE').status_code, 200)
        self.assertEqual(self.client.get('/api/asset-log/?action=MOVED').status_code, 200)

    def test_log_invalid_dates_are_400(self):
        for q in ('date_from=2026-02-30', 'date_to=2026-02-30', 'date_from=nope', 'date_to=nope',
                  'date_from=2026-13-01'):
            self.assertEqual(self.client.get('/api/asset-log/?' + q).status_code, 400, q)
        self.assertEqual(self.client.get('/api/asset-log/?date_from=2026-02-28').status_code, 200)

    def test_user_without_asset_permissions_gets_403(self):
        nobody = User.objects.create_user(username='api_nobody', password='Password123!', company='LP', permissions=[])
        self.client.force_authenticate(nobody)
        for url in ('/api/assets/', '/api/floors/', '/api/asset-log/'):
            self.assertEqual(self.client.get(url).status_code, 403, url)

    # ---- fix wave
    def test_asset_api_exposes_category_tracking(self):
        a = self.bulk()
        r = self.client.get(f'/api/assets/{a.pk}/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['category_details']['tracking'], 'BULK')
        u = self.unit()
        r = self.client.get(f'/api/assets/{u.pk}/')
        self.assertEqual(r.data['category_details']['tracking'], 'UNIT')

    def test_asset_delete_keeps_handover_rows(self):
        a = self.unit()
        h = hs.start_handover(self.admin, a, 1, to_holder=self.recipient)
        self.assertEqual(self.client.delete(f'/api/assets/{a.pk}/').status_code, 204)
        h.refresh_from_db()
        self.assertIsNone(h.asset_id)
        data = self.client.get('/api/asset-handovers/').data
        rows = data['results'] if isinstance(data, dict) else data
        self.assertIn(h.pk, [x['id'] for x in rows])
        self.assertIsNone([x for x in rows if x['id'] == h.pk][0]['asset_name'])
        # a null-asset pending handover answers 404, never 500
        self.client.force_authenticate(self.recipient)
        self.assertEqual(self.client.post(f'/api/asset-handovers/{h.pk}/accept/').status_code, 404)

    def test_full_line_bulk_merge_keeps_handover_rows(self):
        src = self.bulk(qty=4)
        self.bulk(qty=3, room=self.room2)
        h = hs.start_handover(self.admin, src, 4, to_location=self.room2)
        self.assertFalse(Asset.objects.filter(pk=src.pk).exists())
        self.assertTrue(AssetHandover.objects.filter(pk=h.pk, asset__isnull=True).exists())

    def test_location_floor_must_belong_to_room_company(self):
        flag_floor = Floor.objects.create(branch=self.flag_branch, name='Flag floor')
        r = self.client.post('/api/locations/', {
            'name': 'New room', 'company': 'LP', 'branch': self.branch.pk, 'floor': flag_floor.pk,
        }, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        r = self.client.post('/api/locations/', {
            'name': 'No branch room', 'company': 'LP', 'floor': flag_floor.pk,
        }, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        self.assertIn('floor', r.data)
        r = self.client.patch(f'/api/locations/{self.room.pk}/', {'floor': flag_floor.pk}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        self.assertIn('floor', r.data)
        bare = Location.objects.create(name='Bare LP', company='LP')
        r = self.client.patch(f'/api/locations/{bare.pk}/', {'floor': flag_floor.pk}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        self.assertIn('floor', r.data)
