from celery import shared_task
from django.utils import timezone
from datetime import timedelta
from notifications.models import Notification
from accounts.models import User
from accounts.permissions import has_dynamic_permission
from fees.models import FeeInstallment

@shared_task
def send_daily_fee_reminders():
    # Remind 3 days before due date
    target_date = timezone.localdate() + timedelta(days=3)
    
    installments = FeeInstallment.objects.filter(
        status__in=['PENDING', 'PARTIAL'],
        due_date=target_date
    ).select_related('account__student', 'account')

    count = 0
    finance = {}   # company -> people who manage fees there
    due = {}       # person -> their messages
    for installment in installments:
        company = installment.account.company
        if company not in finance:
            finance[company] = [
                user for user in User.objects.filter(is_active=True, company=company)
                if has_dynamic_permission(user, 'fees:manage')
            ]
        message = (f"Reminder: Fee installment of {installment.balance_amount} for "
                   f"{installment.account.student.name} is due on {installment.due_date}.")
        for user in finance[company]:
            due.setdefault(user, []).append(message)
        count += 1

    # One alert each, so a busy day does not ring a phone once per installment.
    for user, messages in due.items():
        message = messages[0] if len(messages) == 1 else f"{len(messages)} fee installments are due on {target_date}."
        Notification.objects.create(user=user, type='fee', message=message, by='System')

    return f"Sent reminders for {count} upcoming installments."

@shared_task
def update_overdue_fees():
    today = timezone.localdate()
    
    # An installment is overdue if due_date is strictly in the past
    # and status is PENDING or PARTIAL
    installments = FeeInstallment.objects.filter(
        status__in=['PENDING', 'PARTIAL'],
        due_date__lt=today
    )
    
    count = 0
    accounts_to_recalc = set()
    for installment in installments:
        installment.status = 'OVERDUE'
        installment.save(update_fields=['status', 'updated_at'])
        accounts_to_recalc.add(installment.account)
        count += 1
        
    # Recalculate fee accounts to update their overdue_amount and status
    for account in accounts_to_recalc:
        account.recalculate()
        
    return f"Marked {count} installments as overdue."
