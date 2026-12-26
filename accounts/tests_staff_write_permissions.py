from rest_framework.test import APITestCase

from accounts.models import AppPermission, Role, User


def make_user(username, permissions=None, **extra):
    return User.objects.create_user(
        username=username, password='Password123!', company=extra.pop('company', 'LP'),
        permissions=permissions or [], **extra,
    )


class StaffWritePermissionTests(APITestCase):
    """staff:read_tenant is for viewing. Writing staff or roles needs an edit permission."""

    def setUp(self):
        self.viewer = make_user('viewer', ['staff:read_tenant', 'tasks:edit_any'])
        self.target = make_user('target', salary=1000)
        self.power_perm, _ = AppPermission.objects.get_or_create(name='fees:accounts')
        self.power_role = Role.objects.create(name='POWERFUL')
        self.power_role.permissions.add(self.power_perm)

    def _as(self, *permissions):
        self.client.force_authenticate(make_user('actor', list(permissions)))

    def _new_staff(self):
        return {
            'username': 'newbie', 'first_name': 'New', 'last_name': 'Bie', 'email': 'n@example.com',
            'password': 'Password123!', 'company': 'LP', 'db_roles': [self.power_role.pk],
        }

    # --- viewers are refused -------------------------------------------------

    def test_viewer_cannot_create_staff(self):
        self.client.force_authenticate(self.viewer)
        response = self.client.post('/api/staff/create/', self._new_staff(), format='json')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.filter(username='newbie').exists())

    def test_viewer_cannot_change_salary_of_staff(self):
        self.client.force_authenticate(self.viewer)
        for method in (self.client.patch, self.client.put):
            response = method(f'/api/staff/{self.target.pk}/update/', {'salary': '9999'}, format='json')
            self.assertEqual(response.status_code, 403)
        self.target.refresh_from_db()
        self.assertEqual(self.target.salary, 1000)

    def test_viewer_cannot_give_themself_roles_and_permissions(self):
        self.client.force_authenticate(self.viewer)
        response = self.client.patch(
            f'/api/staff/{self.viewer.pk}/update/',
            {'permissions': ['staff:edit_any'], 'db_roles': [self.power_role.pk]}, format='json',
        )
        self.assertEqual(response.status_code, 403)
        self.viewer.refresh_from_db()
        self.assertNotIn('staff:edit_any', self.viewer.permissions)
        self.assertFalse(self.viewer.db_roles.exists())

    def test_viewer_cannot_create_role(self):
        self.client.force_authenticate(self.viewer)
        response = self.client.post(
            '/api/roles/', {'name': 'SNEAKY', 'permission_ids': [self.power_perm.pk]}, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Role.objects.filter(name='SNEAKY').exists())

    def test_viewer_cannot_change_or_delete_role(self):
        self.client.force_authenticate(self.viewer)
        url = f'/api/roles/{self.power_role.pk}/'
        self.assertEqual(self.client.patch(url, {'permission_ids': []}, format='json').status_code, 403)
        self.assertEqual(self.client.put(url, {'name': 'X', 'permission_ids': []}, format='json').status_code, 403)
        self.assertEqual(self.client.delete(url).status_code, 403)
        self.power_role.refresh_from_db()
        self.assertEqual(list(self.power_role.permissions.all()), [self.power_perm])

    def test_company_editor_cannot_write_roles(self):
        """Roles are shared by every company; the website offers role writes to staff:edit_any only."""
        self._as('staff:read_tenant', 'staff:edit_tenant', 'tasks:edit_any')
        self.assertEqual(self.client.post('/api/roles/', {'name': 'R2'}, format='json').status_code, 403)
        url = f'/api/roles/{self.power_role.pk}/'
        self.assertEqual(self.client.patch(url, {'name': 'R3'}, format='json').status_code, 403)

    # --- viewing keeps working -----------------------------------------------

    def test_viewer_can_still_view(self):
        self.client.force_authenticate(self.viewer)
        for url in ('/api/staff/', f'/api/staff/{self.target.pk}/', '/api/roles/', '/api/permissions/',
                    f'/api/roles/{self.power_role.pk}/'):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    # --- editors keep working ------------------------------------------------

    def test_either_edit_permission_can_create_staff_without_read_tenant(self):
        for number, permission in enumerate(('staff:edit_any', 'staff:edit_tenant')):
            self.client.force_authenticate(make_user(f'editor{number}', [permission]))
            data = {**self._new_staff(), 'username': f'new{number}'}
            response = self.client.post('/api/staff/create/', data, format='json')
            self.assertEqual(response.status_code, 201, response.content)
            self.assertTrue(User.objects.filter(username=f'new{number}').exists())

    def test_either_edit_permission_can_update_staff(self):
        for number, permission in enumerate(('staff:edit_any', 'staff:edit_tenant')):
            self.client.force_authenticate(make_user(f'editor{number}', [permission]))
            response = self.client.patch(
                f'/api/staff/{self.target.pk}/update/', {'salary': str(2000 + number)}, format='json')
            self.assertEqual(response.status_code, 200, response.content)
            self.target.refresh_from_db()
            self.assertEqual(self.target.salary, 2000 + number)

    def test_edit_any_can_manage_roles(self):
        self._as('staff:read_tenant', 'staff:edit_any', 'tasks:edit_any')
        self.assertEqual(self.client.post('/api/roles/', {'name': 'R2'}, format='json').status_code, 201)
        url = f'/api/roles/{self.power_role.pk}/'
        self.assertEqual(self.client.put(url, {'name': 'R3', 'permission_ids': []}, format='json').status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 204)
