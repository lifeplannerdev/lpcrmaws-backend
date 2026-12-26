from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from credentials.models import Credential, CredentialUpdateRequest

User = get_user_model()


@override_settings(FERNET_KEY=Fernet.generate_key().decode())
class UpdateRequestTests(APITestCase):
    """An update request stays tied to the credential it was proposed for."""
    url = '/api/credential-requests/'

    def setUp(self):
        self.owner = self._user('owner')
        self.member = self._user('member')
        self.shared = self._credential('Shared')
        self.shared.shared_users.add(self.member)
        self.private = self._credential('Private')

    def _user(self, username):
        return User.objects.create_user(username=username, password='Password123!', company='LP')

    def _credential(self, title):
        credential = Credential(title=title, created_by=self.owner)
        credential.set_password(f'{title}-old')
        credential.save()
        return credential

    def _password(self, credential):
        return Credential.objects.get(pk=credential.pk).get_password()

    def _propose(self):
        self.client.force_authenticate(self.member)
        response = self.client.post(
            f'/api/credentials/{self.shared.pk}/propose_update/', {'proposed_password': 'new'}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return response.data['id']

    def test_request_cannot_be_pointed_at_another_credential(self):
        request_id = self._propose()
        body = {'credential': str(self.private.pk), 'proposed_password': 'evil'}
        self.client.patch(f'{self.url}{request_id}/', body, format='json')
        self.client.put(f'{self.url}{request_id}/', body, format='json')
        self.assertEqual(CredentialUpdateRequest.objects.get(pk=request_id).credential, self.shared)

        self.client.force_authenticate(self.owner)
        self.client.post(f'{self.url}{request_id}/approve/')
        self.assertEqual(self._password(self.private), 'Private-old')
        self.assertEqual(self._password(self.shared), 'new')

    def test_request_cannot_be_created_directly_for_a_credential_without_access(self):
        self.client.raise_request_exception = False
        self.client.force_authenticate(self.member)
        response = self.client.post(
            self.url, {'credential': str(self.private.pk), 'proposed_password': 'evil'}, format='json')
        self.assertEqual(response.status_code, 405)

    def test_website_flow_still_works(self):
        request_id = self._propose()
        self.client.force_authenticate(self.owner)
        listed = self.client.get(self.url).data
        rows = listed['results'] if isinstance(listed, dict) else listed
        self.assertEqual([str(r['id']) for r in rows], [str(request_id)])
        self.assertEqual(self.client.post(f'{self.url}{request_id}/reject/').status_code, 200)
        self.assertEqual(self._password(self.shared), 'Shared-old')
