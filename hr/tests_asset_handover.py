from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from hr import asset_handover_services as hs
from hr import asset_services as svc
from hr.asset_services import AssetError
from hr.models import Asset, AssetCategory, AssetHandover, AssetLog, Branch, Location

User = get_user_model()


class AssetHandoverTests(TestCase):
    def setUp(self):
        mk = lambda name, company='LP', **kw: User.objects.create_user(
            username=name, password='Password123!', company=company, permissions=kw.pop('permissions', []), **kw)
        self.actor = mk('ho_actor')
        self.holder = mk('ho_holder')
        self.recipient = mk('ho_recipient')
        self.manager = mk('ho_manager')
        self.admin = mk('ho_admin', permissions=['assets:handover'])
        self.branch = Branch.objects.create(name='Kochi', company='LP')
        self.room = Location.objects.create(name='Room A', company='LP', branch=self.branch, assigned_to=self.manager)
        self.room2 = Location.objects.create(name='Room B', company='LP', branch=self.branch)
        self.bare_room = Location.objects.create(name='Bare', company='LP', branch=self.branch)
        self.unit_cat = AssetCategory.objects.create(name='Laptop')
        self.bulk_cat = AssetCategory.objects.create(name='Chair')

    def unit(self, room=None, holder='default'):
        a = svc.create_asset(self.actor, name='Lap', company='LP', category=self.unit_cat,
                             assigned_location=room or self.room)
        return hs.assign_to_holder(self.actor, a, self.holder) if holder == 'default' else a

    def bulk(self, qty=5, room=None):
        return svc.create_asset(self.actor, name='Chairs', company='LP', category=self.bulk_cat,
                                quantity=qty, assigned_location=room or self.room)

    def test_named_present_recipient_is_pending_with_expiry(self):
        a = self.unit()
        before = AssetLog.objects.count()
        h = hs.start_handover(self.actor, a, 1, to_holder=self.recipient, reason='swap')
        self.assertEqual(h.status, 'PENDING')
        self.assertEqual((h.from_holder_id, h.from_location_id), (self.holder.pk, self.room.pk))
        self.assertAlmostEqual((h.expires_at - timezone.now()).total_seconds(), 3 * 86400, delta=60)
        a.refresh_from_db()
        self.assertEqual(a.assigned_to_id, self.holder.pk)
        self.assertEqual(AssetLog.objects.count(), before)

    def test_only_one_pending_per_asset(self):
        a = self.unit()
        hs.start_handover(self.actor, a, 1, to_holder=self.recipient)
        with self.assertRaises(AssetError) as ctx:
            hs.start_handover(self.actor, a, 1, to_holder=self.admin)
        self.assertEqual(ctx.exception.status_code, 409)

    def test_no_recipient_requires_reason(self):
        a = self.unit()
        with self.assertRaises(AssetError) as ctx:
            hs.start_handover(self.actor, a, 1)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertFalse(AssetHandover.objects.exists())

    def test_no_recipient_goes_to_space_manager(self):
        a = self.unit()
        h = hs.start_handover(self.actor, a, 1, no_recipient_reason='EMPLOYEE_LEFT', reason='left')
        a.refresh_from_db()
        self.assertEqual((h.status, h.fallback, h.no_recipient_reason), ('COMPLETED', 'SPACE_MANAGER', 'EMPLOYEE_LEFT'))
        self.assertEqual(a.assigned_to_id, self.manager.pk)
        self.assertEqual(a.assigned_location_id, self.room.pk)
        log = AssetLog.objects.filter(action='ASSIGNED').latest('id')
        self.assertEqual((log.handover_id, log.to_holder_id, log.from_holder_id), (h.pk, self.manager.pk, self.holder.pk))

    def test_inactive_space_manager_goes_to_pool(self):
        self.manager.is_active = False
        self.manager.save()
        a = self.unit()
        h = hs.start_handover(self.actor, a, 1, no_recipient_reason='SPARE')
        a.refresh_from_db()
        self.assertEqual((h.fallback, a.status, a.assigned_to_id), ('POOL', 'IN_POOL', None))

    def test_no_manager_goes_to_pool_status_in_pool(self):
        a = self.unit(room=self.bare_room)
        h = hs.start_handover(self.actor, a, 1, no_recipient_reason='NO_SUCCESSOR')
        a.refresh_from_db()
        self.assertEqual((h.fallback, a.status, a.assigned_location_id, a.assigned_to_id), ('POOL', 'IN_POOL', None, None))
        self.assertEqual(a.branch_id, self.branch.pk)
        self.assertEqual(AssetLog.objects.filter(action='POOLED', handover=h).count(), 1)

    def test_bulk_space_manager_fallback_stays_in_room(self):
        a = self.bulk()
        h = hs.start_handover(self.actor, a, 5, no_recipient_reason='SPARE')
        a.refresh_from_db()
        self.assertEqual(h.fallback, 'SPACE_MANAGER')
        self.assertEqual((a.assigned_location_id, a.assigned_to_id), (self.room.pk, None))

    def test_handover_to_inactive_or_other_company_user_rejected(self):
        a = self.unit()
        inactive = User.objects.create_user(username='gone', password='x', company='LP', permissions=[], is_active=False)
        other = User.objects.create_user(username='flagger', password='x', company='FLAG', permissions=[])
        for u in (inactive, other):
            with self.assertRaises(AssetError) as ctx:
                hs.start_handover(self.actor, a, 1, to_holder=u)
            self.assertEqual(ctx.exception.status_code, 400)

    def test_bulk_to_person_rejected(self):
        a = self.bulk()
        with self.assertRaises(AssetError) as ctx:
            hs.start_handover(self.actor, a, 2, to_holder=self.recipient)
        self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(AssetError):
            hs.assign_to_holder(self.actor, a, self.recipient)

    def test_to_location_only_moves_immediately(self):
        a = self.bulk(qty=5)
        h = hs.start_handover(self.actor, a, 5, to_location=self.room2)
        a.refresh_from_db()
        self.assertEqual((h.status, h.fallback), ('COMPLETED', 'NONE'))
        self.assertEqual(a.assigned_location_id, self.room2.pk)

    def test_accept_assigns_and_logs_with_handover_id(self):
        a = self.unit()
        h = hs.start_handover(self.actor, a, 1, to_holder=self.recipient)
        h = hs.accept_handover(self.recipient, h)
        a.refresh_from_db()
        self.assertEqual((h.status, h.accepted_by_id, a.assigned_to_id), ('COMPLETED', self.recipient.pk, self.recipient.pk))
        log = AssetLog.objects.filter(action='ASSIGNED').latest('id')
        self.assertEqual((log.handover_id, log.from_holder_id, log.to_holder_id), (h.pk, self.holder.pk, self.recipient.pk))

    def test_accept_permissions_and_stale(self):
        a = self.unit()
        h = hs.start_handover(self.actor, a, 1, to_holder=self.recipient)
        with self.assertRaises(AssetError) as ctx:
            hs.accept_handover(self.actor, h)
        self.assertEqual(ctx.exception.status_code, 403)
        Asset.objects.filter(pk=a.pk).update(assigned_to=self.manager)
        with self.assertRaises(AssetError) as ctx:
            hs.accept_handover(self.admin, h)
        self.assertEqual(ctx.exception.status_code, 409)
        h.refresh_from_db()
        self.assertEqual(h.status, 'CANCELLED')

    def test_reject_falls_back(self):
        a = self.unit()
        h = hs.start_handover(self.actor, a, 1, to_holder=self.recipient)
        h = hs.reject_handover(self.recipient, h, note='no thanks')
        a.refresh_from_db()
        self.assertEqual((h.status, h.fallback, a.assigned_to_id), ('REJECTED', 'SPACE_MANAGER', self.manager.pk))

    def test_cancel(self):
        a = self.unit()
        h = hs.start_handover(self.actor, a, 1, to_holder=self.recipient)
        with self.assertRaises(AssetError) as ctx:
            hs.cancel_handover(self.recipient, h)
        self.assertEqual(ctx.exception.status_code, 403)
        h = hs.cancel_handover(self.actor, h)
        a.refresh_from_db()
        self.assertEqual((h.status, a.assigned_to_id), ('CANCELLED', self.holder.pk))

    def test_expire_pending_applies_fallback(self):
        a = self.unit()
        h = hs.start_handover(self.actor, a, 1, to_holder=self.recipient)
        self.assertEqual(hs.expire_pending(now=timezone.now()), 0)
        n = hs.expire_pending(now=timezone.now() + timedelta(days=4))
        h.refresh_from_db()
        a.refresh_from_db()
        self.assertEqual((n, h.status, h.fallback, a.assigned_to_id), (1, 'EXPIRED', 'SPACE_MANAGER', self.manager.pk))
        log = AssetLog.objects.filter(action='ASSIGNED').latest('id')
        self.assertIsNone(log.actor_id)
        self.assertEqual(log.reason, 'Handover expired')

    def test_expire_skips_when_asset_already_moved(self):
        a = self.unit()
        h = hs.start_handover(self.actor, a, 1, to_holder=self.recipient)
        Asset.objects.filter(pk=a.pk).update(assigned_to=None)
        logs = AssetLog.objects.count()
        n = hs.expire_pending(now=timezone.now() + timedelta(days=4))
        h.refresh_from_db()
        self.assertEqual((n, h.status), (0, 'CANCELLED'))
        self.assertEqual(AssetLog.objects.count(), logs)

    def test_command_prints_count(self):
        out = StringIO()
        call_command('expire_asset_handovers', stdout=out)
        self.assertEqual(out.getvalue().strip(), '0')

    # ---- fix round 1 ----
    def pending(self, a=None):
        a = a or self.unit()
        return a, hs.start_handover(self.actor, a, 1, to_holder=self.recipient)

    def test_reject_non_pending_is_409(self):
        _a, h = self.pending()
        hs.cancel_handover(self.actor, h)
        with self.assertRaises(AssetError) as ctx:
            hs.reject_handover(self.recipient, h)
        self.assertEqual(ctx.exception.status_code, 409)

    def test_reject_by_stranger_is_403(self):
        _a, h = self.pending()
        with self.assertRaises(AssetError) as ctx:
            hs.reject_handover(self.actor, h)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_reject_stale_cancels_and_409(self):
        a, h = self.pending()
        Asset.objects.filter(pk=a.pk).update(assigned_to=self.manager)
        logs = AssetLog.objects.count()
        with self.assertRaises(AssetError) as ctx:
            hs.reject_handover(self.recipient, h)
        self.assertEqual(ctx.exception.status_code, 409)
        h.refresh_from_db()
        self.assertEqual(h.status, 'CANCELLED')
        self.assertEqual(AssetLog.objects.count(), logs)

    def test_reject_keeps_initiator_reason(self):
        a = self.unit()
        h = hs.start_handover(self.actor, a, 1, to_holder=self.recipient, reason='original')
        h = hs.reject_handover(self.recipient, h, note='nope')
        self.assertEqual(h.no_recipient_note, 'original')
        self.assertIn('nope', AssetLog.objects.filter(handover=h).get().note)

    def test_recipient_equal_to_holder_is_400(self):
        a = self.unit()
        with self.assertRaises(AssetError) as ctx:
            hs.start_handover(self.actor, a, 1, to_holder=self.holder)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_holder_and_location_together_is_400(self):
        a = self.unit()
        with self.assertRaises(AssetError) as ctx:
            hs.start_handover(self.actor, a, 1, to_holder=self.recipient, to_location=self.room2)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_other_company_space_manager_goes_to_pool(self):
        self.manager.company = 'FLAG'
        self.manager.save()
        a = self.unit()
        h = hs.start_handover(self.actor, a, 1, no_recipient_reason='SPARE')
        self.assertEqual(h.fallback, 'POOL')

    def test_bulk_fallback_partial_quantity_is_400(self):
        a = self.bulk(qty=5)
        with self.assertRaises(AssetError) as ctx:
            hs.start_handover(self.actor, a, 2, no_recipient_reason='SPARE')
        self.assertEqual(ctx.exception.status_code, 400)
        h = hs.start_handover(self.actor, a, 5, no_recipient_reason='SPARE')
        self.assertEqual(h.fallback, 'SPACE_MANAGER')

    def test_bulk_space_manager_log_has_no_holder(self):
        a = self.bulk()
        hs.start_handover(self.actor, a, 5, no_recipient_reason='SPARE')
        log = AssetLog.objects.filter(action='ASSIGNED').get()
        self.assertIsNone(log.to_holder_id)
        self.assertIn('Stays in', log.note)

    def test_expire_cancels_when_location_changed(self):
        a, h = self.pending()
        Asset.objects.filter(pk=a.pk).update(assigned_location=self.room2)
        logs = AssetLog.objects.count()
        n = hs.expire_pending(now=timezone.now() + timedelta(days=4))
        h.refresh_from_db()
        self.assertEqual((n, h.status), (0, 'CANCELLED'))
        self.assertEqual(AssetLog.objects.count(), logs)

    def test_expire_retired_asset_cancelled_and_others_continue(self):
        a1, h1 = self.pending()
        a2, h2 = self.pending(self.unit())
        a3, h3 = self.pending(self.unit())
        Asset.objects.filter(pk=a1.pk).update(status='RETIRED')
        real = hs.resolve_fallback

        def flaky(actor, asset, *a, **kw):
            if asset.pk == a2.pk:
                raise AssetError('boom', 400)
            return real(actor, asset, *a, **kw)

        with mock.patch.object(hs, 'resolve_fallback', flaky):
            with self.assertLogs('hr.asset_handover_services', 'WARNING'):
                n = hs.expire_pending(now=timezone.now() + timedelta(days=4))
        for h in (h1, h2, h3):
            h.refresh_from_db()
        self.assertEqual(n, 1)
        self.assertEqual((h1.status, h2.status, h3.status), ('CANCELLED', 'CANCELLED', 'EXPIRED'))
        self.assertIn('retired', h1.no_recipient_note)

    def test_expire_database_error_on_one_item_does_not_block_others(self):
        from django.db import DatabaseError
        a1, h1 = self.pending()
        a2, h2 = self.pending(self.unit())
        real = hs.resolve_fallback

        def flaky(actor, asset, *a, **kw):
            if asset.pk == a1.pk:
                raise DatabaseError('lock timeout')
            return real(actor, asset, *a, **kw)

        with mock.patch.object(hs, 'resolve_fallback', flaky):
            with self.assertLogs('hr.asset_handover_services', 'WARNING'):
                n = hs.expire_pending(now=timezone.now() + timedelta(days=4))
        h1.refresh_from_db()
        h2.refresh_from_db()
        self.assertEqual((n, h1.status, h2.status), (1, 'PENDING', 'EXPIRED'))

    def test_exactly_one_log_row_per_fallback_action(self):
        for outcome_room in (self.room, self.bare_room):
            a = self.unit(room=outcome_room)
            before = AssetLog.objects.count()
            hs.resolve_fallback(self.actor, a, 'x')
            self.assertEqual(AssetLog.objects.count(), before + 1)
        b = self.bulk()
        before = AssetLog.objects.count()
        hs.resolve_fallback(self.actor, b, 'x')
        self.assertEqual(AssetLog.objects.count(), before + 1)

    def test_expire_pending_cancels_handover_whose_asset_was_deleted(self):
        a1, h1 = self.pending()
        a2, h2 = self.pending(self.unit())
        Asset.objects.filter(pk=a1.pk).delete()
        h1.refresh_from_db()
        self.assertIsNone(h1.asset_id)
        n = hs.expire_pending(now=timezone.now() + timedelta(days=4))
        h1.refresh_from_db()
        h2.refresh_from_db()
        self.assertEqual((n, h1.status, h2.status), (1, 'CANCELLED', 'EXPIRED'))
        self.assertIn('asset deleted', h1.no_recipient_note)

    def test_release_assets_of_user_unexpected_error_does_not_stop_others(self):
        a1 = self.unit()
        a2 = self.unit()
        real = hs.resolve_fallback

        def flaky(actor, asset, *a, **kw):
            if asset.pk == a1.pk:
                raise RuntimeError('boom')
            return real(actor, asset, *a, **kw)

        with mock.patch.object(hs, 'resolve_fallback', flaky):
            with self.assertLogs('hr.asset_handover_services', 'ERROR'):
                n = hs.release_assets_of_user(self.actor, self.holder, 'left')
        a1.refresh_from_db()
        a2.refresh_from_db()
        self.assertEqual(n, 1)
        self.assertEqual(a1.assigned_to_id, self.holder.pk)
        self.assertEqual(a2.assigned_to_id, self.manager.pk)

    def test_release_assets_of_user_cancel_error_does_not_stop_release(self):
        a1 = self.unit()
        self.pending(self.unit())
        with mock.patch.object(hs, '_cancel_with_note', side_effect=RuntimeError('boom')):
            with self.assertLogs('hr.asset_handover_services', 'ERROR'):
                n = hs.release_assets_of_user(self.actor, self.holder, 'left')
        self.assertEqual(n, 2)
