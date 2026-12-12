from django.urls import path
from . import views

from django_ratelimit.decorators import ratelimit

urlpatterns = [
    path("", views.ticket_home, name="ticket_home"),
    path("notifications/", views.notification_list, name="ticket_notifications"),
    path("notifications/read/", views.notification_mark_read, name="ticket_notification_read"),
    path("notifications/unread-count/", views.notification_unread_count, name="ticket_notification_unread_count"),
    path("create/", ratelimit(key='ip', method='GET', rate='1/m')(views.create_ticket), name="create_ticket"),
    path("<int:ticket_id>/", views.ticket_detail, name="ticket_detail"),  # detail view placeholder
    path("<int:ticket_id>/meta/", views.ticket_meta_details, name="ticket_meta"),  # meta view placeholder
    path("<int:ticket_id>/close/", views.close_ticket, name="ticket_close"),  # close ticket view
    path("<int:ticket_id>/resend/", views.rebuild_ticket_channel, name="resend_ticket_to_discord"),
    path('banned/', views.ticket_banned, name='ticket_banned'),
]
