from django.test import TestCase
from django.test import RequestFactory
import json

from words.admin import BannedWordAdminForm
from words.models import bannedWord
from words.models import whitelistedWord
from words.utils import banned_words_in_text
from words.views import check_string_view


class BannedWordScopeTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def post_check_string(self, query, scope=None):
        data = {'query': query}
        if scope:
            data['scope'] = scope
        request = self.factory.post('/api/check-string/', data)
        response = check_string_view(request)
        return json.loads(response.content)

    def test_check_string_uses_requested_scope(self):
        bannedWord.objects.create(
            word='blockedoperator',
            ban_search=False,
            ban_operator_name=True,
            ban_group_name=False,
            ban_username=False,
        )

        search_result = self.post_check_string('blockedoperator', 'search')
        operator_result = self.post_check_string('blockedoperator', 'operator_name')

        self.assertEqual(search_result['results'][0]['status'], 'ok')
        self.assertEqual(operator_result['results'][0]['status'], 'banned')

    def test_check_string_defaults_to_search_scope(self):
        bannedWord.objects.create(
            word='blockedsearch',
            ban_search=True,
            ban_operator_name=False,
            ban_group_name=False,
            ban_username=False,
        )

        result = self.post_check_string('blockedsearch')

        self.assertEqual(result['scope'], bannedWord.SEARCH_SCOPE)
        self.assertEqual(result['results'][0]['status'], 'banned')

    def test_admin_select_all_enables_every_scope(self):
        form = BannedWordAdminForm(data={
            'word': 'blockedall',
            'insta_ban': '',
            'ban_all': 'on',
            'ban_search': '',
            'ban_operator_name': '',
            'ban_group_name': '',
            'ban_username': '',
        })

        self.assertTrue(form.is_valid())
        word = form.save()

        self.assertTrue(word.ban_search)
        self.assertTrue(word.ban_operator_name)
        self.assertTrue(word.ban_group_name)
        self.assertTrue(word.ban_username)

    def test_banned_words_in_text_respects_scope(self):
        bannedWord.objects.create(
            word='blockedname',
            ban_search=False,
            ban_operator_name=True,
            ban_group_name=False,
            ban_username=False,
        )

        self.assertEqual(
            banned_words_in_text('BlockedName Buses', bannedWord.OPERATOR_NAME_SCOPE),
            ['blockedname'],
        )
        self.assertEqual(
            banned_words_in_text('BlockedName Buses', bannedWord.GROUP_NAME_SCOPE),
            [],
        )

    def test_banned_words_in_text_respects_whitelist(self):
        bannedWord.objects.create(word='allowedword', ban_operator_name=True)
        whitelistedWord.objects.create(word='allowedword')

        self.assertEqual(
            banned_words_in_text('allowedword Buses', bannedWord.OPERATOR_NAME_SCOPE),
            [],
        )

    def test_zero_points_is_block_only_no_warning(self):
        from django.contrib.auth import get_user_model
        from moderation import services as mod
        User = get_user_model()
        user = User.objects.create_user(username='blockonly1', email='b1@example.com', password='x')
        bannedWord.objects.create(word='blockme', warning_points=0, ban_search=True)
        rules = mod.get_word_rules()
        self.assertEqual(rules['blockme']['points'], 0)
        warning, triggered = mod.record_word_hit(user, 'blockme', scope='search', request=None, matched_text='blockme')
        self.assertIsNone(warning)
        self.assertIsNone(triggered)
        self.assertEqual(mod.active_warning_points(user), 0)

    def test_normal_points_still_warn(self):
        from django.contrib.auth import get_user_model
        from moderation import services as mod
        User = get_user_model()
        user = User.objects.create_user(username='warn1', email='w1@example.com', password='x')
        bannedWord.objects.create(word='badword1', warning_points=1, ban_search=True)
        warning, _ = mod.record_word_hit(user, 'badword1', scope='search', request=None, matched_text='badword1')
        self.assertIsNotNone(warning)
        self.assertEqual(mod.active_warning_points(user), 1)

    def test_dry_run_creates_no_warning(self):
        from django.contrib.auth import get_user_model
        from moderation import services as mod
        User = get_user_model()
        user = User.objects.create_user(username='dryrun1', email='d1@example.com', password='x')
        bannedWord.objects.create(word='drybad', warning_points=2, ban_search=True)
        data = {'query': 'drybad hello', 'scope': 'search', 'dry_run': '1'}
        request = self.factory.post('/api/check-string/', data)
        request.user = user
        response = check_string_view(request)
        payload = json.loads(response.content)
        self.assertTrue(payload['dry_run'])
        self.assertEqual(payload['warnings_added'], 0)
        self.assertEqual(mod.active_warning_points(user), 0)

    def test_enforce_warns_on_submit_but_not_for_zero_points(self):
        from django.contrib.auth import get_user_model
        from moderation import services as mod
        from words.utils import enforce_banned_words
        User = get_user_model()
        user = User.objects.create_user(username='enforce1', email='e1@example.com', password='x')
        bannedWord.objects.create(word='blockme2', warning_points=0, ban_search=True)
        bannedWord.objects.create(word='badword2', warning_points=1, ban_search=True)
        blocked, added, _ = enforce_banned_words(user, 'hello blockme2', 'search', request=None)
        self.assertEqual(blocked, ['blockme2'])
        self.assertEqual(added, 0)
        self.assertEqual(mod.active_warning_points(user), 0)
        blocked, added, _ = enforce_banned_words(user, 'hello badword2', 'search', request=None)
        self.assertEqual(blocked, ['badword2'])
        self.assertEqual(added, 1)
        self.assertEqual(mod.active_warning_points(user), 1)
