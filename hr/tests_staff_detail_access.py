from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

User = get_user_model()


class StaffDetailAccessTests(APITestCase):
    """GET /api/staffs/<id>/ carries salary and personal phone."""

    def setUp(self):
        self.target = self._user('target', salary=1000, personal_phone='9000000001')
        self.url = f'/api/staffs/{self.target.pk}/'

    def _user(self, username, permissions=None, **extra):
        return User.objects.create_user(
            username=username, password='Password123!', company='LP', permissions=permissions or [], **extra)

    def test_user_without_staff_permission_is_refused(self):
        self.client.force_authenticate(self._user('nobody'))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('salary', response.data)

    def test_read_own_does_not_open_other_people(self):
        self.client.force_authenticate(self._user('own', ['staff:read_own']))
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_refusal_does_not_reveal_which_ids_exist(self):
        self.client.force_authenticate(self._user('nobody'))
        self.assertEqual(self.client.get('/api/staffs/999999/').status_code, 403)

    def test_person_can_read_their_own_record(self):
        self.client.force_authenticate(self.target)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['personal_phone'], '9000000001')

    def test_staff_permissions_can_read_anyone(self):
        for number, permission in enumerate(
                ('staff:read_any', 'staff:read_tenant', 'staff:edit_any', 'staff:edit_tenant')):
            self.client.force_authenticate(self._user(f'hr{number}', [permission]))
            self.assertEqual(self.client.get(self.url).status_code, 200, permission)
