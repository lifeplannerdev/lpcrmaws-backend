from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from trainers.models import ProcessingStudent, ProcessingStudentDocument

User = get_user_model()


class ProcessingStudentDocumentReadTests(APITestCase):
    def setUp(self):
        self.owner = self._user('owner', ['processing_students:read_own'])
        self.student = ProcessingStudent.objects.create(
            name='Student', mobile_number='9876543210', assigned_to=self.owner)
        # No file: listing must not need S3.
        ProcessingStudentDocument.objects.create(student=self.student, title='Passport')
        self.url = f'/api/processing-students/{self.student.pk}/documents/'

    def _user(self, username, permissions=None, **extra):
        return User.objects.create_user(
            username=username, password='Password123!', company='LP', permissions=permissions or [], **extra)

    def _get(self, user):
        self.client.force_authenticate(user)
        return self.client.get(self.url)

    def test_user_without_student_read_permission_is_refused(self):
        self.assertEqual(self._get(self._user('nobody')).status_code, 403)

    def test_refusal_does_not_reveal_which_students_exist(self):
        self.client.force_authenticate(self._user('nobody'))
        self.assertEqual(self.client.get('/api/processing-students/999999/documents/').status_code, 403)

    def test_read_own_is_refused_for_someone_elses_student(self):
        response = self._get(self._user('other', ['processing_students:read_own']))
        self.assertEqual(response.status_code, 403)

    def test_read_own_can_list_documents_of_assigned_student(self):
        response = self._get(self.owner)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([d['title'] for d in response.data], ['Passport'])

    def test_read_any_can_list_documents(self):
        response = self._get(self._user('reader', ['processing_students:read_any']))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([d['title'] for d in response.data], ['Passport'])
