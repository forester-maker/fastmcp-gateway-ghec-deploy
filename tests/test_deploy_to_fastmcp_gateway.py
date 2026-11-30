"""End-to-end tests for scripts/deploy_to_fastmcp_gateway.py.

A local HTTP server stands in for the FastMCP Gateway API and its presigned upload
URL. The script runs as a subprocess against throwaway folders, so the real HTTP,
tar, gzip, and Git code paths are exercised. Nothing contacts FastMCP Gateway.

    python -m unittest discover -s tests
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "deploy_to_fastmcp_gateway.py")
API_KEY = "test-key-123"
ORG = "00000000-0000-4000-8000-000000000001"
PROJECT = "00000000-0000-4000-8000-000000000002"


class FakeGateway:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.projects: list[dict] = []
        self.extra_project_pages = 0
        self.uploads: dict[str, bytes] = {}
        self.declared: dict[str, int] = {}
        self.upload_headers: dict[str, str] = {}
        self.version_body: dict | None = None
        self.version_statuses = ["building", "ready"]
        self.deploy_statuses = ["queued", "succeeded"]
        self.create_status = 201
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # quiet
                pass

            def reply(self, code: int, body: object = None) -> None:
                raw = b"" if body is None else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def handle_any(self, method: str) -> None:
                path, _, query = self.path.partition("?")
                fake.requests.append((method, path))
                if path.startswith("/upload/"):
                    if "Authorization" in self.headers:
                        return self.reply(400, {"message": "credentials sent to upload URL"})
                    if self.headers.get("Content-Type"):
                        return self.reply(400, {"message": "unexpected Content-Type"})
                    data = self.body()
                    checksum = path.rsplit("/", 1)[1]
                    fake.upload_headers = dict(self.headers)
                    if hashlib.sha256(data).hexdigest() != checksum or len(data) != fake.declared[checksum]:
                        return self.reply(400, {"message": "checksum mismatch"})
                    if self.headers.get("x-amz-checksum-sha256") != "signed-digest":
                        return self.reply(403, {"message": "signature mismatch"})
                    fake.uploads[checksum] = data
                    return self.reply(200)
                if self.headers.get("Authorization") != f"Bearer {API_KEY}":
                    return self.reply(401, {"message": "unauthorized"})
                base = f"/api/v0/organizations/{ORG}/projects/{PROJECT}"
                if method == "GET" and path == "/api/v0/me/organizations":
                    items = [{"id": ORG, "slug": "acme"}]
                    if "slug=" in query and "slug=acme" not in query:
                        items = []
                    return self.reply(200, {"items": items, "meta": {"nextCursor": None, "limit": 50}})
                if method == "GET" and path == f"/api/v0/organizations/{ORG}/projects":
                    if fake.extra_project_pages and "cursor=" not in query:
                        return self.reply(200, {"items": [{"id": "x", "slug": "other-server", "kind": "hosted"}],
                                                "meta": {"nextCursor": "page2", "limit": 1}})
                    return self.reply(200, {"items": fake.projects, "meta": {"nextCursor": None, "limit": 50}})
                if method == "POST" and path == f"/api/v0/organizations/{ORG}/projects":
                    body = json.loads(self.body())
                    if fake.create_status != 201:
                        return self.reply(fake.create_status, {"message": "slug taken"})
                    project = {"id": PROJECT, "slug": body["slug"], "kind": body["kind"]}
                    fake.projects.append(project)
                    return self.reply(201, project)
                if method == "GET" and path == f"{base}/targets/by-slug/production":
                    return self.reply(200, {"id": "target-1", "environment": "production",
                                            "servingUrl": "https://example-mcp.fastmcp.app/mcp"})
                if method == "POST" and path == f"{base}/uploads/url":
                    body = json.loads(self.body())
                    fake.declared[body["checksumSha256"]] = body["sizeBytes"]
                    port = self.server.server_address[1]
                    return self.reply(201, {
                        "source": {"kind": "archive", "checksumSha256": body["checksumSha256"]},
                        "upload": {"url": f"http://127.0.0.1:{port}/upload/{body['checksumSha256']}?sig=abc",
                                   "headers": {"x-amz-checksum-sha256": "signed-digest"}},
                        "expiresAt": "2026-12-01T00:00:00Z",
                    })
                if method == "POST" and path == f"{base}/versions":
                    fake.version_body = json.loads(self.body())
                    if fake.version_body["source"]["checksumSha256"] not in fake.uploads:
                        return self.reply(409, {"message": "archive not uploaded"})
                    return self.reply(202, {"id": "version-1"})
                if method == "GET" and path == f"{base}/versions/version-1":
                    status = fake.version_statuses.pop(0) if len(fake.version_statuses) > 1 else fake.version_statuses[0]
                    return self.reply(200, {"id": "version-1", "status": status, "error": {"message": "pip failed"}})
                if method == "GET" and path == f"{base}/versions/version-1/logs":
                    return self.reply(200, {"items": [{"message": "ERROR: No matching distribution"}]})
                if method == "POST" and path == f"{base}/deployments":
                    body = json.loads(self.body())
                    if body != {"targetId": "target-1", "versionId": "version-1"}:
                        return self.reply(400, {"message": "bad deployment"})
                    return self.reply(202, {"id": "deployment-1"})
                if method == "GET" and path == f"{base}/deployments/deployment-1":
                    status = fake.deploy_statuses.pop(0) if len(fake.deploy_statuses) > 1 else fake.deploy_statuses[0]
                    return self.reply(200, {"id": "deployment-1", "status": status})
                return self.reply(404, {"message": f"no route {method} {path}"})

            def do_GET(self):
                self.handle_any("GET")

            def do_POST(self):
                self.handle_any("POST")

            def do_PUT(self):
                self.handle_any("PUT")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def archive_names(self) -> list[str]:
        (data,) = self.uploads.values()
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(data))) as tar:
            return sorted(tar.getnames())


def write(root: str, name: str, text: str = "x\n") -> None:
    path = os.path.join(root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        handle.write(text)


def git(root: str, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=root, check=True, capture_output=True)


class DeployScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gateway = FakeGateway()
        self.addCleanup(self.gateway.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "example-mcp")
        os.makedirs(self.repo)
        write(self.repo, "main.py", "from fastmcp import FastMCP\nmcp = FastMCP('c')\n")
        write(self.repo, "requirements.txt", "fastmcp==3.*\n")
        write(self.repo, ".gitignore", ".env\n.venv/\n__pycache__/\n")
        write(self.repo, ".env", "SECRET=1\n")
        write(self.repo, ".env.example", "SECRET=\n")
        write(self.repo, ".venv/lib/site.py")
        write(self.repo, "__pycache__/main.cpython-312.pyc")
        write(self.repo, "tools/search.py")
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        write(self.repo, "tools/new_untracked.py")  # new, not ignored: deployed as on disk

    def run_script(self, *args: str, cwd: str | None = None, key: str | None = API_KEY) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k not in ("HORIZON_API_KEY", "HORIZON_API_URL")}
        if key is not None:
            env["HORIZON_API_KEY"] = key
        return subprocess.run(
            [sys.executable, SCRIPT, "--api-url", self.gateway.url, "--poll-interval", "0", *args],
            cwd=cwd or self.repo, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
        )

    def assert_no_key_in(self, result: subprocess.CompletedProcess) -> None:
        self.assertNotIn(API_KEY, result.stdout + result.stderr)

    def test_creates_and_deploys_new_server(self) -> None:
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Creating server example-mcp.", result.stdout)
        self.assertIn("Deployed example-mcp: https://example-mcp.fastmcp.app/mcp", result.stdout)
        self.assertEqual(self.gateway.archive_names(), [
            ".env.example", ".gitignore", "main.py", "requirements.txt", "tools/new_untracked.py", "tools/search.py",
        ])
        self.assertEqual(self.gateway.version_body["build"], {"entrypoint": "main.py", "dependencyPath": "requirements.txt"})
        self.assertNotIn("Content-Type", self.gateway.upload_headers)
        self.assert_no_key_in(result)

    def test_redeploys_existing_server_across_pages(self) -> None:
        self.gateway.projects = [{"id": PROJECT, "slug": "example-mcp", "kind": "hosted"}]
        self.gateway.extra_project_pages = 1
        result = self.run_script("--entrypoint", "main.py:mcp", "--org", "acme")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Redeploying existing server example-mcp.", result.stdout)
        self.assertNotIn(("POST", f"/api/v0/organizations/{ORG}/projects"), self.gateway.requests)
        self.assertEqual(self.gateway.version_body["build"]["entrypoint"], "main.py:mcp")

    def test_rejects_non_hosted_server_with_same_name(self) -> None:
        self.gateway.projects = [{"id": PROJECT, "slug": "example-mcp", "kind": "remix"}]
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn("is a remix server", result.stderr)

    def test_name_taken(self) -> None:
        self.gateway.create_status = 409
        result = self.run_script("--name", "taken-name")
        self.assertEqual(result.returncode, 1)
        self.assertIn("taken-name is already taken", result.stderr)

    def test_unknown_org(self) -> None:
        result = self.run_script("--org", "someone-else")
        self.assertEqual(result.returncode, 1)
        self.assertIn("No FastMCP Gateway organization with the slug someone-else", result.stderr)

    def test_bad_key(self) -> None:
        result = self.run_script(key="wrong")
        self.assertEqual(result.returncode, 1)
        self.assertIn("rejected the API key", result.stderr)

    def test_missing_key_without_terminal(self) -> None:
        result = self.run_script(key=None)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Set HORIZON_API_KEY", result.stderr)
        self.assertEqual(self.gateway.requests, [])

    def test_dry_run_needs_no_key_and_sends_nothing(self) -> None:
        result = self.run_script("--dry-run", key=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Dry run: nothing was uploaded.", result.stdout)
        self.assertIn("  tools/new_untracked.py", result.stdout)
        self.assertNotIn("  .env\n", result.stdout)
        self.assertEqual(self.gateway.requests, [])

    def test_committed_env_file_is_refused_before_any_request(self) -> None:
        git(self.repo, "add", "-f", ".env")
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Refusing to upload environment files: .env.", result.stderr)
        self.assertEqual(self.gateway.requests, [])

    def test_missing_entrypoint(self) -> None:
        result = self.run_script("--entrypoint", "server.py:mcp")
        self.assertEqual(result.returncode, 1)
        self.assertIn("entrypoint file server.py is not in this folder", result.stderr)

    def test_invalid_name(self) -> None:
        result = self.run_script("--name", "Bad_Name")
        self.assertEqual(result.returncode, 1)
        self.assertIn("is not a valid server name", result.stderr)

    def test_auto_dependencies(self) -> None:
        result = self.run_script("--dependencies", "auto")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.gateway.version_body["build"]["dependencyPath"])

    def test_failed_build_shows_logs(self) -> None:
        self.gateway.version_statuses = ["building", "failed"]
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn("ended with status failed: pip failed", result.stderr)
        self.assertIn("ERROR: No matching distribution", result.stderr)

    def test_superseded_deployment_fails(self) -> None:
        self.gateway.deploy_statuses = ["queued", "superseded"]
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn("ended with status superseded", result.stderr)

    def test_plain_folder_without_git(self) -> None:
        folder = os.path.join(self.tmp.name, "plain-server")
        write(folder, "server.py", "from fastmcp import FastMCP\nmcp = FastMCP('p')\n")
        write(folder, "pyproject.toml", "[project]\nname='p'\n")
        write(folder, ".venv/x.py")
        write(folder, "node_modules/a.js")
        write(folder, "pkg/__pycache__/m.pyc")
        write(folder, "pkg/m.py")
        result = self.run_script(cwd=folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("not a Git repository", result.stdout)
        self.assertEqual(self.gateway.archive_names(), ["pkg/m.py", "pyproject.toml", "server.py"])
        self.assertEqual(self.gateway.version_body["build"],
                         {"entrypoint": "server.py", "dependencyPath": "pyproject.toml"})

    def test_subfolder_of_repo_with_dir_flag(self) -> None:
        write(self.repo, "servers/search/server.py")
        write(self.repo, "servers/search/requirements.txt")
        result = self.run_script("--dir", "servers/search", "--name", "example-two")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.gateway.archive_names(), ["requirements.txt", "server.py"])


if __name__ == "__main__":
    unittest.main()
