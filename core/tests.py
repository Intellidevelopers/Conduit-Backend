from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .models import Contact, Member, Project, Run, Source, Workspace
from .worker import process_one


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class WorkspaceTests(TestCase):
    def post(self, route, status=200, **body):
        response = self.client.post(
            "/api/" + route, body, content_type="application/json"
        )
        self.assertEqual(response.status_code, status, response.content[:300])
        return response.json()

    def setUp(self):
        self.auth = dict(email="owner@example.invalid", password=uuid4().hex)
        self.post("signup", name="Owner", **self.auth)
        self.setup = dict(
            role="backend", usecase="solo", source="GitHub", mode="ask", project="Test"
        )
        self.post("setup", **self.setup)
        self.project = Project.objects.get()
        self.base = f"projects/{self.project.id}/"
        self.team = f"workspaces/{self.project.workspace_id}/team"
        self.job = dict(
            prompt="Format JSON", model="local:tools", mode="ask", key=str(uuid4())
        )

    def test_health(self):
        from .models import WorkerHeartbeat

        self.assertFalse(self.client.get("/api/health").json()["worker"])
        WorkerHeartbeat.objects.create(pk=1)
        self.assertTrue(self.client.get("/api/health").json()["worker"])

    def test_partial_account_update_rolls_back(self):
        self.post("account", 400, name="Wrong", preferences={"mode": "invalid"})
        self.assertEqual(User.objects.get().first_name, "Owner")

    def test_session(self):
        self.post("setup", **self.setup)
        self.assertEqual(Workspace.objects.count(), 1)
        self.post("logout")
        self.assertEqual(self.client.get("/api/state").status_code, 401)
        self.post("login", 401, email=self.auth["email"], password="wrong")
        self.assertTrue(self.post("login", **self.auth)["user"]["onboarded"])

    def test_csrf(self):
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(
            client.post(
                "/api/login", self.auth, content_type="application/json"
            ).status_code,
            403,
        )
        csrf = client.get("/api/session").json()["csrf"]
        self.assertEqual(
            client.post(
                "/api/login",
                self.auth,
                content_type="application/json",
                HTTP_X_CSRFTOKEN=csrf,
            ).status_code,
            200,
        )

    def test_reset(self):
        self.post("recovery", email=self.auth["email"])
        code = mail.outbox[0].body.split("#reset=")[1]
        self.post("reset", code=code, password=uuid4().hex)
        self.post("reset", 400, code=code, password=uuid4().hex)
        self.assertEqual(self.client.get("/api/state").status_code, 401)

    def test_contact(self):
        self.post("contact", 400, Email="bad")
        self.post("contact", Name="Owner", Email=self.auth["email"], Message="Hi")
        self.assertEqual(Contact.objects.get().details["Message"], "Hi")

    def test_roles_and_invitations(self):
        addr = "guest@example.invalid"
        self.post(self.team, op="invite", role="viewer", email=addr)
        token = mail.outbox[0].body.split("#invite=")[1]
        self.post("join", 404, token=token)
        self.client.force_login(User.objects.create_user(username=addr, email=addr))
        self.assertEqual(
            self.client.get("/api/" + self.base + "files").status_code, 404
        )
        self.post("join", token=token)
        self.post("join", 404, token=token)
        self.assertEqual(
            self.client.get("/api/" + self.base + "files").status_code, 200
        )
        self.post(self.base + "save", 403, path="test.py")
        self.post(self.team, 403, op="rename", name="no")
        self.post(self.base + "submit", 403, **self.job)

    def test_safe_paths(self):
        for path in (
            "../escape",
            ".env.production",
            "key.pem",
            "a/.git/config",
            "/absolute",
        ):
            self.post(self.base + "save", 400, path=path)
        self.assertFalse(Source.objects.exists())

    def submit(self, **opts):
        return self.post(self.base + "submit", **(self.job | opts))["id"]

    def change(self, op, status=200):
        r = Run.objects.get()
        self.post(f"tasks/{r.task_id}/change", status, op=op, run=r.id)

    def test_review_once(self):
        self.post(
            self.base + "save",
            path="data.json",
            content='{"a":"a \\"b","x":1.00000000000000001}',
        )
        self.assertEqual(self.submit(), self.submit())
        self.assertTrue(process_one())
        self.assertFalse(process_one())
        self.assertEqual(Run.objects.get().status, "review")
        self.change("approve")
        self.change("approve", 409)
        self.assertEqual(
            Source.objects.get().content,
            '{\n  "a": "a \\"b",\n  "x": 1.00000000000000001\n}\n',
        )

    def test_atomic_conflict(self):
        for path in ("a.json", "b.json"):
            self.post(self.base + "save", path=path, content="[]")
        self.submit()
        process_one()
        self.post(self.base + "save", path="b.json", version=1, content="{}")
        self.post(self.base + "save", 409, path="b.json", version=1, content="lost")
        self.change("approve", 409)
        self.assertEqual(Source.objects.get(path="a.json").version, 1)
        self.assertEqual(Source.objects.get(path="b.json").content, "{}")
        self.change("reject")

    def test_auto(self):
        self.post(self.base + "save", path="a.json", content="[1]")
        self.submit(mode="autonomous")
        process_one()
        self.assertEqual(Run.objects.get().status, "applied")
        self.assertEqual(Source.objects.get().version, 2)

    def test_plan(self):
        self.post(self.base + "save", path="a.json", content="[1]")
        self.submit(mode="plan")
        process_one()
        self.assertEqual(Run.objects.get().status, "completed")
        self.assertEqual(Source.objects.get().version, 1)

    def test_cancel(self):
        self.submit()
        self.change("cancel")
        self.assertFalse(process_one())

    def test_stale(self):
        self.submit()
        Run.objects.update(
            status="running", started=timezone.now() - timedelta(minutes=6)
        )
        process_one()
        self.assertEqual(Run.objects.get().status, "failed")

    def test_syntax(self):
        self.post(self.base + "save", path="bad.py", content="def bad(")
        self.submit(prompt="Check Python and JSON syntax")
        process_one()
        self.assertIn("bad.py", Run.objects.get().reply)

    def test_revocation(self):
        self.submit()
        Member.objects.update(role="viewer")
        process_one()
        self.assertEqual(Run.objects.get().status, "failed")

    def test_unavailable_model(self):
        self.post(self.base + "submit", 503, **(self.job | {"model": "unknown"}))

    @patch("core.worker.generate", side_effect=TimeoutError("private"))
    def test_failure(self, generate):
        self.submit()
        process_one()
        run = Run.objects.get()
        self.assertEqual(run.status, "failed")
        self.assertNotIn("private", run.error)

    def test_cancel_during_generation(self):
        self.submit(mode="autonomous")

        def provider(run, sources):
            self.change("cancel")
            return {
                "reply": "Proposed",
                "files": [{"path": "new.py", "content": "x=1"}],
            }, 10

        with patch("core.worker.generate", side_effect=provider):
            process_one()
        self.assertEqual(Run.objects.get().status, "cancelled")
        self.assertFalse(Source.objects.exists())

    def test_personal_key(self):
        key = uuid4().hex
        self.post("connections", provider="openai", key=key, model="custom")
        result = self.client.get("/api/state")
        self.assertIn("mine:openai:custom", result.json()["models"])
        self.assertNotIn(key, result.content.decode())
        self.assertNotIn(key, str(User.objects.get().profile.connections))
        self.post("connections", provider="openai", remove=True)
        self.assertNotIn(
            "mine:openai:custom", self.client.get("/api/state").json()["models"]
        )

    def test_python_terminal(self):
        from .terminal import execute

        code, out = execute(
            "python -m unittest discover",
            {
                "test_total.py": "import unittest\nclass Totals(unittest.TestCase):\n def test_total(self): self.assertEqual(sum([3,4]),7)"
            },
        )
        self.assertEqual(code, 0, out)
        self.assertIn("Ran 1 test", out)
        self.post(
            self.base + "save",
            path="main.py",
            content="import os\nprint(7*6,os.getenv('CONDUIT_SECRET'))",
        )
        self.submit(terminal=True, prompt="python main.py")
        process_one()
        self.assertIn("42 None", Run.objects.get().reply)
        code, out = execute("python blocked.py", {"blocked.py": "open('/.env').read()"})
        self.assertNotEqual(code, 0)

    @override_settings(MODELS={"agent": ("openai", "test")})
    @patch("core.worker.generate")
    def test_repair(self, generate):
        generate.side_effect = [
            ({"reply": "edit", "files": [{"path": "a.py", "content": b}]}, 4)
            for b in ("x=", "x=42")
        ]
        self.submit(model="agent", mode="autonomous")
        process_one()
        run = Run.objects.get()
        self.assertEqual(run.usage, 8)
        self.assertEqual(run.status, "applied")
        self.assertEqual(Source.objects.get().content, "x=42")

    @patch("core.repository.GitHub.call")
    def test_link_project(self, call):
        call.side_effect = [
            {"login": "dev"},
            {"default_branch": "main", "id": 5},
            {"sha": "base", "commit": {"tree": {"sha": "a"}}},
        ]
        self.post("connections", provider="github", key="unit-test")
        self.post(self.base + "link", repo="org/repo")
        self.post(self.base + "link", 409, repo="org/new")
        self.project.refresh_from_db()
        self.assertEqual(self.project.upstream["sha"], "base")

    @patch("core.repository.GitHub.call")
    def test_private_draft(self, call):
        from .repository import publish_one

        self.project.repo = "org/repo"
        self.project.save()
        call.return_value = {"login": "developer"}
        self.post("connections", provider="github", key="test-token")
        head = [
            {"default_branch": "main", "id": 1},
            {"sha": "commit", "commit": {"tree": {"sha": "tree"}}},
        ]
        call.side_effect = [
            *head,
            {"type": "file", "size": 2, "encoding": "base64", "content": "W10="},
        ]
        self.post(self.base + "save", github=True, path="a.json")
        self.submit(publish=True)
        process_one()
        self.assertFalse(publish_one())
        self.change("approve")
        call.side_effect = [
            [],
            *head,
            {"tree": [{"path": "a.json", "mode": "100644"}]},
            {"sha": "new"},
            [],
            {"sha": "tip"},
            {},
            {"html_url": "https://github.com/org/repo/pull/1"},
        ]
        self.assertTrue(publish_one())
        self.assertEqual(Run.objects.get().publication["status"], "opened")
        self.assertTrue(call.call_args.args[1]["draft"])
        self.assertFalse(publish_one())
