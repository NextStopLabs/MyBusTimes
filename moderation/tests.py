from django.contrib.auth import get_user_model
from django.test import TestCase

from moderation import services as mod
from moderation.models import BanAppeal
from moderation.services import _handle_base, _similar_handles, find_alts


class HandleSimilarityTests(TestCase):
    def test_handle_base_strips_trailing_noise(self):
        self.assertEqual(_handle_base('Kai1'), 'kai')
        self.assertEqual(_handle_base('kai_02'), 'kai')
        self.assertEqual(_handle_base('Kai'), 'kai')

    def test_similar_handles(self):
        self.assertTrue(_similar_handles('Kai', 'kai1'))
        self.assertTrue(_similar_handles('kai', 'kia'))
        self.assertFalse(_similar_handles('kai', 'bob'))
        # Short handles collide too easily - bases must match.
        self.assertFalse(_similar_handles('ab', 'ac'))


class FindAltsTests(TestCase):
    def test_catches_simple_alt(self):
        """kai@kaicoding.cc / Kai vs kai1@kaicoding.cc / kai1."""
        User = get_user_model()
        kai = User.objects.create_user(
            username='Kai', email='kai@kaicoding.cc', password='x')
        kai1 = User.objects.create_user(
            username='kai1', email='kai1@kaicoding.cc', password='x')
        found = find_alts(kai)
        others = {u.pk for u, _, _, _ in found}
        self.assertIn(kai1.pk, others)
        types = {t for u, t, _, _ in found if u.pk == kai1.pk}
        self.assertTrue(types & {'username', 'email'})

    def test_no_false_positive_on_unrelated(self):
        User = get_user_model()
        alice = User.objects.create_user(
            username='alice', email='alice@example.com', password='x')
        bob = User.objects.create_user(
            username='robert', email='robert@other.org', password='x')
        self.assertEqual(find_alts(alice), [])
        self.assertNotIn(
            bob.pk, {u.pk for u, _, _, _ in find_alts(alice)})


class DecideAppealTests(TestCase):
    def _banned_user(self, username='banned1'):
        User = get_user_model()
        user = User.objects.create_user(
            username=username, email=f'{username}@example.com', password='x')
        ban = mod.ban_user(user, reason='test ban', source='manual')
        return user, ban

    def test_approve_lifts_ban(self):
        user, ban = self._banned_user()
        appeal = BanAppeal.objects.create(
            user=user, ban=ban, message='I am very sorry, it will not happen again.')
        ok, _ = mod.decide_appeal(appeal, 'approved', actor=None, note='ok')
        self.assertTrue(ok)
        appeal.refresh_from_db()
        self.assertEqual(appeal.status, BanAppeal.STATUS_APPROVED)
        self.assertFalse(mod.get_status(user_id=user.pk)['banned'])

    def test_deny_keeps_ban(self):
        user, ban = self._banned_user(username='banned2')
        appeal = BanAppeal.objects.create(
            user=user, ban=ban, message='Please unban me I promise I have reformed.')
        ok, _ = mod.decide_appeal(appeal, 'denied', actor=None, note='no')
        self.assertTrue(ok)
        appeal.refresh_from_db()
        self.assertEqual(appeal.status, BanAppeal.STATUS_DENIED)
        self.assertTrue(mod.get_status(user_id=user.pk)['banned'])

    def test_double_decide_rejected(self):
        user, ban = self._banned_user(username='banned3')
        appeal = BanAppeal.objects.create(
            user=user, ban=ban, message='Please unban me I promise I have reformed.')
        ok, _ = mod.decide_appeal(appeal, 'denied', actor=None, note='no')
        self.assertTrue(ok)
        ok, _ = mod.decide_appeal(appeal, 'approved', actor=None, note='change of mind')
        self.assertFalse(ok)
        appeal.refresh_from_db()
        self.assertEqual(appeal.status, BanAppeal.STATUS_DENIED)


class AppealReceiptEmailTests(TestCase):
    def test_receipt_email_to_user(self):
        from django.core import mail
        User = get_user_model()
        user = User.objects.create_user(
            username='appealer', email='appealer@example.com', password='x')
        appeal = BanAppeal.objects.create(
            user=user, message='I am very sorry, it will not happen again.',
            contact_email='appealer@example.com')
        with self.captureOnCommitCallbacks(execute=True):
            mod.notify_appeal_received(appeal)
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.to, ['appealer@example.com'])
        self.assertIn(f'#{appeal.pk}', sent.subject)
        self.assertIn('We have received your', sent.body)
        self.assertIn('/appeal/', sent.body)

    def test_receipt_email_to_anonymous(self):
        from django.core import mail
        appeal = BanAppeal.objects.create(
            user=None, message='I am very sorry, it will not happen again.',
            contact_email='anon@example.com', ip_address='203.0.113.7')
        with self.captureOnCommitCallbacks(execute=True):
            mod.notify_appeal_received(appeal)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['anon@example.com'])

    def test_no_email_without_address(self):
        from django.core import mail
        User = get_user_model()
        user = User.objects.create_user(username='noemail', password='x')
        user.email = ''
        user.save()
        appeal = BanAppeal.objects.create(
            user=user, message='I am very sorry, it will not happen again.')
        with self.captureOnCommitCallbacks(execute=True):
            mod.notify_appeal_received(appeal)
        self.assertEqual(len(mail.outbox), 0)


class AppealDecisionEmailTests(TestCase):
    def _banned_user(self, username):
        User = get_user_model()
        user = User.objects.create_user(
            username=username, email=f'{username}@example.com', password='x')
        ban = mod.ban_user(user, reason='test ban', source='manual')
        return user, ban

    def test_approve_sends_email(self):
        from django.core import mail
        user, ban = self._banned_user('decide1')
        appeal = BanAppeal.objects.create(
            user=user, ban=ban, message='I am very sorry, it will not happen again.',
            contact_email=user.email)
        with self.captureOnCommitCallbacks(execute=True):
            ok, _ = mod.decide_appeal(appeal, 'approved', actor=None, note='')
        self.assertTrue(ok)
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.to, [user.email])
        self.assertIn('approved', sent.subject.lower())
        self.assertIn('ban has been lifted', sent.body)

    def test_deny_sends_email_with_note(self):
        from django.core import mail
        user, ban = self._banned_user('decide2')
        appeal = BanAppeal.objects.create(
            user=user, ban=ban, message='Please unban me I promise I have reformed.',
            contact_email=user.email)
        with self.captureOnCommitCallbacks(execute=True):
            ok, _ = mod.decide_appeal(appeal, 'denied', actor=None, note='Not enough detail')
        self.assertTrue(ok)
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.to, [user.email])
        self.assertIn('keeping the ban', sent.body)
        self.assertIn('Not enough detail', sent.body)
        self.assertIn('/appeal/', sent.body)

    def test_deny_anonymous_sends_email(self):
        from django.core import mail
        appeal = BanAppeal.objects.create(
            user=None, message='Please unban me I promise I have reformed.',
            contact_email='anon2@example.com', ip_address='203.0.113.8')
        with self.captureOnCommitCallbacks(execute=True):
            ok, _ = mod.decide_appeal(appeal, 'denied', actor=None, note='')
        self.assertTrue(ok)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['anon2@example.com'])
