#!/usr/bin/env python3
"""Deploy the MCP server in the current folder to FastMCP Gateway as a hosted server.

Run it from the folder that holds your server:

    # macOS / Linux
    export HORIZON_API_KEY="..."
    python deploy_to_fastmcp_gateway.py --name my-mcp-server --entrypoint main.py:mcp

    # Windows PowerShell
    $env:HORIZON_API_KEY = "..."
    python deploy_to_fastmcp_gateway.py --name my-mcp-server --entrypoint main.py:mcp

The script packs the folder, uploads it to FastMCP Gateway, builds it, deploys it to
the server's production URL, and prints that URL. It creates the server the first
time and redeploys it on later runs. FastMCP Gateway never connects to your Git host,
so this works for GitHub Enterprise (including *.ghe.com), GitLab, Azure DevOps, or
no Git at all.

In a Git repository, the archive holds the files Git tracks plus new files that
.gitignore does not exclude, as they are on disk now. Outside Git, it holds the
folder minus virtual environments, caches, and build output. Either way, .env files
are refused (.env.example, .env.sample, and .env.template are allowed).

Requires Python 3.9+ and nothing else. Run with --dry-run to see what would be
uploaded without contacting FastMCP Gateway.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_API_URL = "https://horizon.prefect.io"
MAX_ARCHIVE_BYTES = 262_144_000
BUILD_TIMEOUT_SECONDS = 20 * 60
DEPLOY_TIMEOUT_SECONDS = 10 * 60
SLUG_PATTERN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
ENV_FILE = re.compile(r"(^|/)\.env($|[./])")
ENV_TEMPLATE = re.compile(r"(^|/)\.env\.(example|sample|template)$")
# Skipped only when the folder is not a Git repository.
SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", ".tox", ".nox", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".ipynb_checkpoints",
    "dist", "build", ".idea", ".vscode", ".claude", ".DS_Store",
}
SKIP_SUFFIXES = (".pyc", ".pyo", ".egg-info")


class DeployError(Exception):
    """A failure the user can act on. The message is printed without a traceback."""


def log(message: str) -> None:
    print(message, flush=True)


# --------------------------------------------------------------------------- source


def collect_files(root: str) -> tuple[list[str], str]:
    """Return the relative POSIX paths to upload and how they were chosen."""
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            check=True,
        )
        names = [n for n in result.stdout.decode("utf-8").split("\0") if n]
        how = "Git (tracked files plus files .gitignore does not exclude)"
    except (OSError, subprocess.CalledProcessError):
        names = []
        for directory, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.endswith(SKIP_SUFFIXES))
            for name in files:
                if name in SKIP_DIRS or name.endswith(SKIP_SUFFIXES):
                    continue
                rel = os.path.relpath(os.path.join(directory, name), root)
                names.append(rel.replace(os.sep, "/"))
        how = "folder contents (not a Git repository)"
    # Drop tracked files that were deleted on disk, and submodule directories.
    files = sorted({n for n in names if os.path.isfile(os.path.join(root, n))})
    return files, how


def default_entrypoint(files: list[str]) -> str:
    for candidate in ("main.py", "server.py", "app.py"):
        if candidate in files:
            return candidate
    raise DeployError("Could not find main.py, server.py, or app.py. Pass --entrypoint, for example server.py:mcp.")


def default_dependency_path(files: list[str]) -> str | None:
    for candidate in ("requirements.txt", "pyproject.toml"):
        if candidate in files:
            return candidate
    return None


def check_files(files: list[str], entrypoint: str, dependency_path: str | None) -> None:
    if not files:
        raise DeployError("There are no files to upload in this folder.")
    env_files = [f for f in files if ENV_FILE.search(f) and not ENV_TEMPLATE.search(f)]
    if env_files:
        raise DeployError(
            "Refusing to upload environment files: " + ", ".join(env_files)
            + ". Add them to .gitignore and set the values as environment variables in FastMCP Gateway."
        )
    entry_file = entrypoint.split(":", 1)[0]
    if entry_file not in files:
        raise DeployError(f"The entrypoint file {entry_file} is not in this folder (or is ignored by Git).")
    if dependency_path and dependency_path not in files:
        raise DeployError(f"The dependency file {dependency_path} is not in this folder (or is ignored by Git).")


def build_archive(root: str, files: list[str]) -> bytes:
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for name in files:
                path = os.path.join(root, name)
                with open(path, "rb") as handle:
                    data = handle.read()
                stat = os.stat(path)
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mtime = int(stat.st_mtime)
                info.mode = 0o755 if os.access(path, os.X_OK) and not name.endswith(".py") else 0o644
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def default_server_name(root: str) -> str:
    name = re.sub(r"[^a-z0-9]+", "-", os.path.basename(os.path.abspath(root)).lower()).strip("-")
    return name


# --------------------------------------------------------------------------- HTTP


def is_local(url: str) -> bool:
    return urllib.parse.urlsplit(url).hostname in ("localhost", "127.0.0.1", "::1")


class Gateway:
    def __init__(self, api_url: str, api_key: str) -> None:
        self.api_url = api_url.rstrip("/")
        self.base = self.api_url + "/api/v0"
        self.api_key = api_key

    def request(self, method: str, path: str, body: object = None, query: dict | None = None,
                expect: tuple[int, ...] = (200,)) -> tuple[int, object]:
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "deploy-to-fastmcp-gateway/1.0",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as err:
            status, raw = err.code, err.read()
        except (urllib.error.URLError, OSError) as err:
            reason = getattr(err, "reason", err)
            raise DeployError(f"{method} {path} failed: {reason}") from None
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        if status not in expect:
            if status == 401:
                raise DeployError("FastMCP Gateway rejected the API key (HTTP 401). Check HORIZON_API_KEY.")
            raise DeployError(f"{method} {path} returned HTTP {status}{detail(payload)}")
        return status, payload

    def upload(self, url: str, headers: dict[str, str], data: bytes) -> None:
        """PUT the archive to a presigned URL with exactly the headers FastMCP Gateway returned.

        http.client is used instead of urllib because urllib adds a Content-Type
        header to every body, which can break the upload signature.
        """
        target = urllib.parse.urlsplit(url)
        if target.scheme != "https" and not (target.scheme == "http" and is_local(self.api_url)):
            raise DeployError("FastMCP Gateway returned an upload URL that is not HTTPS.")
        port = target.port or (443 if target.scheme == "https" else 80)
        connection_class = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        proxy = urllib.request.getproxies().get(target.scheme)
        if proxy and not urllib.request.proxy_bypass(target.hostname or ""):
            parsed = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
            tunnel_headers = {}
            if parsed.username:
                token = f"{urllib.parse.unquote(parsed.username)}:{urllib.parse.unquote(parsed.password or '')}"
                tunnel_headers["Proxy-Authorization"] = "Basic " + base64.b64encode(token.encode()).decode()
            connection = connection_class(parsed.hostname, parsed.port or 8080, timeout=600)
            connection.set_tunnel(target.hostname, port, headers=tunnel_headers)
        else:
            connection = connection_class(target.hostname, port, timeout=600)
        path = (target.path or "/") + (f"?{target.query}" if target.query else "")
        try:
            connection.request("PUT", path, body=data, headers=headers)
            response = connection.getresponse()
            response.read()
            status = response.status
        except (OSError, http.client.HTTPException, ValueError) as err:
            raise DeployError(f"The archive upload failed: {err}") from None
        finally:
            connection.close()
        if status not in (200, 201, 204):
            raise DeployError(f"The archive upload returned HTTP {status}.")


def detail(payload: object) -> str:
    if isinstance(payload, dict):
        for key in ("message", "detail", "error", "title"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return f": {value[:300]}"
            if isinstance(value, dict) and isinstance(value.get("message"), str):
                return f": {value['message'][:300]}"
    return "."


def field(payload: object, *keys: str) -> str:
    value = payload
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    if not isinstance(value, str) or not value:
        raise DeployError(f"FastMCP Gateway returned a response without {'.'.join(keys)}.")
    return value


# --------------------------------------------------------------------------- deploy


def find_organization(gw: Gateway, slug: str | None) -> str:
    _, payload = gw.request("GET", "/me/organizations", query={"slug": slug} if slug else None)
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise DeployError("FastMCP Gateway returned an invalid organization list.")
    if slug:
        if len(items) != 1:
            raise DeployError(f"No FastMCP Gateway organization with the slug {slug} is available to this API key.")
        return field(items[0], "id")
    if len(items) == 1:
        log(f"Using organization {items[0].get('slug')}.")
        return field(items[0], "id")
    slugs = ", ".join(sorted(str(i.get("slug")) for i in items if isinstance(i, dict)))
    raise DeployError(f"This API key can use several organizations ({slugs}). Pass --org.")


def find_project(gw: Gateway, org_id: str, slug: str) -> dict | None:
    cursor = None
    while True:
        _, payload = gw.request("GET", f"/organizations/{org_id}/projects", query={"cursor": cursor} if cursor else None)
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise DeployError("FastMCP Gateway returned an invalid project list.")
        for item in items:
            if isinstance(item, dict) and item.get("slug") == slug:
                return item
        meta = payload.get("meta") if isinstance(payload, dict) else None
        cursor = meta.get("nextCursor") if isinstance(meta, dict) else None
        if not cursor:
            return None


def create_project(gw: Gateway, org_id: str, slug: str, display_name: str | None) -> dict:
    body: dict = {"kind": "hosted", "slug": slug}
    if display_name:
        body["name"] = display_name
    status, payload = gw.request("POST", f"/organizations/{org_id}/projects", body=body, expect=(201, 409))
    if status == 409:
        raise DeployError(f"The server name {slug} is already taken. Choose another --name.")
    return payload  # type: ignore[return-value]


def wait_for(gw: Gateway, path: str, done: str, waiting: set[str], timeout: int, interval: float) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        _, payload = gw.request("GET", path)
        status = field(payload, "status")
        if status != last:
            log(f"  {status}")
            last = status
        if status == done:
            return payload  # type: ignore[return-value]
        if status not in waiting:
            raise DeployError(f"{path} ended with status {status}{detail(payload)}")
        time.sleep(interval)
    raise DeployError(f"Timed out waiting for {path}. It may still finish; check the server in FastMCP Gateway.")


def print_build_logs(gw: Gateway, base: str, version_id: str) -> None:
    """Best effort: show the end of the build log after a failed build."""
    try:
        _, payload = gw.request("GET", f"{base}/versions/{version_id}/logs")
    except DeployError:
        return
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not items:
        return
    print("Build log (last lines):", file=sys.stderr)
    for item in items[-40:]:
        line = item.get("message", item) if isinstance(item, dict) else item
        print(f"  {line}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deploy the MCP server in this folder to FastMCP Gateway as a hosted server.",
    )
    parser.add_argument("--name", help="Server name (6-32 lowercase letters, numbers, hyphens). "
                        "It becomes part of the URL. Default: this folder's name.")
    parser.add_argument("--org", help="FastMCP Gateway organization slug. Needed only if your key can use several.")
    parser.add_argument("--entrypoint", help="Server file and object, like main.py:mcp. Default: main.py, server.py, or app.py.")
    parser.add_argument("--dependencies", help="Dependency file, like requirements.txt. "
                        "Default: requirements.txt or pyproject.toml if present. Use 'auto' to let FastMCP Gateway find it.")
    parser.add_argument("--display-name", help="Display name for a new server.")
    parser.add_argument("--dir", default=".", help="Folder to deploy. Default: the current folder.")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be uploaded and stop.")
    parser.add_argument("--api-url", default=os.environ.get("HORIZON_API_URL", DEFAULT_API_URL), help=argparse.SUPPRESS)
    parser.add_argument("--poll-interval", type=float, default=5.0, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    root = os.path.abspath(args.dir)
    if not os.path.isdir(root):
        raise DeployError(f"{args.dir} is not a folder.")
    slug = args.name or default_server_name(root)
    if not (6 <= len(slug) <= 32 and SLUG_PATTERN.match(slug)):
        raise DeployError(
            f"'{slug}' is not a valid server name. Pass --name with 6 to 32 lowercase letters, numbers, "
            "or hyphens that starts and ends with a letter or number."
        )

    # Check and pack everything locally before contacting FastMCP Gateway.
    files, how = collect_files(root)
    entrypoint = args.entrypoint or default_entrypoint(files)
    if args.dependencies == "auto":
        dependency_path = None
    else:
        dependency_path = args.dependencies or default_dependency_path(files)
    check_files(files, entrypoint, dependency_path)
    archive = build_archive(root, files)
    checksum = hashlib.sha256(archive).hexdigest()
    if len(archive) > MAX_ARCHIVE_BYTES:
        raise DeployError(f"The archive is {len(archive)} bytes; FastMCP Gateway accepts at most {MAX_ARCHIVE_BYTES}.")

    log(f"Server:       {slug}")
    log(f"Entrypoint:   {entrypoint}")
    log(f"Dependencies: {dependency_path or 'found by FastMCP Gateway'}")
    log(f"Archive:      {len(files)} files, {len(archive):,} bytes, from {how}")
    if args.dry_run:
        for name in files:
            log(f"  {name}")
        log("Dry run: nothing was uploaded.")
        return 0

    api_key = os.environ.get("HORIZON_API_KEY", "").strip()
    if not api_key:
        if not sys.stdin.isatty():
            raise DeployError("Set HORIZON_API_KEY to a FastMCP Gateway API key.")
        api_key = getpass.getpass("FastMCP Gateway API key: ").strip()
        if not api_key:
            raise DeployError("An API key is required.")
    gw = Gateway(args.api_url, api_key)

    org_id = find_organization(gw, args.org)
    project = find_project(gw, org_id, slug)
    if project is None:
        log(f"Creating server {slug}.")
        project = create_project(gw, org_id, slug, args.display_name)
    elif project.get("kind") != "hosted":
        raise DeployError(f"{slug} exists but is a {project.get('kind')} server, not a hosted one. Choose another --name.")
    else:
        log(f"Redeploying existing server {slug}.")
    base = f"/organizations/{org_id}/projects/{field(project, 'id')}"

    _, target = gw.request("GET", f"{base}/targets/by-slug/production")
    target_id = field(target, "id")
    serving_url = field(target, "servingUrl")

    log("Uploading.")
    _, upload = gw.request("POST", f"{base}/uploads/url",
                           body={"sizeBytes": len(archive), "checksumSha256": checksum}, expect=(201,))
    upload_url = field(upload, "upload", "url")
    headers = upload.get("upload", {}).get("headers") if isinstance(upload, dict) else None
    if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
        raise DeployError("FastMCP Gateway returned invalid upload headers.")
    source = upload.get("source") if isinstance(upload, dict) else None
    if not isinstance(source, dict) or source.get("kind") != "archive":
        raise DeployError("FastMCP Gateway returned an invalid upload source.")
    gw.upload(upload_url, headers, archive)

    log("Building.")
    _, version = gw.request("POST", f"{base}/versions", expect=(202,), body={
        "source": source,
        "build": {"entrypoint": entrypoint, "dependencyPath": dependency_path},
    })
    version_id = field(version, "id")
    try:
        wait_for(gw, f"{base}/versions/{version_id}", "ready", {"building"}, BUILD_TIMEOUT_SECONDS, args.poll_interval)
    except DeployError:
        print_build_logs(gw, base, version_id)
        raise

    log("Deploying.")
    _, deployment = gw.request("POST", f"{base}/deployments", expect=(202,),
                               body={"targetId": target_id, "versionId": version_id})
    deployment_id = field(deployment, "id")
    wait_for(gw, f"{base}/deployments/{deployment_id}", "succeeded", {"queued", "deploying"},
             DEPLOY_TIMEOUT_SECONDS, args.poll_interval)

    log("")
    log(f"Deployed {slug}: {serving_url}")
    log("Set environment variables and access policies for the server in FastMCP Gateway; "
        "rerun this command to deploy new code.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DeployError as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("Interrupted. A build or deployment already accepted by FastMCP Gateway keeps running.", file=sys.stderr)
        sys.exit(130)
