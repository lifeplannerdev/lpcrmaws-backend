import logging
import shutil
import tempfile

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase

from credentials.models import Credential
from hr.models import Asset
from handover.models import HandoverItem

User = get_user_model()
URL = '/api/handover/items/'
PLAINTEXT = 'S3cretPW!'


def make_user(username, company='FDS', permissions=None):
    return User.objects.create_user(
        username=username, password='Password123!', company=company, permissions=permissions or [],
    )


def results(response):
    data = response.json()
    return data['results'] if isinstance(data, dict) and 'results' in data else data


@override_settings(FERNET_KEY=Fernet.generate_key().decode())
class RegisterApiTests(APITestCase):
    def setUp(self):
        logging.disable(logging.WARNING)  # expected 4xx request logs
        self.addCleanup(logging.disable, logging.NOTSET)
        self._tmp = tempfile.mkdtemp()
        file_field = HandoverItem._meta.get_field('file')
        self._orig_storage = file_field.storage
        file_field.storage = FileSystemStorage(location=self._tmp, base_url='/media-test/')
        self.addCleanup(self._restore_storage)

        self.manager = make_user('mgr', 'FDS', ['handover:manage'])
        self.holder = make_user('holder', 'FDS')
        self.flag_holder = make_user('flag-holder', 'FLAG')

    def _restore_storage(self):
        HandoverItem._meta.get_field('file').storage = self._orig_storage
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _auth(self, user):
        self.client.force_authenticate(User.objects.get(pk=user.pk))

    def _item(self, holder, company, title='t', **extra):
        return HandoverItem.objects.create(
            company=company, holder=holder, item_type='NOTE', title=title, created_by=self.manager, **extra,
        )

    def _credential(self, creator, **extra):
        credential = Credential(title='Portal', username='u', web_mail='u@x.com', created_by=creator, **extra)
        credential.set_password(PLAINTEXT)
        credential.save()
        return credential

    def test_list_scoped_by_company(self):
        mine = self._item(self.holder, 'FDS', 'mine')
        self._item(self.flag_holder, 'FLAG', 'other')
        self._auth(self.manager)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in results(response)], [mine.id])
        other = HandoverItem.objects.get(company='FLAG')
        self.assertEqual(self.client.get(f'{URL}{other.id}/').status_code, 404)

    def test_manage_can_create_login_item_linked_to_credential(self):
        credential = self._credential(self.manager)
        self._auth(self.manager)
        response = self.client.post(URL, {
            'holder': self.holder.id, 'item_type': 'LOGIN', 'title': 'Portal login',
            'credential': str(credential.id), 'company': 'FLAG',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        item = HandoverItem.objects.get(pk=response.json()['id'])
        self.assertEqual(item.company, 'FDS')
        self.assertEqual(item.created_by, self.manager)
        self.assertEqual(item.credential_id, credential.id)
        self.assertEqual(
            response.json()['credential_summary'],
            {'title': 'Portal', 'username': 'u', 'web_mail': 'u@x.com'},
        )

    def test_create_for_other_company_holder_is_404(self):
        self._auth(self.manager)
        response = self.client.post(URL, {
            'holder': self.flag_holder.id, 'item_type': 'NOTE', 'title': 'x',
        }, format='json')
        self.assertEqual(response.status_code, 404)
        self.assertFalse(HandoverItem.objects.exists())

    def test_credential_actor_cannot_see_is_rejected(self):
        credential = self._credential(self.holder)  # created by someone else, not shared with manager
        self._auth(self.manager)
        response = self.client.post(URL, {
            'holder': self.holder.id, 'item_type': 'LOGIN', 'title': 'x', 'credential': str(credential.id),
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('credential', response.json())
        self.assertFalse(HandoverItem.objects.exists())

    def test_response_never_contains_password_or_fernet_token(self):
        credential = self._credential(self.manager)
        item = self._item(self.holder, 'FDS', 'login', credential=credential)
        item.item_type = 'LOGIN'
        item.save()
        self._auth(self.manager)
        for url in (URL, f'{URL}{item.id}/'):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(PLAINTEXT.encode(), response.content)
            self.assertNotIn(credential.encrypted_password.encode(), response.content)
            self.assertNotIn(b'encrypted_password', response.content)

    def _create(self, **payload):
        self._auth(self.manager)
        body = {'holder': self.holder.id, 'title': 'x', **payload}
        return self.client.post(URL, body, format='multipart' if 'file' in payload else 'json')

    def test_phone_requires_number(self):
        response = self._create(item_type='PHONE')
        self.assertEqual(response.status_code, 400)
        self.assertIn('phone_number', response.json())
        self.assertEqual(self._create(item_type='PHONE', phone_number='99999').status_code, 201)

    def test_file_requires_file(self):
        response = self._create(item_type='FILE')
        self.assertEqual(response.status_code, 400)
        self.assertIn('file', response.json())
        upload = SimpleUploadedFile('a.txt', b'hello')
        response = self._create(item_type='FILE', file=upload)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.json()['file_url'].endswith('.txt'))
        self.assertNotIn('file', response.json())

    def test_link_requires_url(self):
        response = self._create(item_type='LINK')
        self.assertEqual(response.status_code, 400)
        self.assertIn('url', response.json())
        self.assertEqual(self._create(item_type='LINK', url='https://example.com').status_code, 201)

    def test_delete_not_allowed(self):
        item = self._item(self.holder, 'FDS')
        self._auth(self.manager)
        self.assertEqual(self.client.delete(f'{URL}{item.id}/').status_code, 405)
        self.assertTrue(HandoverItem.objects.filter(pk=item.pk).exists())

    def test_retire_via_patch(self):
        item = self._item(self.holder, 'FDS')
        self._auth(self.manager)
        response = self.client.patch(f'{URL}{item.id}/', {'status': 'RETIRED'}, format='json')
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, 'RETIRED')

    def test_view_own_cannot_create(self):
        user = make_user('own', 'FDS', ['handover:view_own'])
        self._auth(user)
        response = self.client.post(URL, {'holder': user.id, 'item_type': 'NOTE', 'title': 'x'}, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get(URL).status_code, 200)

    def test_asset_from_other_company_is_404_on_create_and_patch(self):
        foreign = Asset.objects.create(name='Laptop', serial_number='SN1', company='FLAG')
        self._auth(self.manager)
        response = self.client.post(URL, {
            'holder': self.holder.id, 'item_type': 'DEVICE', 'title': 'x', 'asset': foreign.id,
        }, format='json')
        self.assertEqual(response.status_code, 404)
        self.assertNotIn(b'SN1', response.content)
        item = self._item(self.holder, 'FDS')
        response = self.client.patch(f'{URL}{item.id}/', {'asset': foreign.id}, format='json')
        self.assertEqual(response.status_code, 404)
        item.refresh_from_db()
        self.assertIsNone(item.asset_id)

    def test_asset_from_same_company_allowed(self):
        own = Asset.objects.create(name='Laptop', serial_number='SN2', company='FDS')
        self._auth(self.manager)
        response = self.client.post(URL, {
            'holder': self.holder.id, 'item_type': 'DEVICE', 'title': 'x', 'asset': own.id,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['asset_summary'], {'name': 'Laptop', 'serial_number': 'SN2'})

    def test_non_integer_holder_filter_is_400(self):
        self._auth(self.manager)
        self.assertEqual(self.client.get(URL, {'holder': 'abc'}).status_code, 400)

    def test_filters(self):
        other = make_user('other', 'FDS')
        a = self._item(self.holder, 'FDS', 'a')
        b = self._item(other, 'FDS', 'b')
        HandoverItem.objects.filter(pk=b.pk).update(item_type='LINK', status='RETIRED')
        self._auth(self.manager)
        ids = lambda **q: {row['id'] for row in results(self.client.get(URL, q))}  # noqa: E731
        self.assertEqual(ids(holder=self.holder.id), {a.id})
        self.assertEqual(ids(item_type='LINK'), {b.id})
        self.assertEqual(ids(status='RETIRED'), {b.id})

    def test_patch_blanking_required_field_is_400(self):
        item = self._item(self.holder, 'FDS', phone_number='123')
        HandoverItem.objects.filter(pk=item.pk).update(item_type='PHONE')
        self._auth(self.manager)
        response = self.client.patch(f'{URL}{item.id}/', {'phone_number': ''}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('phone_number', response.json())

    def test_view_own_cannot_patch(self):
        user = make_user('own', 'FDS', ['handover:view_own'])
        item = self._item(user, 'FDS')
        self._auth(user)
        self.assertEqual(self.client.patch(f'{URL}{item.id}/', {'title': 'z'}, format='json').status_code, 403)

    def test_cross_company_patch_is_404(self):
        item = self._item(self.flag_holder, 'FLAG')
        self._auth(self.manager)
        self.assertEqual(self.client.patch(f'{URL}{item.id}/', {'title': 'z'}, format='json').status_code, 404)

    def test_patch_changing_holder_is_400(self):
        item = self._item(self.holder, 'FDS')
        other = make_user('other2', 'FDS')
        self._auth(self.manager)
        response = self.client.patch(f'{URL}{item.id}/', {'holder': other.id}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('holder', response.json())
