from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from uuid import uuid4

from .models import (
    Member,
    ModelReservation,
    Organization,
    Profile,
    Project,
    Run,
    Task,
    Workspace,
)


class PrivateProfileTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create(username="owner@example.invalid")
        self.visitor = User.objects.create(username="visitor@example.invalid")
        for user in [self.owner, self.visitor]:
            Profile.objects.create(user=user)
        self.client.force_login(self.owner)
        self.path = f"/api/profile/{self.owner.pk}"

    def change(self, **data):
        return self.client.post(
            "/api/preferences", data, content_type="application/json"
        )

    def test_visibility_and_scoped_search(self):
        self.assertEqual(
            self.change(
                handle="Writer",
                displayName="Writer",
                codingInstructions="secret note",
                showcase=["Public demo"],
            ).status_code,
            200,
        )
        self.client.force_login(self.visitor)
        self.assertEqual(self.client.get(self.path).status_code, 404)
        self.assertEqual(
            self.client.get("/api/profile/0?q=writer").json()["matches"], []
        )
        self.assertEqual(self.change(handle="writer").status_code, 409)
        self.client.force_login(self.owner)
        self.assertEqual(self.change(public=True).status_code, 200)
        self.client.force_login(self.visitor)
        self.assertEqual(
            self.client.get(self.path).json(),
            dict(
                handle="writer",
                displayName="Writer",
                avatar=None,
                showcase=["Public demo"],
            ),
        )
        self.assertEqual(
            self.client.get("/api/profile/0?q=writer").json()["matches"],
            [{"id": self.owner.pk, "handle": "writer"}],
        )
        self.client.force_login(self.owner)
        self.change(public=False)
        self.client.force_login(self.visitor)
        self.assertEqual(self.client.get(self.path).status_code, 404)

    def test_invalid_payloads(self):
        for data in [
            {"public": "true"},
            {"public": True},
            {"handle": " / "},
            {"connections": {}},
            {"bindings": {"new": "Ctrl+T"}},
            {"bindings": {"new": "Ctrl+Alt+A", "other": "Ctrl+Alt+A"}},
            {"showcase": [{"project": 1}]},
            {"chatInstructions": "x" * 1501},
        ]:
            self.assertEqual(self.change(**data).status_code, 400)
        self.assertEqual(
            self.change(
                chatInstructions="Hello", bindings={"new": "Ctrl+Alt+Z"}
            ).json()["user"]["preferences"]["chatInstructions"],
            "Hello",
        )

    def test_activity_scoped_by_author_and_current_access(self):
        org = Organization.objects.create(owner=self.owner, name="Org")
        workspace = Workspace.objects.create(organization=org, name="Space")
        group = Member.objects.create(
            user=self.owner, workspace=workspace, role="owner"
        )
        project = Project.objects.create(workspace=workspace, name="Private")
        task = Task.objects.create(
            project=project, title="Sensitive title", author=self.owner
        )
        for user in (self.owner, self.visitor):
            Run.objects.create(
                task=task,
                author=user,
                key=uuid4(),
                usage=42,
                model="gemini",
                mode="ask",
                status="done",
            )
            ModelReservation.objects.create(
                user=user, key=uuid4(), model="gemini", day=timezone.now().date()
            )
        result = self.client.get("/api/activity").json()
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(sum(result["days"].values()), 42)
        self.assertEqual(result["reservations"][0]["count"], 1)
        group.delete()
        self.assertEqual(self.client.get("/api/activity").json()["events"], [])
        self.assertEqual(
            self.client.get("/api/activity?export=1").json()["history"], []
        )
        self.client.logout()
        self.assertEqual(self.client.get("/api/activity").status_code, 401)
