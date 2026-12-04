"""
URL configuration for lpcrm project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path,include
from django.contrib.auth.decorators import user_passes_test
from django.conf.urls.static import static
from django.conf import settings


urlpatterns = [
    
    path('admin/', admin.site.urls),
    path('api/',include('accounts.urls')),
    path('api/', include('leads.urls')),
    path('api/', include('trainers.urls')),
    path('api/', include('fees.urls')),
    path('api/', include('tasks.urls')),
    path('api/', include('hr.urls')),
    path('api/', include('reports.urls')),
    path('api/',include('chats.urls')),
    path('api/',include('telephony.urls')),
    path('api/fees/', include('fees.urls')),
    path('api/', include('programs.urls')),
    path('api/', include('notifications.urls')),
    path('api/', include('credentials.urls')),
    path('api/feeds/', include('feeds.urls')),
    path('api/handover/', include('handover.urls')),
    path('api/students/', include('students.urls')),
    path('api/fds/', include('fds.urls')),
    path('api/mail/', include('mailcenter.urls')),
    path('api/reminders/', include('reminders.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL,
                        document_root=settings.STATIC_ROOT)
    urlpatterns += static(settings.MEDIA_URL,
                        document_root=settings.MEDIA_ROOT)
