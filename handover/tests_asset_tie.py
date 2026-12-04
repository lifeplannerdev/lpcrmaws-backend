"""Task 5: the exit Handover module moves linked assets through the asset services."""
from django.contrib.auth import get_user_model

from hr import asset_handover_services as hs
from hr import asset_services as svc
from hr.models import Asset, AssetCategory, AssetHandover, AssetLog, Branch, Location

from .models import HandoverItem
from .services import HandoverError, request_signoff, resolve_row, sign_off, close_case, open_case
from .tests_cases import CaseApiTestBase, make_user

User = get_user_model()


class AssetTieTests(CaseApiTestBase):
    def setUp(self):
        super().setUp()
        self.branch = Branch.objects.create(name='Kochi', company='FDS')
        self.space_mgr = make_user('spacemgr', 'FDS')
        self.room = Location.objects.create(name='Studio', company='FDS', branch=self.branch,
                                            assigned_to=self.space_mgr)
        self.bare_room = Location.objects.create(name='Bare', company='FDS', branch=self.branch)
        self.unit_cat = AssetCategory.objects.create(name='Laptop')
        self.bulk_cat = AssetCategory.objects.create(name='Chair', tracking='BULK')

    def _asset(self, room=None, holder=None, category=None, **extra):
        asset = svc.create_asset(
            self.manager, name='Lap', company='FDS', category=category or self.unit_cat,
            assigned_location=room or self.room, **extra,
        )
        if holder is not None:
            asset = hs.assign_to_holder(self.manager, asset, holder)
        return asset

    def _asset_item(self, asset, holder=None, item_type='DEVICE'):
        return self._item(holder or self.leaver, 'laptop', item_type=item_type, asset=asset)

    def _signed_case(self, resolutions, successor=None):
        """Open a case; resolutions: list of dicts for each row in id order. Sign off and return case id."""
        case = self._open(successor=successor)
        for row, body in zip(case['rows'], resolutions):
            response = self._resolve(case['id'], row['id'], **body)
            self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self._post(case['id'], 'request-signoff').status_code, 200)
        self._auth(self.successor)
        self.assertEqual(self._post(case['id'], 'signoff').status_code, 200)
        self._auth(self.manager)
        return case['id']

    def test_close_case_reassigns_asset_and_logs_case_id(self):
        asset = self._asset(holder=self.leaver)
        item = self._asset_item(asset)
        case_id = self._signed_case([{'action': 'REASSIGN', 'new_holder': self.successor.id}],
                                    successor=self.successor)
        response = self._post(case_id, 'close')
        self.assertEqual(response.status_code, 200, response.content)
        asset.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(asset.assigned_to_id, self.successor.pk)
        self.assertEqual(item.holder_id, self.successor.pk)
        self.assertEqual(item.status, 'TRANSFERRED')
        log = AssetLog.objects.filter(asset=asset, action='ASSIGNED', to_holder=self.successor).get()
        self.assertEqual(log.case_id, case_id)

    def test_close_case_retire_marks_asset_retired(self):
        asset = self._asset(holder=self.leaver)
        item = self._asset_item(asset)
        ho = hs.start_handover(self.manager, asset, 1, to_holder=self.space_mgr)
        case_id = self._signed_case([{'action': 'RETIRE'}], successor=self.successor)
        response = self._post(case_id, 'close')
        self.assertEqual(response.status_code, 200, response.content)
        asset.refresh_from_db()
        item.refresh_from_db()
        ho.refresh_from_db()
        self.assertEqual(asset.status, 'RETIRED')
        self.assertIsNone(asset.assigned_to_id)
        self.assertEqual(asset.assigned_location_id, self.room.pk)
        self.assertEqual(item.status, 'RETIRED')
        self.assertEqual(ho.status, 'CANCELLED')
        log = AssetLog.objects.filter(asset=asset, action='RETIRED').get()
        self.assertEqual(log.case_id, case_id)

    def test_asset_row_without_holder_falls_back(self):
        asset = self._asset(holder=self.leaver)
        self._asset_item(asset)
        bare = self._asset(room=self.bare_room, holder=self.leaver)
        self._asset_item(bare)
        bulk = self._asset(holder=None, category=self.bulk_cat, quantity=4)
        self._asset_item(bulk)
        case = self._open()  # no successor
        for row in case['rows']:
            response = self._resolve(case['id'], row['id'], action='REASSIGN')
            self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self._post(case['id'], 'request-signoff').status_code, 200)
        self._auth(make_user('signer', 'FDS', ['handover:signoff', 'handover:manage']))
        self.assertEqual(self._post(case['id'], 'signoff').status_code, 200)
        self._auth(self.manager)
        response = self._post(case['id'], 'close')
        self.assertEqual(response.status_code, 200, response.content)
        asset.refresh_from_db()
        bare.refresh_from_db()
        self.assertEqual(asset.assigned_to_id, self.space_mgr.pk)
        self.assertIsNone(bare.assigned_to_id)
        self.assertEqual(bare.status, 'IN_POOL')
        self.assertEqual(AssetLog.objects.filter(case_id=case['id']).count(), 3)

    def test_non_asset_row_without_holder_still_errors(self):
        self._item(self.leaver, 'note')
        case = self._open()
        response = self._resolve(case['id'], case['rows'][0]['id'], action='REASSIGN')
        self.assertEqual(response.status_code, 400)
        self.assertIn('Choose a new holder', response.json().get('detail', str(response.json())))

    def test_signoff_without_successor_ok_for_asset_only_case(self):
        asset = self._asset(holder=self.leaver)
        self._asset_item(asset)
        case = self._open()
        self._resolve(case['id'], case['rows'][0]['id'], action='REASSIGN')
        self.assertEqual(self._post(case['id'], 'request-signoff').status_code, 200)

    def test_signoff_without_successor_still_needed_for_non_asset_reassign(self):
        self._asset_item(self._asset(holder=self.leaver))
        self._item(self.leaver, 'note')
        case = self._open()
        for row in case['rows']:
            if row['title_snapshot'] == 'laptop':
                self._resolve(case['id'], row['id'], action='REASSIGN')
            else:
                self._resolve(case['id'], row['id'], action='REASSIGN', new_holder=self.successor.id)
        response = self._post(case['id'], 'request-signoff')
        self.assertEqual(response.status_code, 400)

    def test_asset_error_rolls_back_whole_close(self):
        asset = self._asset(holder=self.leaver)
        item = self._asset_item(asset)
        plain = self._item(self.leaver, 'plain')
        case_id = self._signed_case(
            [{'action': 'REASSIGN', 'new_holder': self.successor.id}] * 2, successor=self.successor)
        Asset.objects.filter(pk=asset.pk).update(status='RETIRED')
        response = self._post(case_id, 'close')
        self.assertEqual(response.status_code, 409, response.content)
        item.refresh_from_db()
        plain.refresh_from_db()
        self.assertEqual(item.status, 'ACTIVE')
        self.assertEqual(plain.status, 'ACTIVE')
        self.assertEqual(plain.holder_id, self.leaver.pk)

    def test_user_deactivation_releases_assets_to_fallback(self):
        asset = self._asset(holder=self.leaver)
        bare = self._asset(room=self.bare_room, holder=self.leaver)
        incoming = self._asset(holder=self.space_mgr)
        outgoing = self._asset(holder=self.leaver)
        pending_to = hs.start_handover(self.manager, incoming, 1, to_holder=self.leaver)
        pending_from = hs.start_handover(self.manager, outgoing, 1, to_holder=self.successor)
        admin = make_user('hradmin', 'FDS', ['staff:edit_any', 'staff:read_tenant'])
        self._auth(admin)
        response = self.client.patch(f'/api/staff/{self.leaver.pk}/update/', {'is_active': False}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        asset.refresh_from_db()
        bare.refresh_from_db()
        self.assertEqual(asset.assigned_to_id, self.space_mgr.pk)
        self.assertIsNone(bare.assigned_to_id)
        self.assertEqual(bare.status, 'IN_POOL')
        pending_to.refresh_from_db()
        pending_from.refresh_from_db()
        self.assertEqual(pending_to.status, 'CANCELLED')
        self.assertEqual(pending_from.status, 'CANCELLED')
        self.assertFalse(Asset.objects.filter(assigned_to=self.leaver).exists())

    def test_user_update_without_deactivation_keeps_assets(self):
        asset = self._asset(holder=self.leaver)
        admin = make_user('hradmin', 'FDS', ['staff:edit_any', 'staff:read_tenant'])
        self._auth(admin)
        response = self.client.patch(f'/api/staff/{self.leaver.pk}/update/', {'team': 'x'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        asset.refresh_from_db()
        self.assertEqual(asset.assigned_to_id, self.leaver.pk)

    def test_release_assets_of_user_counts_and_isolates_failures(self):
        a1 = self._asset(holder=self.leaver)
        a2 = self._asset(holder=self.leaver)
        real = hs.resolve_fallback
        calls = []

        def flaky(actor, asset, *args, **kwargs):
            calls.append(asset.pk)
            if asset.pk == a1.pk:
                raise svc.AssetError('boom', 409)
            return real(actor, asset, *args, **kwargs)

        from unittest import mock
        with mock.patch.object(hs, 'resolve_fallback', flaky), mock.patch.object(hs, 'logger') as log:
            released = hs.release_assets_of_user(self.manager, self.leaver, 'Employee left')
        log.warning.assert_called_once()
        self.assertEqual(released, 1)
        self.assertEqual(sorted(calls), sorted([a1.pk, a2.pk]))
        a1.refresh_from_db()
        self.assertEqual(a1.assigned_to_id, self.leaver.pk)

    def test_retire_asset_service(self):
        asset = self._asset(holder=self.leaver)
        ho = hs.start_handover(self.manager, asset, 1, to_holder=self.successor)
        before = AssetLog.objects.filter(asset=asset).count()
        retired = svc.retire_asset(self.manager, asset, 'Broken')
        self.assertEqual(retired.status, 'RETIRED')
        self.assertIsNone(retired.assigned_to_id)
        self.assertEqual(retired.assigned_location_id, self.room.pk)
        ho.refresh_from_db()
        self.assertEqual(ho.status, 'CANCELLED')
        self.assertEqual(AssetLog.objects.filter(asset=asset).count(), before + 1)
        self.assertEqual(AssetLog.objects.filter(asset=asset).latest('pk').action, 'RETIRED')
