"""Test provider boundaries offline, including HTTP failures and output validation."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from .api import Problem
from .worker import generate, prepare
from .workspaces import github


class IntegrationTests(SimpleTestCase):
    def setUp(self):
        self.run = SimpleNamespace(
            id=1, task=MagicMock(), mode="ask", prompt="Explain this module"
        )
        self.answer = {"reply": "Explanation", "files": []}

    @patch.dict(
        "os.environ", CONDUIT_OPENAI_KEY="unit-test", CONDUIT_ANTHROPIC_KEY="unit-test"
    )
    @patch("core.instant.requests.post")
    def test_adapters(self, post):
        value = json.dumps(self.answer)
        for provider, body in [
            (
                "openai",
                {
                    "choices": [{"message": {"content": value}}],
                    "usage": {"total_tokens": 17},
                },
            ),
            (
                "anthropic",
                {
                    "content": [{"type": "text", "text": value}],
                    "usage": {"input_tokens": 12, "output_tokens": 5},
                },
            ),
            (
                "ollama",
                {
                    "message": {"content": value},
                    "prompt_eval_count": 10,
                    "eval_count": 7,
                },
            ),
        ]:
            with (
                self.subTest(provider=provider),
                override_settings(MODELS={"selected": (provider, "model")}),
            ):
                self.run.model = "selected"
                http = post.return_value.__enter__.return_value
                http.status_code = 200
                http.iter_content.return_value = [json.dumps(body).encode()]
                self.assertEqual(generate(self.run, {"a.py": "x=2"}), (self.answer, 17))
                self.assertFalse(post.call_args.kwargs["allow_redirects"])
                self.assertIn(
                    "a.py", post.call_args.kwargs["json"]["messages"][-1]["content"]
                )
                http.status_code = 429
                with self.assertRaisesRegex(Problem, "429"):
                    generate(self.run, {})

    def test_file_policy(self):
        with self.assertRaises(Problem):
            prepare(
                {"reply": "OK", "files": [{"path": "../untrusted", "content": "x"}]}, {}
            )
        with self.assertRaises(Problem):
            prepare({"reply": "OK", "files": [{"path": "bad", "content": "x"}] * 2}, {})

    @patch("core.workspaces.requests.get")
    def test_public_import(self, get):
        with self.assertRaises(Problem):
            github("invalid", "main.py")
        get.assert_not_called()
        get.return_value.status_code = 200
        get.return_value.json.return_value = {
            "type": "file",
            "size": 3,
            "content": "eD0y",
        }
        self.assertEqual(github("org/repo", "my file.py"), "x=2")
        self.assertEqual(
            get.call_args.args[0],
            "https://api.github.com/repos/org/repo/contents/my%20file.py",
        )
        get.return_value.status_code = 404
        with self.assertRaises(Problem):
            github("org/repo", "gone.py")
