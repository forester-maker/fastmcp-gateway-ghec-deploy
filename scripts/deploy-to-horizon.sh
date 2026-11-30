#!/usr/bin/env sh
#
# Build and deploy this repository's FastMCP server on FastMCP Gateway (Horizon)
# from GitHub Actions, without Horizon ever reading the repository.
#
# The job packs the checked-out commit with `git archive`, uploads the archive
# to Horizon, builds a version from it, and deploys that version. Because the
# runner pushes source to Horizon, this works for repositories Horizon cannot
# reach: GitHub Enterprise Cloud with data residency (*.ghe.com), GitHub
# Enterprise Server, and organizations with an IP allow list.
#
# Events:
#   push to the production branch           -> deploy to the `production` target
#   pull_request (opened/synchronize/...)    -> deploy to a `pr-<number>` preview
#   pull_request closed                      -> delete the `pr-<number>` preview
#
# Never enable `set -x`: it would print the API key.

set -eu

: "${HORIZON_API_KEY:?Set the HORIZON_API_KEY repository secret.}"
: "${HORIZON_ORGANIZATION_ID:?Set the HORIZON_ORGANIZATION_ID repository variable.}"
: "${HORIZON_PROJECT_ID:?Set the HORIZON_PROJECT_ID repository variable.}"
: "${HORIZON_SERVER_NAME:?Set the HORIZON_SERVER_NAME repository variable.}"
: "${GITHUB_EVENT_NAME:?Run this script from GitHub Actions.}"
: "${GITHUB_EVENT_PATH:?Run this script from GitHub Actions.}"
: "${GITHUB_REPOSITORY:?Run this script from GitHub Actions.}"

# Build settings. HORIZON_DEPENDENCY_PATH=auto lets Horizon discover dependencies.
entrypoint="${HORIZON_ENTRYPOINT:-main.py:mcp}"
dependency_path="${HORIZON_DEPENDENCY_PATH:-requirements.txt}"
[ "$dependency_path" != auto ] || dependency_path=
source_dir="${HORIZON_SOURCE_DIR:-.}"
production_branch="${HORIZON_PRODUCTION_BRANCH:-main}"
max_archive_bytes=262144000

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

event_string() {
    jq -er "$1 | strings | select(length > 0)" "$GITHUB_EVENT_PATH" 2>/dev/null ||
        fail "The GitHub event payload is missing $1."
}

# Decide what to do from the event.
mode=deploy
case "$GITHUB_EVENT_NAME" in
    push)
        [ "${GITHUB_REF:-}" = "refs/heads/$production_branch" ] ||
            fail "Only pushes to $production_branch deploy to production."
        : "${GITHUB_SHA:?Run this script from GitHub Actions.}"
        target_slug=production
        commit_sha="$GITHUB_SHA"
        ;;
    pull_request)
        [ "$(event_string .pull_request.base.ref)" = "$production_branch" ] ||
            fail "Only pull requests targeting $production_branch deploy previews."
        head_repo="$(jq -r '.pull_request.head.repo.full_name // ""' "$GITHUB_EVENT_PATH")"
        [ "$head_repo" = "$GITHUB_REPOSITORY" ] ||
            fail 'Pull requests from forks cannot deploy previews.'
        pr_number="$(jq -er '.pull_request.number | numbers | select(. > 0)' "$GITHUB_EVENT_PATH" 2>/dev/null)" ||
            fail 'The GitHub event payload is missing .pull_request.number.'
        target_slug="pr-${pr_number}"
        commit_sha="$(event_string .pull_request.head.sha)"
        if [ "$(event_string .action)" = closed ]; then
            mode=remove
        fi
        ;;
    *) fail "Only pushes to $production_branch and same-repository pull requests can deploy." ;;
esac

jq -en --arg sha "$commit_sha" '$sha | test("^[a-fA-F0-9]{40}$")' >/dev/null ||
    fail 'The source commit must be a full 40-character Git SHA.'

api_url="https://horizon.prefect.io/api/v0/organizations/${HORIZON_ORGANIZATION_ID}/projects/${HORIZON_PROJECT_ID}"
work_dir="$(mktemp -d)"
trap 'rm -rf "$work_dir"' EXIT
trap 'exit 1' HUP INT TERM
response_file="$work_dir/response.json"
request_file="$work_dir/request.json"

api_request() {
    request_method="$1"
    request_path="$2"
    expected_status="${3:-}"
    set -- --silent --show-error \
        --connect-timeout 10 --max-time 60 \
        --request "$request_method" \
        --header "Authorization: Bearer ${HORIZON_API_KEY}" \
        --header 'Content-Type: application/json' \
        --output "$response_file" --write-out '%{http_code}' \
        "${api_url}${request_path}"
    if [ "$request_method" = POST ]; then
        set -- "$@" --data-binary "@$request_file"
    fi
    http_status="$(curl "$@")" || fail "$request_method $request_path failed before an HTTP response completed."
    if [ -n "$expected_status" ] && [ "$http_status" != "$expected_status" ]; then
        fail "$request_method $request_path returned HTTP $http_status; expected $expected_status."
    fi
}

response_string() {
    jq -er --arg field "$1" '.[$field] | strings | select(length > 0)' "$response_file" 2>/dev/null ||
        fail "Horizon returned an invalid response field: $1."
}

wait_for_resource() {
    deadline=$(( $(date +%s) + $3 ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
        api_request GET "/$1/$2" 200
        status="$(response_string status)"
        case "$1:$status" in
            versions:ready|deployments:succeeded) return ;;
            versions:building|deployments:queued|deployments:deploying) sleep 5 ;;
            versions:failed|versions:expired|deployments:failed|deployments:superseded)
                fail "$1/$2 $status. Inspect the build or deployment in Horizon."
                ;;
            *) fail "$1/$2 returned an unexpected status." ;;
        esac
    done
    fail "Timed out waiting for $1/$2."
}

# A closed pull request removes its preview target and stops.
if [ "$mode" = remove ]; then
    api_request GET "/targets/by-slug/$target_slug"
    case "$http_status" in
        200) ;;
        404)
            printf 'No preview target %s to remove.\n' "$target_slug"
            exit 0
            ;;
        *) fail "Target lookup returned HTTP $http_status." ;;
    esac
    [ "$(response_string environment)" = preview ] ||
        fail "Refusing to remove $target_slug because it is not a preview target."
    target_id="$(response_string id)"
    api_request DELETE "/targets/$target_id"
    case "$http_status" in
        204|404) printf 'Removed preview target %s.\n' "$target_slug" ;;
        *) fail "Preview target removal returned HTTP $http_status." ;;
    esac
    exit 0
fi

# Pack exactly the commit being deployed. `git archive` includes tracked files
# only, so untracked .env files, virtualenvs, and caches never leave the runner.
[ "$(git rev-parse HEAD 2>/dev/null)" = "$commit_sha" ] ||
    fail 'The checked-out commit does not match the commit to deploy.'
case "$source_dir" in
    . | ./) tree="$commit_sha" ;;
    *) tree="${commit_sha}:${source_dir#./}" ;;
esac
tar_file="$work_dir/source.tar"
archive="$tar_file.gz"
# Stamp files with the commit time so the same commit always produces the same
# archive digest, including for a subdirectory (Git 2.42+; older Git falls back).
commit_time="$(git show -s --format=%ct "$commit_sha")"
git archive --format=tar --mtime="@$commit_time" -o "$tar_file" "$tree" 2>/dev/null ||
    git archive --format=tar -o "$tar_file" "$tree" 2>/dev/null ||
    fail "Could not archive $source_dir at $commit_sha."
tar -tf "$tar_file" >"$work_dir/files.txt"
if grep -E '(^|/)\.env($|[./])' "$work_dir/files.txt" |
    grep -Evq '(^|/)\.env\.(example|sample|template)$'; then
    fail 'Refusing to upload an archive that contains an environment file.'
fi
grep -Fxq "${entrypoint%%:*}" "$work_dir/files.txt" ||
    fail "The entrypoint file ${entrypoint%%:*} is not in $source_dir."
if [ -n "$dependency_path" ]; then
    grep -Fxq "$dependency_path" "$work_dir/files.txt" ||
        fail "The dependency file $dependency_path is not in $source_dir."
fi
gzip -n "$tar_file"

size="$(wc -c <"$archive" | tr -d ' ')"
if command -v sha256sum >/dev/null 2>&1; then
    checksum="$(sha256sum "$archive" | cut -d ' ' -f 1)"
else
    checksum="$(shasum -a 256 "$archive" | cut -d ' ' -f 1)"
fi
[ "$size" -le "$max_archive_bytes" ] ||
    fail "The source archive is $size bytes; Horizon accepts at most $max_archive_bytes."

# Find the target, creating a preview target on a pull request's first run.
api_request GET "/targets/by-slug/$target_slug"
case "$http_status" in
    200) ;;
    404)
        [ "$target_slug" != production ] || fail 'The production target is missing. Create the Horizon project before running CI.'
        serving_slug="${HORIZON_SERVER_NAME}-${target_slug}"
        [ "${#serving_slug}" -le 63 ] || fail "The preview hostname $serving_slug is longer than 63 characters."
        jq -n --arg slug "$target_slug" --arg serving_slug "$serving_slug" '{
            slug: $slug,
            servingSlug: $serving_slug,
            environment: "preview",
            lifecycle: "ephemeral"
        }' >"$request_file"
        api_request POST /targets
        case "$http_status" in
            201) ;;
            409) api_request GET "/targets/by-slug/$target_slug" 200 ;;
            *) fail "Preview target creation returned HTTP $http_status." ;;
        esac
        ;;
    *) fail "Target lookup returned HTTP $http_status." ;;
esac
target_id="$(response_string id)"
serving_url="$(response_string servingUrl)"

# Upload the archive to the presigned URL Horizon returns.
jq -n --argjson size "$size" --arg checksum "$checksum" \
    '{sizeBytes: $size, checksumSha256: $checksum}' >"$request_file"
api_request POST /uploads/url 201
upload_file="$work_dir/upload.json"
cp "$response_file" "$upload_file"
upload_url="$(jq -er '.upload.url | strings | select(startswith("https://"))' "$upload_file" 2>/dev/null)" ||
    fail 'Horizon returned an invalid upload URL.'
jq -e '.source | objects | .kind == "archive"' "$upload_file" >/dev/null 2>&1 ||
    fail 'Horizon returned an invalid upload source.'
headers_file="$work_dir/upload-headers.txt"
jq -er '.upload.headers | objects
    | if any(to_entries[]; (.key + .value) | test("[\r\n]")) then error("bad header") else . end
    | to_entries | map("\(.key): \(.value)") | join("\n")' "$upload_file" >"$headers_file" 2>/dev/null ||
    fail 'Horizon returned invalid upload headers.'

upload_archive() {
    # Send the presigned headers unchanged and no Horizon credentials.
    # --upload-file sends a PUT without adding a Content-Type header.
    set -- --silent --show-error \
        --connect-timeout 10 --max-time 600 \
        --request PUT --upload-file "$archive" \
        --output "$work_dir/upload-response" --write-out '%{http_code}'
    while IFS= read -r header || [ -n "$header" ]; do
        [ -z "$header" ] || set -- "$@" --header "$header"
    done <"$headers_file"
    set -- "$@" "$upload_url"
    http_status="$(curl "$@")" || fail 'The archive upload failed before an HTTP response completed.'
    case "$http_status" in
        200|201|204) ;;
        *) fail "The archive upload returned HTTP $http_status." ;;
    esac
}
upload_archive
printf 'Uploaded %s bytes (sha256 %s) from %s.\n' "$size" "$checksum" "$commit_sha"

# Build a version from the uploaded archive, then deploy it.
jq -n --slurpfile upload "$upload_file" --arg entrypoint "$entrypoint" --arg dependency_path "$dependency_path" '{
    source: $upload[0].source,
    build: {
        entrypoint: $entrypoint,
        dependencyPath: (if $dependency_path == "" then null else $dependency_path end)
    }
}' >"$request_file"
api_request POST /versions 202
version_id="$(response_string id)"
printf 'Building version %s for target %s.\n' "$version_id" "$target_slug"
wait_for_resource versions "$version_id" 1200

jq -n --arg target_id "$target_id" --arg version_id "$version_id" '{
    targetId: $target_id,
    versionId: $version_id
}' >"$request_file"
api_request POST /deployments 202
deployment_id="$(response_string id)"
printf 'Waiting for deployment %s.\n' "$deployment_id"
wait_for_resource deployments "$deployment_id" 600
printf 'Deployed to %s\n' "$serving_url"

if [ -n "${GITHUB_OUTPUT:-}" ]; then
    printf 'serving_url=%s\n' "$serving_url" >>"$GITHUB_OUTPUT"
fi
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    printf '### FastMCP Gateway\n\n`%s` deployed `%s` to %s\n' \
        "$target_slug" "$commit_sha" "$serving_url" >>"$GITHUB_STEP_SUMMARY"
fi
