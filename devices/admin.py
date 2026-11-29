from django.contrib import admin

from .models import Device


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    list_display = ('serial', 'platform', 'model', 'codename', 'state', 'last_seen')
    list_filter = ('platform', 'state')
    search_fields = ('serial', 'model', 'codename')
