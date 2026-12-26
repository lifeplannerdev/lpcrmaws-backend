"""The daily report rules. The server decides; the website and the app only follow."""
import json
import re

from django.conf import settings

from accounts.services import PermissionService

LEAD_BLOCK = '[Daily Leads Snapshot]'
# JSON never holds a bare line break, so this cannot match inside the lead list.
AFTER_LEADS = re.compile(r'\r?\n\[Evening Report\]\r?\n?')

FILL_MESSAGE = 'Fill in the evening report before sending.'
CLOSED_MESSAGE = 'This report can no longer be edited.'


def has_evening(text):
    """Whether someone wrote an evening report; an attached lead list alone does not count."""
    text = (text or '').strip()
    if text.startswith(LEAD_BLOCK):
        marker = AFTER_LEADS.search(text)
        return bool(marker and text[marker.end():].strip())
    if text.startswith('['):  # old reports may be a bare lead list
        try:
            if isinstance(json.loads(text), list):
                return False
        except ValueError:
            pass
    return bool(text)


def report_counts(report):
    """The evening half of the percentage. Reports from before the rule keep what they had."""
    if report.report_date >= settings.EVENING_RULE_FROM:
        return has_evening(report.report_text)
    return bool(report.report_text)


def is_lead_user(user):
    permissions = PermissionService.get_user_permissions(user)
    if not ('*' in permissions.get('*', []) or permissions.get('leads')):
        return False
    roles = [name.upper().strip() for name in user.db_roles.values_list('name', flat=True)]
    return not any('DOCUMENTATION' in role or 'OPERATION' in role or role == 'OPS' for role in roles)


def editable_halves(report, today):
    """(evening report, next day agenda): open on the report's own day, or when rejected."""
    def is_open(status):
        return status != 'approved' and (report.report_date == today or status == 'rejected')
    return is_open(report.report_status), is_open(report.agenda_status)


def differs(new, old):
    """Browsers send Windows line ends, so those are not a change."""
    def tidy(value):
        return (value or '').replace('\r\n', '\n').strip()
    return tidy(new) != tidy(old)
