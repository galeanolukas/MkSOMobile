from django.urls import path

from . import views

app_name = 'devices'

urlpatterns = [
    path('', views.device_list, name='list'),
    path('<int:pk>/', views.device_detail, name='detail'),
    path('api/devices/scan/', views.scan, name='scan'),
    path('api/devices/scan-status/', views.scan_status, name='scan_status'),
    path('api/devices/<int:pk>/reboot/<str:target>/', views.reboot_device,
         name='reboot'),
    path('api/devices/<int:pk>/verify-adb/', views.verify_adb,
         name='verify_adb'),
    path('api/devices/<int:pk>/import/', views.import_image,
         name='import_image'),
    path('api/devices/<int:pk>/build-recovery/', views.build_recovery_image,
         name='build_recovery'),
    path('api/devices/<int:pk>/probes/', views.run_probes,
         name='run_probes'),
    path('api/devices/<int:pk>/collect/', views.collect, name='collect'),
    path('api/devices/<int:pk>/delete/', views.device_delete, name='delete'),
    path('api/devices/<int:pk>/build-image/', views.build_adb_image,
         name='build_image'),
    path('api/devices/<int:pk>/pipeline/', views.pipeline,
         name='pipeline'),
    path('api/devices/<int:pk>/import-recovery/', views.import_recovery,
         name='import_recovery'),
    path('api/devices/<int:pk>/linux/deploy/', views.deploy_linux,
         name='deploy_linux'),
    path('api/devices/<int:pk>/linux/exec/', views.linux_exec,
         name='linux_exec'),
    path('api/devices/<int:pk>/boot-live/', views.boot_live,
         name='boot_live'),
    path('api/devices/<int:pk>/boot-live/<str:img_key>/', views.boot_live,
         name='boot_live_img'),
    path('api/devices/<int:pk>/flash/<str:artifact>/', views.flash_fastboot,
         name='flash'),
    path('api/devices/purge-offline/', views.devices_purge_offline,
         name='purge_offline'),
    path('api/packages/<int:package_id>/status/', views.package_status,
         name='package_status'),
]
