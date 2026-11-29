from django.urls import path

from . import views

app_name = 'devices'

urlpatterns = [
    path('', views.device_list, name='list'),
    path('<int:pk>/', views.device_detail, name='detail'),
    path('api/devices/scan/', views.scan, name='scan'),
    path('api/devices/<int:pk>/collect/', views.collect, name='collect'),
    path('api/packages/<int:package_id>/status/', views.package_status,
         name='package_status'),
]
