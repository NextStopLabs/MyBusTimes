from django.urls import path

from . import views

urlpatterns = [
    path('', views.appeal_page, name='ban-appeal'),
    path('manage/', views.appeal_queue, name='ban-appeal-queue'),
    path('manage/<int:pk>/', views.appeal_decide, name='ban-appeal-decide'),
]
