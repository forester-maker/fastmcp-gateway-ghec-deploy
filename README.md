# Deploy a FastMCP server from GitHub Enterprise Cloud

This repository deploys a FastMCP server to FastMCP Gateway (Horizon) from GitHub Actions
when the repository lives somewhere Horizon cannot read, such as:

- GitHub Enterprise Cloud with data residency (`<enterprise>.ghe.com`)
- GitHub Enterprise Server
- a github.com organization with an IP allow list that blocks Horizon

Horizon's **Connect GitHub** button installs a GitHub App that lives on github.com.
GitHub does not allow github.com apps to be installed on a `ghe.com` enterprise.
Horizon's Git source API accepts only a fixed list of public Git hosts.
Neither of them can read a `ghe.com` repository.

This example reverses the direction.
The GitHub Actions job packs the commit it is deploying into a source archive, uploads the archive to Horizon,
then builds and deploys it through Horizon's `/api/v0` API.
Horizon never connects to your GitHub, and you never give Horizon a repository token.
The only network traffic is outbound HTTPS from the runner to `horizon.prefect.io` and to the presigned upload URL Horizon returns.

There are two ways to use it:

- **From your machine**: one command deploys the folder you are in. Start here.
- **From GitHub Actions**: every push to `main` deploys production and every pull request gets a preview.

## Deploy from your machine

`scripts/deploy_to_fastmcp_gateway.py` is a single file that needs only Python 3.9 or later.
Copy it anywhere, then run it from the folder that holds your server:

```sh
# macOS / Linux
export HORIZON_API_KEY="your-fastmcp-gateway-api-key"
python deploy_to_fastmcp_gateway.py --name my-mcp-server --entrypoint main.py:mcp
```

```powershell
# Windows PowerShell
$env:HORIZON_API_KEY = "your-fastmcp-gateway-api-key"
python deploy_to_fastmcp_gateway.py --name my-mcp-server --entrypoint main.py:mcp
```

The first run creates the server and later runs redeploy it.
It prints the server's URL when the deployment is live, typically within a few minutes.
Run it with `--dry-run` first to list exactly which files would be uploaded, without an API key.

| Option | Default |
| - | - |
| `--name` | The folder's name. 6 to 32 lowercase letters, numbers, or hyphens; it becomes part of the URL. |
| `--entrypoint` | `main.py`, `server.py`, or `app.py`, whichever exists. Add `:object` to name the server object. |
| `--dependencies` | `requirements.txt` or `pyproject.toml`, whichever exists. `auto` lets FastMCP Gateway find it. |
| `--org` | The only organization the key can use. Required if the key can use several. |
| `--dir` | The current folder. Use a subfolder for a repository with several servers. |

In a Git repository the archive holds files Git tracks plus new files `.gitignore` does not exclude, as they are on disk.
Outside Git it holds the folder minus virtual environments, caches, and build output.
It refuses `.env` files; set those values as environment variables on the server in FastMCP Gateway instead.
It respects `HTTPS_PROXY` and `NO_PROXY`.

## Deploy from GitHub Actions

The workflow has two parts:

1. Create the Horizon server one time (or run the command above once).
2. Build and deploy `main` and pull request commits from GitHub Actions.

## Create the server

Create the Horizon server before the first workflow runs.
This step needs a Horizon API key with the `write:projects` permission, the Horizon organization's slug, and a new server name.
The server name must contain 6 to 32 lowercase letters, numbers, or hyphens.
It must start and end with a letter or number.
It becomes part of the server's URL.

Run these commands from a shell that has `curl` and `jq`:

```sh
export HORIZON_API_KEY="your-horizon-api-key"
export HORIZON_ORGANIZATION_NAME="your-organization-slug"
export HORIZON_SERVER_NAME="your-server-name"

HORIZON_ORGANIZATION_ID="$(
  curl --fail-with-body --silent --show-error --get \
    --connect-timeout 10 \
    --max-time 60 \
    --header "Authorization: Bearer ${HORIZON_API_KEY}" \
    --data-urlencode "slug=${HORIZON_ORGANIZATION_NAME}" \
    "https://horizon.prefect.io/api/v0/me/organizations" \
  | jq -er '.items | if length == 1 then .[0].id else error("expected one organization") end'
)"

PROJECT_JSON="$(
  jq -n --arg server_name "${HORIZON_SERVER_NAME}" \
    '{kind: "hosted", slug: $server_name}' \
  | curl --fail-with-body --silent --show-error \
      --connect-timeout 10 \
      --max-time 60 \
      --request POST \
      --header "Authorization: Bearer ${HORIZON_API_KEY}" \
      --header 'Content-Type: application/json' \
      --data-binary @- \
      "https://horizon.prefect.io/api/v0/organizations/${HORIZON_ORGANIZATION_ID}/projects"
)"
HORIZON_PROJECT_ID="$(printf '%s' "$PROJECT_JSON" | jq -er '.id')"
printf 'HORIZON_ORGANIZATION_ID=%s\nHORIZON_PROJECT_ID=%s\n' \
  "$HORIZON_ORGANIZATION_ID" "$HORIZON_PROJECT_ID"
```

A successful request returns the new server and HTTP status `201`.
Keep `HORIZON_ORGANIZATION_ID`, `HORIZON_PROJECT_ID`, and `HORIZON_SERVER_NAME` for the next step.
For an existing server, use its organization and project IDs instead of creating another.

## Configure GitHub

In the repository on your enterprise (for example `https://<enterprise>.ghe.com/<org>/<repo>`),
open **Settings > Secrets and variables > Actions**.

Add one **secret**:

- `HORIZON_API_KEY`: the Horizon API key.

Add these **variables**:

- `HORIZON_ORGANIZATION_ID`: the organization's UUID from the lookup step.
- `HORIZON_PROJECT_ID`: the project's UUID from the creation response.
- `HORIZON_SERVER_NAME`: the server name. The workflow uses it as the prefix for preview URLs.

These variables are optional:

| Variable | Default | Use |
| - | - | - |
| `HORIZON_ENTRYPOINT` | `main.py:mcp` | The server file and object, relative to `HORIZON_SOURCE_DIR`. |
| `HORIZON_DEPENDENCY_PATH` | `requirements.txt` | The dependency file, relative to `HORIZON_SOURCE_DIR`. Set `auto` to let Horizon find it. |
| `HORIZON_SOURCE_DIR` | repository root | A subdirectory to deploy, for a repository that holds several servers. |

Copy `.github/workflows/deploy-to-horizon.yml` and `scripts/deploy-to-horizon.sh` into your repository.

The workflow uses GitHub-hosted `ubuntu-latest` runners and `actions/checkout@v4`.
If your enterprise policy allows only selected actions, allow `actions/checkout`, or replace that step with a `git fetch` of the commit.
A self-hosted runner works too if it has `git`, `curl`, `jq`, `tar`, and `gzip`, plus outbound HTTPS access to `horizon.prefect.io` and the upload URL.

## What the workflow does

| Event | Target | What happens |
| - | - | - |
| Push to `main` | `production` | Builds the pushed commit and deploys it to the server's stable URL. |
| Pull request into `main` opened, updated, or reopened | `pr-<number>` | Builds the pull request's head commit and deploys it to a preview URL, `<server-name>-pr-<number>`. |
| Pull request closed or merged | `pr-<number>` | Deletes the preview target. |

The job runs `scripts/deploy-to-horizon.sh`, which calls these operations under
`/api/v0/organizations/{organizationId}/projects/{projectId}`:

1. Archive the commit with `git archive`.
   Only files tracked in Git are included, so untracked `.env` files, virtual environments, and caches never leave the runner.
   Files carry the commit's timestamp, so the same commit always produces the same archive digest.
   The script refuses an archive that contains a committed `.env` file (`.env.example`, `.env.sample`, and `.env.template` are allowed),
   or that is missing the entrypoint or dependency file.
2. Find the target with `GET /targets/by-slug/{targetSlug}`.
   For a pull request's first run, create its preview with `POST /targets` (environment `preview`, lifecycle `ephemeral`).
3. Request a presigned upload with `POST /uploads/url`, sending the archive's size and SHA-256.
   Upload the archive bytes with `PUT`, sending exactly the headers Horizon returned and no Horizon credentials.
4. Create a version with `POST /versions` from the archive source, the entrypoint, and the dependency file.
   Poll `GET /versions/{versionId}` until it is `ready`.
5. Create a deployment with `POST /deployments` and poll `GET /deployments/{deploymentId}` until it `succeeded`.

The job succeeds only after the deployment succeeds.
It prints the serving URL, adds it to the job summary, and sets a `serving_url` step output.
It polls every five seconds, with a 20-minute build deadline and a 10-minute deployment deadline.
A failed or expired build, a failed or superseded deployment, an HTTP error, an unexpected status, or a timeout fails the job.
A failed job does not cancel a build or deployment that Horizon already accepted.
Use the logged version or deployment ID to look into failures in Horizon.

A workflow-level `concurrency` group runs one job per target at a time and lets a newer commit wait instead of cancelling a running upload.

## Security notes

- The API key is a repository secret, so anyone who can push a branch to this repository can run a preview with it.
  Pull requests from forks do not receive secrets, and the workflow skips them anyway.
  For stricter control, move the secret into a GitHub **environment** with required reviewers.
- The preview cleanup job runs the script from the base branch, not from the closed pull request.
- `actions/checkout` runs with `persist-credentials: false`, so the GitHub token is not left in the workspace that gets archived.
- Do not enable `set -x`; it prints the API key.
- Pin `actions/checkout` to a full commit SHA if your policy requires it.

## Compared with a Git source

Horizon's API can also build from a Git URL and commit SHA, cloning the repository itself.
Uploading an archive differs in these ways:

| | Git source | Archive upload (this example) |
| - | - | - |
| Source sent to Horizon | Git URL + commit SHA; Horizon clones it | Archive of the commit; the runner uploads it |
| Supported hosts | A fixed list of public Git hosts | Any host, including `ghe.com` and GitHub Enterprise Server |
| Repository token stored with Horizon | Required for private repositories | None |
| Inbound access to your Git host | Horizon's build servers clone from it | None |

## Local validation

Run the tests with a POSIX shell, `git`, `jq`, and Python 3.9 or later:

```sh
sh tests/deploy-to-horizon.test.sh
python -m unittest discover -s tests
```

The Python tests run the local deploy script against a stand-in FastMCP Gateway API on `127.0.0.1`.

The tests replace `curl`, `date`, and `sleep` with local mocks and run `git archive` against a throwaway repository.
They check every request body, that the uploaded bytes match the declared checksum and size,
that presigned headers pass through unchanged, and that the API key never reaches the upload URL or the job log.
They do not use credentials or contact Horizon.

For live validation, configure a disposable Horizon server, push to `main`, and open a pull request.
Confirm both URLs serve the tools, that a second commit on the pull request reuses its preview URL,
and that closing the pull request removes the preview.
