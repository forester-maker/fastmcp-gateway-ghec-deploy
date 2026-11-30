#!/usr/bin/env sh
#
# Offline tests for scripts/deploy-to-horizon.sh. curl, date, and sleep are
# replaced with local mocks; git, tar, and gzip run for real against a
# throwaway repository. No credentials are used and Horizon is never contacted.

set -eu

repo_dir="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
script="$repo_dir/scripts/deploy-to-horizon.sh"
test_dir="$(mktemp -d)"
trap 'rm -rf "$test_dir"' EXIT
trap 'exit 1' HUP INT TERM
mkdir "$test_dir/bin"

cat >"$test_dir/bin/curl" <<'MOCK'
#!/usr/bin/env sh
set -eu
mock_fail() {
    printf 'MOCK ERROR: %s\n' "$1" >&2
    exit 1
}
method=GET
url=
output=
data=
upload=
max_time=
authorized=false
: >"$MOCK_DIR/sent-headers"
while [ "$#" -gt 0 ]; do
    case "$1" in
        --silent|--show-error) shift ;;
        --connect-timeout) [ "$2" = 10 ] || mock_fail 'connection timeout'; shift 2 ;;
        --max-time) max_time="$2"; shift 2 ;;
        --write-out) [ "$2" = '%{http_code}' ] || mock_fail 'HTTP status output'; shift 2 ;;
        --request) method="$2"; shift 2 ;;
        --output) output="$2"; shift 2 ;;
        --data-binary) data="${2#@}"; shift 2 ;;
        --upload-file) upload="$2"; shift 2 ;;
        --header)
            case "$2" in
                "Authorization: Bearer $HORIZON_API_KEY") authorized=true ;;
                *"$HORIZON_API_KEY"*) mock_fail 'API key sent in an unexpected header' ;;
                *) printf '%s\n' "$2" >>"$MOCK_DIR/sent-headers" ;;
            esac
            shift 2
            ;;
        https://*) url="$1"; shift ;;
        *) mock_fail "unexpected curl argument: $1" ;;
    esac
done
IFS= read -r step <"$MOCK_DIR/step"
jq -e --argjson step "$step" '.[$step]' "$MOCK_DIR/requests.json" >"$MOCK_DIR/expected.json" ||
    mock_fail 'unexpected extra request'
printf '%s\n' "$((step + 1))" >"$MOCK_DIR/step"
base="https://horizon.prefect.io/api/v0/organizations/$HORIZON_ORGANIZATION_ID/projects/$HORIZON_PROJECT_ID"
if jq -e 'has("url")' "$MOCK_DIR/expected.json" >/dev/null; then
    # Presigned upload: no Horizon credentials, exact headers, exact bytes.
    jq -e --arg method "$method" --arg url "$url" '.method == $method and .url == $url' \
        "$MOCK_DIR/expected.json" >/dev/null || mock_fail 'unexpected upload method or URL'
    [ "$authorized" = false ] || mock_fail 'Horizon credentials sent to the upload URL'
    [ "$max_time" = 600 ] || mock_fail 'upload timeout'
    [ -f "$upload" ] || mock_fail 'missing upload file'
    [ -z "$data" ] || mock_fail 'upload must not use --data-binary'
    jq -r '.headers[]' "$MOCK_DIR/expected.json" | sort >"$MOCK_DIR/want-headers"
    sort "$MOCK_DIR/sent-headers" >"$MOCK_DIR/got-headers"
    cmp -s "$MOCK_DIR/want-headers" "$MOCK_DIR/got-headers" || mock_fail 'upload headers changed'
    [ "$(shasum -a 256 "$upload" | cut -d ' ' -f 1)" = "$EXPECTED_CHECKSUM" ] ||
        mock_fail 'uploaded bytes do not match the declared checksum'
    [ "$(wc -c <"$upload" | tr -d ' ')" = "$EXPECTED_SIZE" ] ||
        mock_fail 'uploaded size does not match the declared size'
    tar -tzf "$upload" >/dev/null 2>&1 || mock_fail 'upload is not a gzipped tarball'
else
    [ "$authorized" = true ] || mock_fail 'missing bearer authentication'
    [ "$max_time" = 60 ] || mock_fail 'request timeout'
    [ -z "$upload" ] || mock_fail 'unexpected upload file'
    jq -e --arg method "$method" --arg url "$url" --arg base "$base" \
        '.method == $method and ($base + .path) == $url' "$MOCK_DIR/expected.json" >/dev/null ||
        mock_fail "unexpected HTTP method or URL: $method $url"
    if [ "$method" = POST ]; then
        [ -f "$data" ] || mock_fail 'missing JSON payload file'
        jq -e --slurpfile actual "$data" '.payload == $actual[0]' "$MOCK_DIR/expected.json" >/dev/null ||
            mock_fail "unexpected JSON request body: $(cat "$data")"
    else
        [ -z "$data" ] || mock_fail 'unexpected request body'
    fi
fi
exit_code="$(jq -r '.exit // 0' "$MOCK_DIR/expected.json")"
[ "$exit_code" = 0 ] || exit "$exit_code"
if jq -e 'has("raw")' "$MOCK_DIR/expected.json" >/dev/null; then
    jq -r '.raw' "$MOCK_DIR/expected.json" >"$output"
else
    jq '.body // {}' "$MOCK_DIR/expected.json" >"$output"
fi
jq -r '.code // 200' "$MOCK_DIR/expected.json"
MOCK

cat >"$test_dir/bin/date" <<'MOCK'
#!/usr/bin/env sh
set -eu
[ "$1" = +%s ]
IFS= read -r clock <"$MOCK_DIR/clock"
printf '%s\n' "$clock"
MOCK

cat >"$test_dir/bin/sleep" <<'MOCK'
#!/usr/bin/env sh
set -eu
[ "$1" = 5 ]
IFS= read -r clock <"$MOCK_DIR/clock"
printf '%s\n' "$((clock + MOCK_CLOCK_STEP))" >"$MOCK_DIR/clock"
MOCK
chmod +x "$test_dir/bin/curl" "$test_dir/bin/date" "$test_dir/bin/sleep"

# A throwaway repository with a server at the root and another in a subdirectory.
src="$test_dir/src"
mkdir -p "$src/servers/search"
printf 'from fastmcp import FastMCP\nmcp = FastMCP("t")\n' >"$src/main.py"
printf 'fastmcp==3.*\n' >"$src/requirements.txt"
printf 'from fastmcp import FastMCP\nserver = FastMCP("c")\n' >"$src/servers/search/server.py"
printf 'fastmcp==3.*\n' >"$src/servers/search/pyproject.toml"
printf 'SECRET=1\n' >"$src/.env"
printf 'SECRET=\n' >"$src/.env.example"
printf '.env\n' >"$src/.gitignore"
git -C "$src" init -q
git -C "$src" -c user.name=t -c user.email=t@example.com add -A
git -C "$src" -c user.name=t -c user.email=t@example.com commit -qm init
sha="$(git -C "$src" rev-parse HEAD)"

expected_archive() {
    git -C "$src" archive --format=tar --mtime="@$(git -C "$src" show -s --format=%ct "$sha")" \
        -o "$test_dir/expected.tar" "$1"
    gzip -n -f "$test_dir/expected.tar"
    EXPECTED_SIZE="$(wc -c <"$test_dir/expected.tar.gz" | tr -d ' ')"
    EXPECTED_CHECKSUM="$(shasum -a 256 "$test_dir/expected.tar.gz" | cut -d ' ' -f 1)"
    export EXPECTED_SIZE EXPECTED_CHECKSUM
}

PATH="$test_dir/bin:$PATH"
export PATH
export HORIZON_API_KEY=test-api-key
export HORIZON_ORGANIZATION_ID=00000000-0000-4000-8000-000000000001
export HORIZON_PROJECT_ID=00000000-0000-4000-8000-000000000002
export HORIZON_SERVER_NAME=example-server
export GITHUB_REPOSITORY=acme/example-mcp
export GITHUB_EVENT_NAME=push
export GITHUB_REF=refs/heads/main
export GITHUB_SHA="$sha"
export MOCK_CLOCK_STEP=5
export EXPECT_ENTRYPOINT=main.py:mcp
export EXPECT_DEPENDENCY=requirements.txt
unset HORIZON_ENTRYPOINT HORIZON_DEPENDENCY_PATH HORIZON_SOURCE_DIR HORIZON_PRODUCTION_BRANCH
unset GITHUB_OUTPUT GITHUB_STEP_SUMMARY
expected_archive "$sha"
passed=0

# write_pr_event ACTION [BASE_REF] [HEAD_REPO] [HEAD_SHA]
write_pr_event() {
    jq -n --arg action "$1" --arg base "${2:-main}" --arg repo "${3-acme/example-mcp}" --arg sha "${4:-$sha}" '{
        action: $action,
        pull_request: {
            number: 42,
            base: {ref: $base},
            head: {sha: $sha, repo: (if $repo == "" then null else {full_name: $repo} end)}
        }
    }' >"$test_dir/event.json"
}
printf '{}\n' >"$test_dir/event.json"
export GITHUB_EVENT_PATH="$test_dir/event.json"

run_case() {
    name="$1"
    expected_exit="$2"
    expected_message="$3"
    MOCK_DIR="$test_dir/$name"
    export MOCK_DIR
    mkdir "$MOCK_DIR"
    printf '0\n' >"$MOCK_DIR/step"
    printf '0\n' >"$MOCK_DIR/clock"
    jq -n '
        "00000000-0000-4000-8000-000000000003" as $target_id |
        "00000000-0000-4000-8000-000000000004" as $version_id |
        "00000000-0000-4000-8000-000000000005" as $deployment_id |
        "https://uploads.example.com/source.tar.gz?X-Amz-Signature=abc" as $upload_url |
        (if env.GITHUB_EVENT_NAME == "pull_request" then "pr-42" else "production" end) as $slug |
        (if $slug == "production" then "production" else "preview" end) as $environment |
        {id: $target_id, environment: $environment, servingUrl: "https://example-server.example.com/mcp"} as $target |
        {method: "GET", path: ("/targets/by-slug/" + $slug), body: $target} as $lookup |
        {method: "POST", path: "/targets", code: 201, body: $target, payload: {
            slug: $slug, servingSlug: ("example-server-" + $slug), environment: "preview", lifecycle: "ephemeral"
        }} as $create_target |
        {kind: "archive", checksumSha256: env.EXPECTED_CHECKSUM} as $source |
        {method: "POST", path: "/uploads/url", code: 201, payload: {
            sizeBytes: (env.EXPECTED_SIZE | tonumber), checksumSha256: env.EXPECTED_CHECKSUM
        }, body: {
            source: $source,
            upload: {url: $upload_url, headers: {
                "x-amz-checksum-sha256": "base64digest==",
                "x-amz-sdk-checksum-algorithm": "SHA256"
            }},
            expiresAt: "2026-12-01T00:00:00Z"
        }} as $presign |
        {method: "PUT", url: $upload_url, code: 200,
         headers: ["x-amz-checksum-sha256: base64digest==", "x-amz-sdk-checksum-algorithm: SHA256"]} as $put |
        {method: "POST", path: "/versions", code: 202, body: {id: $version_id}, payload: {
            source: $source,
            build: {
                entrypoint: env.EXPECT_ENTRYPOINT,
                dependencyPath: (if env.EXPECT_DEPENDENCY == "" then null else env.EXPECT_DEPENDENCY end)
            }
        }} as $version |
        {method: "GET", path: ("/versions/" + $version_id), body: {status: "ready"}} as $ready |
        {method: "POST", path: "/deployments", code: 202, body: {id: $deployment_id}, payload: {
            targetId: $target_id, versionId: $version_id
        }} as $deploy |
        {method: "GET", path: ("/deployments/" + $deployment_id), body: {status: "succeeded"}} as $succeeded |
        {method: "DELETE", path: ("/targets/" + $target_id), code: 204} as $delete |
        '"$4" >"$MOCK_DIR/requests.json"
    actual_exit=0
    (cd "$src" && sh "$script") >"$MOCK_DIR/output" 2>&1 || actual_exit="$?"
    result=0
    [ "$actual_exit" -eq 0 ] || result=1
    if [ "$result" -ne "$expected_exit" ] ||
        ! grep -F "$expected_message" "$MOCK_DIR/output" >/dev/null ||
        grep -F 'MOCK ERROR:' "$MOCK_DIR/output" >/dev/null ||
        grep -E 'test-api-key' "$MOCK_DIR/output" >/dev/null; then
        printf 'FAIL: %s (exit %s, expected %s)\n' "$name" "$actual_exit" "$expected_exit" >&2
        cat "$MOCK_DIR/output" >&2
        exit 1
    fi
    IFS= read -r consumed <"$MOCK_DIR/step"
    [ "$consumed" -eq "$(jq length "$MOCK_DIR/requests.json")" ] || {
        printf 'FAIL: %s did not consume its expected requests\n' "$name" >&2
        exit 1
    }
    passed=$((passed + 1))
    printf 'PASS: %s\n' "$name"
}

ok='$lookup, $presign, $put, $version, $ready, $deploy, $succeeded'
success='Deployed to https://example-server.example.com/mcp'

# Production deploys.
run_case production "0" "$success" "[$ok]"
run_case polling 0 "$success" '[$lookup, $presign, $put, $version, ($ready | .body.status = "building"), $ready, $deploy, ($succeeded | .body.status = "queued"), ($succeeded | .body.status = "deploying"), $succeeded]'
run_case production-missing 1 'production target is missing' '[$lookup | .code = 404]'
run_case unauthorized 1 'HTTP 401' '[$lookup | .code = 401]'
run_case transport-timeout 1 'failed before an HTTP response completed' '[$lookup | .exit = 28]'

# Archive upload.
run_case presign-rejected 1 'HTTP 400' '[$lookup, ($presign | .code = 400)]'
run_case presign-bad-url 1 'invalid upload URL' '[$lookup, ($presign | .body.upload.url = "http://insecure.example.com/x")]'
run_case presign-bad-headers 1 'invalid upload headers' '[$lookup, ($presign | .body.upload.headers = {"x-evil": "a\r\nInjected: 1"})]'
run_case presign-no-headers 0 "$success" '[$lookup, ($presign | .body.upload.headers = {}), ($put | .headers = []), $version, $ready, $deploy, $succeeded]'
run_case upload-forbidden 1 'archive upload returned HTTP 403' '[$lookup, $presign, ($put | .code = 403)]'
run_case upload-timeout 1 'archive upload failed before an HTTP response' '[$lookup, $presign, ($put | .exit = 28)]'

# Builds and deployments.
run_case version-failed 1 'failed. Inspect' '[$lookup, $presign, $put, $version, ($ready | .body.status = "failed")]'
run_case version-expired 1 'expired. Inspect' '[$lookup, $presign, $put, $version, ($ready | .body.status = "expired")]'
run_case version-unknown-status 1 'unexpected status' '[$lookup, $presign, $put, $version, ($ready | .body.status = "unknown")]'
run_case version-invalid-json 1 'invalid response field: id' '[$lookup, $presign, $put, ($version | .raw = "not json")]'
run_case deployment-superseded 1 'superseded. Inspect' '[$lookup, $presign, $put, $version, $ready, $deploy, ($succeeded | .body.status = "superseded")]'
export MOCK_CLOCK_STEP=1200
run_case version-timeout 1 'Timed out waiting for versions/' '[$lookup, $presign, $put, $version, ($ready | .body.status = "building")]'
export MOCK_CLOCK_STEP=5

# Build settings and archive contents.
export HORIZON_DEPENDENCY_PATH=auto
export EXPECT_DEPENDENCY=
run_case auto-dependencies 0 "$success" "[$ok]"
# GitHub passes unset repository variables as empty strings.
export HORIZON_DEPENDENCY_PATH= HORIZON_ENTRYPOINT= HORIZON_SOURCE_DIR=
export EXPECT_DEPENDENCY=requirements.txt
run_case empty-variables-use-defaults 0 "$success" "[$ok]"
unset HORIZON_ENTRYPOINT HORIZON_SOURCE_DIR
export HORIZON_DEPENDENCY_PATH=missing.txt
run_case dependency-missing 1 'dependency file missing.txt is not in' '[]'
unset HORIZON_DEPENDENCY_PATH
export EXPECT_DEPENDENCY=requirements.txt
export HORIZON_ENTRYPOINT=nope.py:mcp
run_case entrypoint-missing 1 'entrypoint file nope.py is not in' '[]'
export HORIZON_SOURCE_DIR=servers/search
export HORIZON_ENTRYPOINT=server.py:server
export HORIZON_DEPENDENCY_PATH=pyproject.toml
export EXPECT_ENTRYPOINT=server.py:server
export EXPECT_DEPENDENCY=pyproject.toml
expected_archive "$sha:servers/search"
run_case subdirectory 0 "$success" "[$ok]"
unset HORIZON_SOURCE_DIR HORIZON_ENTRYPOINT HORIZON_DEPENDENCY_PATH
export EXPECT_ENTRYPOINT=main.py:mcp
export EXPECT_DEPENDENCY=requirements.txt
expected_archive "$sha"
tar -tzf "$test_dir/expected.tar.gz" | grep -Fxq .env && { echo 'FAIL: untracked .env was archived' >&2; exit 1; }
printf 'PASS: ignored-env-file-excluded\n'
passed=$((passed + 1))
tar -tzf "$test_dir/expected.tar.gz" | grep -Fxq .env.example || { echo 'FAIL: .env.example missing' >&2; exit 1; }
printf 'PASS: env-example-allowed\n'
passed=$((passed + 1))

# The same subdirectory archived twice, seconds apart, has the same digest.
first="$(cd "$src" && git archive --format=tar --mtime="@$(git show -s --format=%ct "$sha")" "$sha:servers/search" | shasum -a 256)"
second="$(cd "$src" && /bin/sleep 2 && git archive --format=tar --mtime="@$(git show -s --format=%ct "$sha")" "$sha:servers/search" | shasum -a 256)"
[ "$first" = "$second" ] || { echo 'FAIL: subdirectory archive is not deterministic' >&2; exit 1; }
printf 'PASS: deterministic-subdirectory-archive\n'
passed=$((passed + 1))

git -C "$src" -c user.name=t -c user.email=t@example.com add -f .env
git -C "$src" -c user.name=t -c user.email=t@example.com commit -qm 'commit env'
env_sha="$(git -C "$src" rev-parse HEAD)"
export GITHUB_SHA="$env_sha"
run_case committed-env-rejected 1 'contains an environment file' '[]'
git -C "$src" -c user.name=t -c user.email=t@example.com reset -q --hard "$sha"
export GITHUB_SHA="$sha"
export GITHUB_SHA=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
run_case checkout-mismatch 1 'checked-out commit does not match' '[]'
export GITHUB_SHA=abcdef
run_case short-sha-rejected 1 'full 40-character Git SHA' '[]'
export GITHUB_SHA="$sha"

# Event filtering.
export GITHUB_REF=refs/heads/feature
run_case non-main-push-rejected 1 'Only pushes to main' '[]'
export GITHUB_REF=refs/heads/main
export GITHUB_EVENT_NAME=workflow_dispatch
run_case other-event-rejected 1 'same-repository pull requests' '[]'

# Pull request previews.
export GITHUB_EVENT_NAME=pull_request
write_pr_event opened
run_case preview-create 0 "$success" '[($lookup | .code = 404), $create_target, $presign, $put, $version, $ready, $deploy, $succeeded]'
write_pr_event synchronize
run_case preview-reuse 0 "$success" "[$ok]"
run_case preview-create-race 0 "$success" '[($lookup | .code = 404), ($create_target | .code = 409), $lookup, $presign, $put, $version, $ready, $deploy, $succeeded]'
run_case preview-create-error 1 'HTTP 422' '[($lookup | .code = 404), ($create_target | .code = 422)]'
write_pr_event opened main someone/fork
run_case fork-rejected 1 'forks cannot deploy previews' '[]'
write_pr_event opened main ''
run_case deleted-fork-rejected 1 'forks cannot deploy previews' '[]'
write_pr_event opened release
run_case non-main-pr-rejected 1 'Only pull requests targeting main' '[]'

# Closing a pull request removes its preview.
write_pr_event closed
run_case preview-remove 0 'Removed preview target pr-42' '[$lookup, $delete]'
run_case preview-remove-missing 0 'No preview target pr-42 to remove' '[$lookup | .code = 404]'
run_case preview-remove-gone 0 'Removed preview target pr-42' '[$lookup, ($delete | .code = 404)]'
run_case preview-remove-error 1 'removal returned HTTP 409' '[$lookup, ($delete | .code = 409)]'
run_case preview-remove-guard 1 'not a preview target' '[($lookup | .body.environment = "production")]'

export GITHUB_EVENT_NAME=push
export HORIZON_PROJECT_ID=
run_case missing-project-id 1 'Set the HORIZON_PROJECT_ID' '[]'
printf '%s tests passed.\n' "$passed"
