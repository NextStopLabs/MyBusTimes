from django.test import TestCase, Client
from django.contrib.auth import get_user_model

from main.models import MBTTeam, MBTAdminPermission
from admin_dash.permissions import ensure_staff_permissions, has_perm

User = get_user_model()


def make_user(username, perms=(), superuser=False):
    u = User.objects.create_user(username=username, password="pw123456")
    if superuser:
        u.is_superuser = True
        u.is_staff = True
        u.save()
        return u
    if perms:
        team = MBTTeam.objects.create(name=f"team-{username}")
        team.permissions.set(MBTAdminPermission.objects.filter(name__in=perms))
        u.mbt_team = team
        u.is_staff = True
        u.save()
    return u


class GranularPermTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ensure_staff_permissions()

    def test_catalogue_has_new_perms(self):
        for name in ("user_unban", "ip_view", "ip_ban", "ip_unban", "appeal_review", "role_manage"):
            self.assertTrue(MBTAdminPermission.objects.filter(name=name).exists(), name)

    def test_mod_cannot_unban_or_view_ip(self):
        ensure_staff_permissions()
        mod = make_user("mod1", perms=("admin_dash", "user_view", "user_ban", "ip_ban"))
        self.assertTrue(has_perm(mod, "user_ban"))
        self.assertFalse(has_perm(mod, "user_unban"))
        self.assertFalse(has_perm(mod, "ip_view"))
        self.assertFalse(has_perm(mod, "appeal_review"))

    def test_appeals_reserved_for_leadership(self):
        ensure_staff_permissions()
        mod = make_user("mod2", perms=("admin_dash", "user_view", "user_ban"))
        lead = make_user("lead1", perms=("admin_dash", "user_view", "appeal_review"))
        c = Client()
        c.force_login(mod)
        self.assertEqual(c.get("/admin/appeals/").status_code, 302)
        c.force_login(lead)
        self.assertEqual(c.get("/admin/appeals/").status_code, 200)

    def test_unban_split(self):
        ensure_staff_permissions()
        mod = make_user("mod3", perms=("admin_dash", "user_view", "user_ban"))
        target = User.objects.create_user(username="target1", password="pw123456")
        target.banned = True
        target.save()
        c = Client()
        c.force_login(mod)
        resp = c.post(f"/admin/user/{target.id}/actions/", {"action": "unban_user", "next_tab": "moderation"})
        self.assertEqual(resp.status_code, 302)
        target.refresh_from_db()
        self.assertTrue(target.banned, "mod without user_unban must not unban")

    def test_ip_hidden_without_view(self):
        ensure_staff_permissions()
        mod = make_user("mod4", perms=("admin_dash", "user_view"))
        target = User.objects.create_user(username="target2", password="pw123456")
        target.last_ip = "1.2.3.4"
        target.save()
        c = Client()
        c.force_login(mod)
        resp = c.get(f"/admin/user/{target.id}/actions/")
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "1.2.3.4")
        self.assertContains(resp, "Hidden")

    def test_roles_require_role_manage(self):
        ensure_staff_permissions()
        mod = make_user("mod5", perms=("admin_dash", "user_view"))
        c = Client()
        c.force_login(mod)
        self.assertEqual(c.get("/admin/roles/").status_code, 302)
        admin = make_user("admin1", superuser=True)
        c.force_login(admin)
        self.assertEqual(c.get("/admin/roles/").status_code, 200)

    def test_gdpr_buttons_gated_by_flags(self):
        ensure_staff_permissions()
        mod = make_user("mod6", perms=("admin_dash", "user_view", "user_ban"))
        target = User.objects.create_user(username="target3", password="pw123456")
        c = Client()
        c.force_login(mod)
        # No export/email flags: buttons hidden, endpoints forbidden.
        resp = c.get(f"/admin/user/{target.id}/actions/")
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Download user data")
        self.assertNotContains(resp, "Email user data")
        self.assertEqual(c.post(f"/admin/users/{target.id}/gdpr/download/").status_code, 403)
        self.assertEqual(c.post(f"/admin/users/{target.id}/gdpr/email/").status_code, 403)

    def test_gdpr_buttons_visible_with_flags(self):
        ensure_staff_permissions()
        lead = make_user(
            "lead2",
            perms=("admin_dash", "user_view", "user_data_export", "user_data_email"),
        )
        target = User.objects.create_user(username="target4", password="pw123456")
        c = Client()
        c.force_login(lead)
        resp = c.get(f"/admin/user/{target.id}/actions/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Download user data")
        self.assertContains(resp, "Email user data")
