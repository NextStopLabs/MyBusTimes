from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.urls import reverse

from main.models import MBTTeam
from tickets.models import Notification, Ticket, TicketMessage, TicketType

User = get_user_model()


class StaffReplyNotificationTests(TestCase):
    def setUp(self):
        self.team = MBTTeam.objects.create(name="Support")
        self.owner = User.objects.create_user(
            username="owner", password="pass12345", email="owner@example.com"
        )
        self.staff = User.objects.create_user(
            username="staff", password="pass12345", email="staff@example.com",
            mbt_team=self.team,
        )
        self.ticket_type = TicketType.objects.create(type_name="Help", team=self.team)
        self.ticket = Ticket.objects.create(
            ticket_type=self.ticket_type,
            user=self.owner,
            assigned_team=self.team,
        )
        TicketMessage.objects.create(
            ticket=self.ticket, sender=self.owner, content="initial message"
        )

    def _post_as(self, user, content="Hello from staff"):
        self.client.force_login(user)
        # force_login emits user_logged_in, which triggers the app's login
        # email signal - clear it so outbox only holds ticket emails.
        mail.outbox.clear()
        return self.client.post(
            reverse("ticket_messages_api", args=[self.ticket.id]),
            {"content": content},
        )

    def test_staff_reply_creates_notification_and_email(self):
        with self.settings(DISABLE_JESS=True), self.captureOnCommitCallbacks(execute=True):
            response = self._post_as(self.staff)
        self.assertEqual(response.status_code, 200)
        notification = Notification.objects.filter(user=self.owner).first()
        self.assertIsNotNone(notification)
        self.assertIn(str(self.ticket.id), notification.message)
        self.assertIn(str(self.ticket.id), notification.url)
        self.assertFalse(notification.is_read)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.owner.email, mail.outbox[0].to)
        self.assertIn(str(self.ticket.id), mail.outbox[0].subject)

    def test_owner_reply_does_not_notify(self):
        with self.settings(DISABLE_JESS=True), self.captureOnCommitCallbacks(execute=True):
            response = self._post_as(self.owner, content="my own follow-up")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Notification.objects.filter(user=self.owner).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_email_ticket_notifies_sender_email(self):
        self.ticket.user = None
        self.ticket.sender_email = "guest@example.com"
        self.ticket.save()
        from tickets.notifications import is_staff_reply, notify_staff_reply

        self.assertTrue(is_staff_reply(self.ticket, sender=self.staff))
        with self.captureOnCommitCallbacks(execute=True):
            notify_staff_reply(self.ticket, sender_display_name="staff", content="hi there")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("guest@example.com", mail.outbox[0].to)
        # No registered owner => no in-site notification.
        self.assertFalse(Notification.objects.exists())

    def test_viewing_ticket_marks_notifications_read(self):
        Notification.objects.create(
            user=self.owner,
            message="staff replied",
            url=f"https://www.mybustimes.cc/tickets/{self.ticket.id}/",
        )
        self.client.force_login(self.owner)
        mail.outbox.clear()
        response = self.client.get(reverse("ticket_detail", args=[self.ticket.id]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Notification.objects.filter(user=self.owner, is_read=False).exists()
        )

    def test_notification_list_and_mark_read(self):
        Notification.objects.create(
            user=self.owner, message="reply", url="https://www.mybustimes.cc/tickets/1/"
        )
        self.client.force_login(self.owner)
        mail.outbox.clear()
        response = self.client.get(reverse("ticket_notifications"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "reply")

        response = self.client.post(reverse("ticket_notification_read"))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            Notification.objects.filter(user=self.owner, is_read=False).exists()
        )

        response = self.client.get(reverse("ticket_notification_unread_count"))
        self.assertEqual(response.json(), {"unread": 0})
