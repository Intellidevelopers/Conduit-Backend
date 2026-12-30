import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth.models import User
from django.test import TestCase

from .api import make_workspace
from .git_models import GitClone
from .git_store import clone_one, git
from .models import Member, Organization, Profile, Source


class GitTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("owner")
        Profile.objects.create(user=self.user)
        self.space = make_workspace(
            self.user, Organization.objects.create(owner=self.user, name="Test"), "Test"
        )
        self.client.force_login(self.user)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.enterContext(
            patch.dict(
                os.environ,
                CONDUIT_GIT_ROOT=self.directory.name,
                CONDUIT_GITHUB_CLIENT_ID="client",
                CONDUIT_GITHUB_CLIENT_SECRET="secret",
                CONDUIT_GITHUB_APP_SLUG="testing",
            )
        )
        self.call = self.enterContext(
            patch("core.repository.GitHub.call", side_effect=self.mock_api)
        )
        self.exchange = self.enterContext(patch("core.git_auth.requests.post"))
        self.exchange.return_value.status_code = 200
        self.exchange.return_value.json.return_value = {
            "access_token": "mock-private-access"
        }

    def mock_api(self, path, data=None, params=None):
        repo = {
            "id": 23,
            "full_name": "org/demo",
            "default_branch": "main",
            "private": True,
            "permissions": {"push": True},
        }
        return {
            "/user": {"login": "test"},
            "/user/installations": {"installations": [{"id": 2}]},
            "/user/installations/2/repositories": {"repositories": [repo]},
            "/branches": [{"name": "main"}],
            "": repo,
            "/pulls": {"html_url": "https://github.com/org/demo/pull/13"}
            if data
            else [],
        }[path]

    def post(self, path, code=200, **data):
        response = self.client.post(
            "/api/" + path, data, content_type="application/json"
        )
        self.assertEqual(response.status_code, code, response.content)
        self.assertNotIn(b"mock-private-access", response.content)
        return response.json()

    def connect(self):
        params = parse_qs(urlparse(self.post("github/connect")["url"]).query)
        self.assertEqual(params["code_challenge_method"], ["S256"])
        response = self.client.get(
            "/api/github/callback", {"code": "abc", "state": params["state"][0]}
        )
        self.assertIn("github=connected", response.url)
        self.assertNotIn("mock-private-access", str(Profile.objects.get().connections))

    def test_authorization_and_revocation(self):
        self.post("github/connect")
        self.assertIn(
            "github=failed",
            self.client.get("/api/github/callback?state=bad&code=fake").url,
        )
        self.exchange.assert_not_called()
        self.connect()
        self.assertTrue(self.post("github/repos")["repos"][0]["private"])
        with patch("core.git_auth.requests.delete") as delete:
            delete.return_value.status_code = 204
            self.post("github/disconnect")
        self.assertEqual(Profile.objects.get().connections, {})

    def test_clone_commit_push_and_conflict(self):
        self.connect()
        directory = Path(self.directory.name)
        remote = directory / "demo.git"
        git(directory, "init", "--bare", "-b", "main", str(remote))

        def seed(parent=None):
            blob = (
                git(remote, "hash-object", "-w", "--stdin", payload=b"sample\n")
                .decode()
                .strip()
            )
            tree = (
                git(
                    remote,
                    "mktree",
                    payload=f"100644 blob {blob}\treadme.md\n100644 blob {blob}\tother.md\n".encode(),
                )
                .decode()
                .strip()
            )
            return (
                git(
                    remote,
                    "commit-tree",
                    tree,
                    *(["-p", parent] if parent else []),
                    "-m",
                    "sample",
                )
                .decode()
                .strip()
            )

        base = seed()
        git(remote, "update-ref", "refs/heads/main", base)
        run = subprocess.run

        def local(*args, **kwargs):
            kwargs["env"]["GIT_ALLOW_PROTOCOL"] = "file"
            return run(*args, **kwargs)

        self.enterContext(patch("core.git_store.subprocess.run", side_effect=local))
        self.enterContext(patch("core.git_store.remote", return_value=remote.as_uri()))
        repo = self.post("github/repos")["repos"][0]
        self.assertEqual(self.post("github/branches", **repo)["branches"], ["main"])
        jobid = self.post("github/clone", **repo, space=self.space.id)["job"]
        self.assertTrue(clone_one())
        result = self.post("github/progress", job=jobid)
        self.assertEqual(result["status"], "ready", result)
        job = GitClone.objects.get()
        self.assertNotIn("mock-private-access", (job.path / "config").read_text())
        self.assertEqual(job.project.files.count(), 0)
        endpoint = f"projects/{job.project_id}/git"

        def action(op, code=200, **data):
            job.refresh_from_db()
            return self.post(
                endpoint,
                code,
                op=op,
                head=job.head,
                pushed=job.pushed,
                branch=job.branch,
                **data,
            )

        action("branch", name="test/topic")
        Source.objects.create(
            project=job.project, path="readme.md", content="changed\n", imported=True
        )
        Source.objects.create(project=job.project, path="new.md", content="later\n")
        self.assertEqual(len(action("status")["changes"]), 2)
        action("commit", 409, staged={"readme.md": 2}, message="stale")
        action("commit", staged={"readme.md": 1}, message="update")
        self.assertIn("+changed", action("status")["pending"])
        self.assertEqual(git(remote, "branch", "--list", "test/topic"), b"")
        action("push")
        self.assertEqual(git(remote, "show", "test/topic:readme.md"), b"changed\n")
        self.assertEqual(git(remote, "show", "test/topic:other.md"), b"sample\n")
        self.assertEqual(git(remote, "ls-tree", "test/topic", "--", "new.md"), b"")
        self.assertIn("/pull/13", action("pr", title="Draft")["url"])
        action("commit", staged={"new.md": 1}, message="second")
        git(remote, "update-ref", "refs/heads/main", seed(base))
        action("push", 409)
        Member.objects.update(role="viewer")
        action("push", 403)
        Member.objects.all().delete()
        action("status", 404)
