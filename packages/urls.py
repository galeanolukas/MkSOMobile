from django.urls import path

from . import views

app_name = 'packages'

urlpatterns = [
    path('packages/', views.package_list, name='list'),
    path('api/packages/<int:pk>/download/', views.package_download,
         name='download'),
]
