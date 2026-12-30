from django.contrib.auth.models import User
from django.test import TestCase

from .api import make_workspace
from .models import Member, Organization, Profile, Project, Source


class FileFlagsTests(TestCase):
    def setUp(self):
        owner = User.objects.create(username="owner")
        Profile.objects.create(user=owner)
        org = Organization.objects.create(owner=owner, name="Org")
        self.workspace = make_workspace(owner, org, "Main")
        project = Project.objects.create(name="A", workspace=self.workspace)
        self.source = Source.objects.create(
            project=project, path="src/file.py", content="x=1", imported=True
        )
        self.route = f"/api/projects/{project.pk}/flags"
        self.client.force_login(owner)

    def call(self, status=200, **payload):
        response = self.client.post(
            self.route, payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, status, response.content)
        return response.json().get("flags")

    def test_pin_archive_and_restore_keep_file_and_version(self):
        path = self.source.path
        self.call(op="pinned", path=path)
        self.call(op="archived", path=path)
        self.assertEqual(self.call()[path], {"pinned": True, "archived": True})
        self.call(op="archived", path=path)
        self.call(op="pinned", path=path)
        self.assertEqual(self.call()[path], {"pinned": False, "archived": False})
        self.source.refresh_from_db()
        self.assertEqual(self.source.content, "x=1")
        self.assertEqual(self.source.version, 1)
        self.assertTrue(self.source.imported)

    def test_membership_and_personal_scope(self):
        path = self.source.path
        self.call(op="pinned", path=path)
        user = User.objects.create(username="other")
        Profile.objects.create(user=user)
        self.client.force_login(user)
        self.call(404)
        member = Member.objects.create(
            workspace=self.workspace, user=user, role="viewer"
        )
        self.assertEqual(self.call()[path], {})
        self.call(403, op="archived", path=path)
        member.role = "developer"
        member.save()
        self.assertEqual(self.call(op="archived", path=path)[path], {"archived": True})

    def test_invalid_actions_and_paths(self):
        self.call(400, op="delete", path=self.source.path)
        self.call(404, op="pinned", path="missing.py")
        self.assertEqual(self.call()[self.source.path], {})
