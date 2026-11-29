from django.contrib import admin

from .models import DevicePackage


@admin.register(DevicePackage)
class DevicePackageAdmin(admin.ModelAdmin):
    list_display = ('id', 'device', 'status', 'created_at', 'path')
    list_filter = ('status',)
    readonly_fields = ('log',)
