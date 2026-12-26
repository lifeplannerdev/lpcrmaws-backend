import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import Task


class CompleteByEmployeeTests(TestCase):
    """An employee marking a task complete must succeed and alert the managing director."""

    def test_complete_succeeds_and_alerts_the_md(self):
        User = get_user_model()
        md = User.objects.create_user(username='boss', password='x', is_superuser=True)
        employee = User.objects.create_user(username='emp', password='x')
        task = Task.objects.create(title='t', description='d', assigned_to=employee,
                                   assigned_by=md, deadline=datetime.date.today())
        client = APIClient()
        client.force_authenticate(employee)
        with mock.patch('utils.pusher.save_notification.delay') as alert, \
                mock.patch('utils.pusher.trigger_pusher.delay'):
            response = client.post(f'/api/tasks/{task.pk}/status/',
                                   {'status': 'COMPLETED', 'notes': 'finished the work'}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([c.kwargs['user_id'] for c in alert.call_args_list], [md.id])
