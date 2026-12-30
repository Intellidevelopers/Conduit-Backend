import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import requests
from django.contrib.auth.models import User
from django.db import connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from .api import Problem, make_workspace
from .included import allowances
from .models import (
    Member,
    ModelReservation,
    Organization,
    Profile,
    Project,
    Run,
    Source,
    Task,
)
from .worker import process_one
from .workspaces import enqueue

CONFIG = {
    "CONDUIT_COHERE_KEY": "example-instant-secret",
    "CONDUIT_COHERE_MODEL": "example-instant",
    "CONDUIT_COHERE_DAILY_LIMIT": "1",
    "CONDUIT_OPENAI_KEY": "example-openai-secret",
    "CONDUIT_OPENAI_MODEL": "example-openai",
    "CONDUIT_OPENAI_DAILY_LIMIT": "1",
    "CONDUIT_GEMINI_KEY": "example-gemini-secret",
    "CONDUIT_GEMINI_MODEL": "example-gemini",
    "CONDUIT_GEMINI_DAILY_LIMIT": "1",
    "CONDUIT_BRAVE_KEY": "example-search-secret",
}


def account():
    user = User.objects.create(username="owner")
    Profile.objects.create(user=user)
    org = Organization.objects.create(owner=user, name="Org")
    return user, make_workspace(user, org, "Personal")


@patch.dict("os.environ", CONFIG)
class IncludedTests(TestCase):
    def setUp(self):
        self.user, self.ws = account()
        self.client.force_login(self.user)
        self.route = f"/api/workspaces/{self.ws.pk}/chat"
        self.chat = dict(model="instant", prompt="Tell a story", key=str(uuid4()))

    def project(self):
        project = Project.objects.create(name="Secret", workspace=self.ws)
        Source.objects.create(project=project, path="a.py", content="PRIVATE_FILE")
        return f"/api/projects/{project.pk}/submit"

    def post(self, url, body, status=200):
        response = self.client.post(url, body, content_type="application/json")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def test_duplicate_cancel_exhaustion_and_reset(self):
        tid = self.post(self.route, self.chat)["id"]
        self.assertEqual(self.post(self.route, self.chat)["id"], tid)
        self.post(self.route, self.chat | {"prompt": "changed"}, 409)
        self.assertEqual(ModelReservation.objects.count(), 1)
        self.assertFalse(Project.objects.exists())
        self.post(
            f"/api/tasks/{tid}/change", {"op": "cancel", "run": Run.objects.get().pk}
        )
        self.post(f"/api/tasks/{tid}/change", {"op": "delete"})
        self.post(self.route, self.chat, 409)
        other = make_workspace(self.user, self.ws.organization, "Other")
        result = self.post(
            f"/api/workspaces/{other.pk}/chat", self.chat | {"key": str(uuid4())}, 429
        )
        self.assertEqual(result["alternatives"], [])
        self.assertTrue(result["resetAt"].endswith("T00:00:00Z"))
        with patch(
            "core.included.timezone.now",
            return_value=timezone.now() + timedelta(days=1),
        ):
            self.post(self.route, self.chat | {"key": str(uuid4())})

    def test_invalid_tools_roles_and_scopes(self):
        route = self.project()
        self.post(route, self.chat | {"mode": "plan"}, 400)
        for extra in [
            {"model": "openai"},
            {"mode": "ask"},
            {"terminal": True},
            {"publish": True},
        ]:
            self.post(self.route, self.chat | extra, 400)
        tid = self.post(self.route, self.chat)["id"]
        self.post(
            route,
            dict(mode="ask", model="gemini", prompt="hi", key=str(uuid4()), task=tid),
            404,
        )
        other = User.objects.create(username="other")
        Profile.objects.create(user=other)
        Member.objects.create(user=other, workspace=self.ws, role="admin")
        self.client.force_login(other)
        self.assertEqual(self.client.get(f"/api/tasks/{tid}").status_code, 404)
        self.assertEqual(self.client.get("/api/state").json()["tasks"], [])
        self.post(f"/api/tasks/{tid}/change", {"op": "archive"}, 404)
        Member.objects.filter(user=other).update(role="viewer")
        self.post(self.route, self.chat, 403)

    @patch("core.worker.generate", side_effect=AssertionError)
    @patch("core.instant.request_json")
    def test_chat_isolation(self, send, coding):
        self.project()
        Profile.objects.update(
            preferences={
                "chatInstructions": "concise",
                "codingInstructions": "use pytest",
                "tone": {"Warmth": "More"},
            }
        )
        self.post(
            self.route,
            self.chat | {"attachments": [{"name": "note.txt", "content": "EXPLICIT"}]},
        )
        send.return_value = {
            "message": {"content": [{"type": "text", "text": "Hello"}]},
            "usage": {"tokens": {"input_tokens": 2, "output_tokens": 3}},
        }
        process_one()
        coding.assert_not_called()
        payload = json.dumps(send.call_args.args[1])
        self.assertIn("EXPLICIT", payload)
        self.assertIn("concise", payload)
        self.assertIn("Warmth", payload)
        self.assertNotIn("use pytest", payload)
        self.assertNotIn("PRIVATE_FILE", payload)
        self.assertNotIn(CONFIG["CONDUIT_COHERE_KEY"], payload)
        self.assertEqual(Run.objects.get().usage, 5)
        self.assertEqual(Run.objects.get().reply, "Hello")

    @patch("core.instant.request_json")
    def test_research_links_from_retrieval(self, send):
        self.post(self.route, self.chat | {"research": True})
        send.side_effect = [
            {
                "web": {
                    "results": [
                        {
                            "url": "https://example.org/a",
                            "title": "A",
                            "description": "test",
                        }
                    ]
                }
            },
            {
                "message": {
                    "content": [{"type": "text", "text": "Answer."}],
                    "citations": [
                        {"end": 7, "sources": [{"id": "web-1"}, {"id": "forged"}]}
                    ],
                }
            },
        ]
        process_one()
        reply = Run.objects.get().reply
        self.assertIn("https://example.org/a", reply)
        self.assertNotIn("forged", reply)

    @patch.dict("os.environ", CONDUIT_BRAVE_KEY="")
    @patch("core.instant.requests.post")
    def test_research_offline(self, send):
        self.post(self.route, self.chat | {"research": True})
        process_one()
        self.assertIn("Research unavailable", Run.objects.get().error)
        send.assert_not_called()

    @patch("core.instant.requests.post", side_effect=requests.Timeout("private"))
    def test_failure_charged(self, send):
        self.post(self.route, self.chat)
        process_one()
        self.assertIn("timed out", Run.objects.get().error)
        self.assertNotIn("private", Run.objects.get().error)
        self.assertEqual(allowances(self.user)[0]["remaining"], 0)

    @patch("core.worker.request_json")
    def test_coding_repair_is_one_request(self, send):
        url = self.project()
        job = dict(
            mode="autonomous",
            model="gemini",
            prompt="Create a script",
            key=str(uuid4()),
            attachments=[
                {"name": "a.png", "content": "data:image/png;base64,iVBORw0KGgo="}
            ],
        )
        self.post(url, job)
        send.side_effect = [
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "reply": "OK",
                                            "files": [
                                                {"path": "sample.py", "content": code}
                                            ],
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ],
                "usageMetadata": {"totalTokenCount": 4},
            }
            for code in ("x=", "x=1")
        ]
        process_one()
        self.assertEqual(Run.objects.get().status, "applied")
        self.assertIn("inlineData", send.call_args.args[1]["contents"][0]["parts"][1])
        self.assertEqual(Run.objects.get().usage, 8)
        self.assertEqual(ModelReservation.objects.count(), 1)
        self.assertEqual(
            self.post(url, job | {"key": str(uuid4())}, 429)["alternatives"], ["openai"]
        )

    @patch.dict("os.environ", CONDUIT_COHERE_KEY="")
    def test_missing_key_does_not_disable_coding(self):
        self.post(self.route, self.chat, 503)
        self.assertFalse(Task.objects.exists())
        self.post(self.project(), self.chat | {"mode": "ask", "model": "openai"})
        self.assertEqual(ModelReservation.objects.get().model, "openai")

    @patch("core.worker.generate")
    def test_tampered_run_never_dispatched(self, generate):
        self.post(self.route, self.chat)
        Run.objects.update(mode="autonomous", model="local:tools")
        process_one()
        generate.assert_not_called()
        self.assertEqual(Run.objects.get().status, "failed")

    @patch("core.instant.requests.post")
    def test_credentials_not_forwarded(self, send):
        self.post(
            self.route,
            self.chat | {"attachments": [{"name": ".env", "content": "x"}]},
            400,
        )
        self.post(self.route, self.chat | {"prompt": CONFIG["CONDUIT_OPENAI_KEY"]})
        process_one()
        send.assert_not_called()
        self.assertIn("credentials", Run.objects.get().error)

    @patch("core.instant.requests.post")
    def test_revoked_credentials_and_mode_specific_preferences(self, send):
        Profile.objects.update(
            preferences={
                "chatInstructions": "concise",
                "codingInstructions": "use pytest",
                "tone": {"Warmth": "More"},
            }
        )
        self.post(self.project(), self.chat | {"model": "openai", "mode": "plan"})
        send.return_value.__enter__.return_value.status_code = 401
        process_one()
        body = json.dumps(send.call_args.kwargs["json"])
        self.assertIn("use pytest", body)
        self.assertIn("Warmth", body)
        self.assertNotIn("concise", body)
        self.assertNotIn(CONFIG["CONDUIT_OPENAI_KEY"], body)
        self.assertIn("401", Run.objects.get().error)


class ConcurrentReservations(TransactionTestCase):
    @patch.dict("os.environ", CONFIG)
    def test_concurrent_submissions(self):
        user, ws = account()
        start = Barrier(2)

        def send(_):
            try:
                start.wait(timeout=10)
                enqueue(
                    user,
                    {"key": str(uuid4()), "prompt": "Hello"},
                    ws.pk,
                    None,
                    "instant",
                    "chat",
                )
                return 200
            except Problem as exc:
                return exc.status
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(send, range(2))), [200, 429])
        self.assertEqual(ModelReservation.objects.count(), 1)
        self.assertEqual(Run.objects.count(), 1)
