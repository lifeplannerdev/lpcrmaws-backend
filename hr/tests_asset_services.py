from unittest import mock

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase

from hr import asset_services as svc
from hr.asset_services import AssetError
from hr.models import Asset, AssetCategory, AssetLog, Branch, Location

User = get_user_model()


class AssetServiceTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user(
            username='svc_actor', password='Password123!', company='LP', permissions=[],
        )
        self.b1 = Branch.objects.create(name='Kochi', company='LP')
        self.b2 = Branch.objects.create(name='Calicut', company='LP')
        self.room_a = Location.objects.create(name='Room A', company='LP', branch=self.b1)
        self.room_b = Location.objects.create(name='Room B', company='LP', branch=self.b2)
        self.flag_room = Location.objects.create(name='Flag Room', company='FLAG')
        self.unit_cat = AssetCategory.objects.create(name='Laptop')
        self.bulk_cat = AssetCategory.objects.create(name='Chair')

    def bulk(self, qty=10, room=None, name='Chairs', company='LP'):
        return svc.create_asset(
            self.actor, name=name, company=company, category=self.bulk_cat,
            quantity=qty, assigned_location=room or self.room_a,
        )

    def logs(self, action=None):
        qs = AssetLog.objects.all()
        return qs.filter(action=action) if action else qs

    def test_create_writes_created_log_and_import_action(self):
        a = self.bulk()
        self.assertTrue(a.asset_tag)
        log = self.logs('CREATED').get()
        self.assertEqual((log.asset_id, log.company, log.quantity, log.actor_id), (a.pk, 'LP', 10, self.actor.pk))
        self.assertIn(a.asset_tag, log.asset_label)
        svc.create_asset(self.actor, log_action='IMPORTED', name='X', company='LP', category=self.bulk_cat)
        self.assertEqual(self.logs('IMPORTED').count(), 1)

    def test_create_unit_with_bad_quantity_is_400(self):
        with self.assertRaises(AssetError) as ctx:
            svc.create_asset(self.actor, name='L', company='LP', category=self.unit_cat, quantity=3)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.logs().count(), 0)

    def test_create_retries_tag_collision_then_409(self):
        real_save = Asset.save
        calls = {'n': 0}

        def flaky(self_, *a, **kw):
            calls['n'] += 1
            if calls['n'] < 3:
                raise IntegrityError('UNIQUE constraint failed: hr_asset.company, hr_asset.asset_tag')
            return real_save(self_, *a, **kw)

        with mock.patch.object(Asset, 'save', flaky):
            asset = svc.create_asset(self.actor, name='L', company='LP', category=self.unit_cat)
        self.assertEqual(calls['n'], 3)
        self.assertEqual(self.logs('CREATED').count(), 1)
        self.assertTrue(Asset.objects.filter(pk=asset.pk).exists())

        def always(self_, *a, **kw):
            raise IntegrityError('UNIQUE constraint failed: hr_asset.company, hr_asset.asset_tag')

        before = self.logs().count()
        with mock.patch.object(Asset, 'save', always):
            with self.assertRaises(AssetError) as ctx:
                svc.create_asset(self.actor, name='L2', company='LP', category=self.unit_cat)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self.logs().count(), before)

    def test_update_logs_changed_fields(self):
        a = self.bulk()
        svc.update_asset(self.actor, a, name='Chairs 2', notes='hi')
        log = self.logs('EDITED').get()
        self.assertIn('name', log.note)
        self.assertIn('notes', log.note)
        a.refresh_from_db()
        self.assertEqual(a.name, 'Chairs 2')

    def test_adjust_quantity(self):
        a = self.bulk(10)
        svc.adjust_quantity(self.actor, a, 7, 'Broken')
        a.refresh_from_db()
        self.assertEqual(a.quantity, 7)
        log = self.logs('QTY_CHANGED').get()
        self.assertIn('-3', log.note)
        self.assertEqual(log.reason, 'Broken')
        for bad in (-1,):
            with self.assertRaises(AssetError):
                svc.adjust_quantity(self.actor, a, bad, 'x')
        with self.assertRaises(AssetError):
            svc.adjust_quantity(self.actor, a, 5, '  ')
        unit = svc.create_asset(self.actor, name='L', company='LP', category=self.unit_cat)
        with self.assertRaises(AssetError) as ctx:
            svc.adjust_quantity(self.actor, unit, 1, 'x')
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.logs('QTY_CHANGED').count(), 1)

    def test_move_partial_bulk_splits_and_conserves_total(self):
        a = self.bulk(10)
        moved = svc.move_asset(self.actor, a, self.room_b, quantity=4, reason='Need')
        a.refresh_from_db()
        self.assertEqual(a.quantity, 6)
        self.assertEqual(a.assigned_location_id, self.room_a.pk)
        self.assertNotEqual(moved.pk, a.pk)
        self.assertEqual(moved.quantity, 4)
        self.assertEqual(moved.assigned_location_id, self.room_b.pk)
        self.assertEqual(moved.branch_id, self.b2.pk)
        self.assertEqual(moved.status, 'IN_USE')
        total = sum(Asset.objects.filter(name='Chairs').values_list('quantity', flat=True))
        self.assertEqual(total, 10)
        log = self.logs('MOVED').get()
        self.assertEqual((log.quantity, log.from_location_id, log.to_location_id), (4, self.room_a.pk, self.room_b.pk))
        self.assertEqual(log.asset_id, moved.pk)

    def test_move_into_room_with_same_item_merges(self):
        a = self.bulk(10)
        existing = self.bulk(3, room=self.room_b)
        # partial merge
        res = svc.move_asset(self.actor, a, self.room_b, quantity=2)
        self.assertEqual(res.pk, existing.pk)
        existing.refresh_from_db()
        a.refresh_from_db()
        self.assertEqual((existing.quantity, a.quantity), (5, 8))
        # whole-line merge deletes source after logging
        res = svc.move_asset(self.actor, a, self.room_b)
        self.assertEqual(res.pk, existing.pk)
        existing.refresh_from_db()
        self.assertEqual(existing.quantity, 13)
        self.assertFalse(Asset.objects.filter(pk=a.pk).exists())
        last = self.logs('MOVED').order_by('-id').first()
        self.assertEqual(last.asset_id, existing.pk)
        self.assertEqual(last.quantity, 8)

    def test_move_whole_line_without_target_relocates(self):
        a = self.bulk(5)
        res = svc.move_asset(self.actor, a, self.room_b)
        self.assertEqual(res.pk, a.pk)
        a.refresh_from_db()
        self.assertEqual((a.quantity, a.assigned_location_id, a.branch_id), (5, self.room_b.pk, self.b2.pk))

    def test_move_more_than_available_is_400_and_no_log(self):
        a = self.bulk(5)
        before = self.logs().count()
        for q in (6, 0, -2):
            with self.assertRaises(AssetError) as ctx:
                svc.move_asset(self.actor, a, self.room_b, quantity=q)
            self.assertEqual(ctx.exception.status_code, 400)
        a.refresh_from_db()
        self.assertEqual((a.quantity, a.assigned_location_id), (5, self.room_a.pk))
        self.assertEqual(self.logs().count(), before)
        self.assertEqual(Asset.objects.filter(name='Chairs').count(), 1)

    def test_unit_asset_moves_whole(self):
        u = svc.create_asset(self.actor, name='L', company='LP', category=self.unit_cat,
                             assigned_location=self.room_a)
        with self.assertRaises(AssetError):
            svc.move_asset(self.actor, u, self.room_b, quantity=2)
        res = svc.move_asset(self.actor, u, self.room_b, quantity=1)
        self.assertEqual(res.pk, u.pk)
        u.refresh_from_db()
        self.assertEqual((u.assigned_location_id, u.branch_id, u.quantity), (self.room_b.pk, self.b2.pk, 1))

    def test_move_to_same_room_and_retired_rejected(self):
        a = self.bulk(5)
        with self.assertRaises(AssetError) as ctx:
            svc.move_asset(self.actor, a, self.room_a)
        self.assertEqual(ctx.exception.status_code, 400)
        a.status = 'RETIRED'
        a.save()
        with self.assertRaises(AssetError):
            svc.move_asset(self.actor, a, self.room_b)
        self.assertEqual(self.logs('MOVED').count(), 0)

    def test_move_status_rules(self):
        pooled = svc.create_asset(self.actor, name='P', company='LP', category=self.unit_cat, status='IN_POOL')
        svc.move_asset(self.actor, pooled, self.room_a)
        pooled.refresh_from_db()
        self.assertEqual(pooled.status, 'IN_USE')
        nv = svc.create_asset(self.actor, name='N', company='LP', category=self.unit_cat,
                              assigned_location=self.room_a, status='NEEDS_VERIFICATION')
        svc.move_asset(self.actor, nv, self.room_b)
        nv.refresh_from_db()
        self.assertEqual(nv.status, 'NEEDS_VERIFICATION')

    def test_cross_company_target_room_rejected(self):
        a = self.bulk(5)
        with self.assertRaises(AssetError) as ctx:
            svc.move_asset(self.actor, a, self.flag_room)
        self.assertEqual(ctx.exception.status_code, 400)
        a.refresh_from_db()
        self.assertEqual(a.assigned_location_id, self.room_a.pk)
        self.assertEqual(self.logs('MOVED').count(), 0)

    def test_every_service_writes_exactly_one_log_row(self):
        def delta(fn):
            before = self.logs().count()
            fn()
            return self.logs().count() - before

        holder = {}

        def create():
            holder['a'] = self.bulk(10)

        self.assertEqual(delta(create), 1)
        a = holder['a']
        self.assertEqual(delta(lambda: svc.update_asset(self.actor, a, notes='n')), 1)
        self.assertEqual(delta(lambda: svc.adjust_quantity(self.actor, a, 9, 'r')), 1)
        self.assertEqual(delta(lambda: svc.move_asset(self.actor, a, self.room_b, quantity=2)), 1)
        self.assertEqual(delta(lambda: svc.move_asset(self.actor, a, self.room_b)), 1)
        b = Asset.objects.get(name='Chairs')
        self.assertEqual(delta(lambda: svc.delete_asset(self.actor, b)), 1)

    def test_delete_asset_logs_before_delete_and_keeps_label(self):
        a = self.bulk(3)
        label = f'{a.name} [{a.asset_tag}]'
        svc.delete_asset(self.actor, a)
        self.assertFalse(Asset.objects.filter(pk=a.pk).exists())
        log = self.logs('DELETED').get()
        self.assertIsNone(log.asset_id)
        self.assertEqual(log.asset_label, label)
        self.assertEqual(log.company, 'LP')

    def test_delete_nonempty_location_is_409(self):
        self.bulk(2)
        with self.assertRaises(AssetError) as ctx:
            svc.delete_location_guard(self.room_a)
        self.assertEqual(ctx.exception.status_code, 409)
        svc.delete_location_guard(self.room_b)

    def test_cross_company_never_merged(self):
        # same name/category in a same-named room of another company is not a merge target
        other_room = Location.objects.create(name='Flag Room 2', company='FLAG')
        self.bulk(3, room=other_room, company='FLAG')
        a = self.bulk(5)
        res = svc.move_asset(self.actor, a, self.room_b)
        self.assertEqual(res.company, 'LP')
        self.assertEqual(Asset.objects.get(pk=res.pk).quantity, 5)
