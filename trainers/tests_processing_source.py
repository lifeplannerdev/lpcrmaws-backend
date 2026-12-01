from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import Role
from trainers.models import ProcessingStudent
from trainers.serializers import ProcessingStudentSerializer

User = get_user_model()


class ProcessingStudentSourceTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.op_role = Role.objects.create(name='OPERATION')
        self.md_role = Role.objects.create(name='managing_director')

        self.op_user = User.objects.create_user(
            username='navya_ops',
            password='password123',
            first_name='Navya',
            last_name='Rajgopal',
            company='LP',
        )
        self.op_user.db_roles.add(self.op_role)

        # Managing director with lowercase role and different company to verify cross-company visibility
        self.sujin_user = User.objects.create_user(
            username='sujin',
            password='password123',
            first_name='Sujin C.',
            last_name='Cherian',
            company='FLAG',
        )
        self.sujin_user.db_roles.add(self.md_role)

    def test_source_filter_includes_managing_director_and_splits_sujin(self):
        self.client.force_authenticate(user=self.op_user)
        response = self.client.get('/api/employees/?source_filter=true')
        self.assertEqual(response.status_code, 200)

        items = response.data
        sujin_items = [item for item in items if item['id'] == self.sujin_user.id]
        self.assertEqual(len(sujin_items), 2)
        self.assertEqual(
            sujin_items,
            [
                {
                    'id': self.sujin_user.id,
                    'name': 'Sujin C. Cherian Referral',
                    'role': 'managing_director',
                    'source_type': 'referral',
                    'option_key': f'{self.sujin_user.id}:referral',
                },
                {
                    'id': self.sujin_user.id,
                    'name': 'Sujin C. Cherian Admission',
                    'role': 'managing_director',
                    'source_type': 'admission',
                    'option_key': f'{self.sujin_user.id}:admission',
                },
            ],
        )

        navya_items = [item for item in items if item['id'] == self.op_user.id]
        self.assertEqual(len(navya_items), 1)
        self.assertEqual(navya_items[0]['name'], 'Navya Rajgopal')
        self.assertIsNone(navya_items[0]['source_type'])
        self.assertEqual(navya_items[0]['option_key'], str(self.op_user.id))

    def test_processing_student_serializer_persists_and_formats_source_type(self):
        student = ProcessingStudent.objects.create(
            name='Aleena Thadause',
            mobile_number='9876543210',
            source=self.sujin_user,
            source_type='referral',
        )
        data = ProcessingStudentSerializer(student).data
        self.assertEqual(data['source'], self.sujin_user.id)
        self.assertEqual(data['source_type'], 'referral')
        self.assertEqual(data['source_name'], 'Sujin C. Cherian Referral')

        student.source_type = 'admission'
        student.save()
        data = ProcessingStudentSerializer(student).data
        self.assertEqual(data['source'], self.sujin_user.id)
        self.assertEqual(data['source_type'], 'admission')
        self.assertEqual(data['source_name'], 'Sujin C. Cherian Admission')
