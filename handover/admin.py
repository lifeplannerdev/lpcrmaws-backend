from django.contrib import admin

from .models import HandoverAuditLog, HandoverCase, HandoverCaseItem, HandoverItem

admin.site.register(HandoverItem)
admin.site.register(HandoverCase)
admin.site.register(HandoverCaseItem)
admin.site.register(HandoverAuditLog)
