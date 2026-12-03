from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import TestCase

from handover.models import HandoverCase, HandoverItem
from handover.permissions import (
    all_companies, can_manage, can_reveal, can_signoff, can_view_all, visible_cases, visible_items,
)

User = get_user_model()


def make_user(username, company='FDS', permissions=None, **extra):
    return User.objects.create_user(
        username=username, password='Password123!', company=company,
        permissions=permissions or [], **extra,
    )


def fresh(user):
    # Re-fetch so the per-instance _dynamic_perms_cache never leaks between checks.
    return User.objects.get(pk=user.pk)


class HandoverScopeTests(TestCase):
    def setUp(self):
        self.fds_a = make_user('fds-a', 'FDS')
        self.fds_b = make_user('fds-b', 'FDS')
        self.flag_a = make_user('flag-a', 'FLAG')
        self.item_a = self._item(self.fds_a, 'FDS', 'a')
        self.item_b = self._item(self.fds_b, 'FDS', 'b')
        self.item_flag = self._item(self.flag_a, 'FLAG', 'flag')

    def _item(self, holder, company, title):
        return HandoverItem.objects.create(
            company=company, holder=holder, item_type='NOTE', title=title, created_by=holder,
        )

    def _case(self, leaver, successor, company):
        return HandoverCase.objects.create(
            company=company, leaver=leaver, successor=successor, opened_by=leaver,
        )

    def test_view_own_sees_only_own_items(self):
        user = make_user('own', 'FDS', ['handover:view_own'])
        own = self._item(user, 'FDS', 'mine')
        self.assertEqual(set(visible_items(fresh(user))), {own})

    def test_view_own_cases_include_leaver_and_successor(self):
        user = make_user('own2', 'FDS', ['handover:view_own'])
        as_leaver = self._case(user, self.fds_a, 'FDS')
        as_successor = self._case(self.fds_b, user, 'FDS')
        self._case(self.fds_a, self.fds_b, 'FDS')  # unrelated
        self.assertEqual(set(visible_cases(fresh(user))), {as_leaver, as_successor})

    def test_view_all_limited_to_own_company(self):
        user = make_user('all', 'FDS', ['handover:view_all'])
        user = fresh(user)
        self.assertEqual(set(visible_items(user)), {self.item_a, self.item_b})
        self.assertFalse(visible_items(user).filter(company='FLAG').exists())

    def test_all_companies_lifts_isolation(self):
        user = make_user('global', 'FDS', ['handover:view_all', 'handover:all_companies'])
        self.assertEqual(
            set(visible_items(fresh(user))), {self.item_a, self.item_b, self.item_flag},
        )

    def test_no_permission_gets_none(self):
        user = fresh(make_user('nobody', 'FDS'))
        self.assertFalse(visible_items(user).exists())
        self.assertFalse(visible_cases(user).exists())

    def test_superuser_sees_everything(self):
        su = make_user('root', 'FDS', is_superuser=True)
        case = self._case(self.flag_a, None, 'FLAG')
        su = fresh(su)
        self.assertEqual(visible_items(su).count(), 3)
        self.assertEqual(set(visible_cases(su)), {case})
        self.assertTrue(all_companies(su))
        self.assertTrue(can_view_all(su))

    def test_anonymous_user_gets_nothing(self):
        anon = AnonymousUser()
        self.assertFalse(visible_items(anon).exists())
        self.assertFalse(visible_cases(anon).exists())
        for fn in (can_view_all, can_manage, can_signoff, can_reveal, all_companies):
            self.assertFalse(fn(anon))

    def test_flag_helpers(self):
        manager = fresh(make_user('mgr', 'FDS', ['handover:manage']))
        self.assertTrue(can_manage(manager))
        self.assertTrue(can_view_all(manager))
        self.assertFalse(can_reveal(manager))
        self.assertFalse(can_signoff(manager))
        self.assertFalse(all_companies(manager))
        revealer = fresh(make_user('rev', 'FDS', ['handover:reveal_secrets', 'handover:signoff']))
        self.assertTrue(can_reveal(revealer))
        self.assertTrue(can_signoff(revealer))
