#!/usr/bin/env bash
set -euo pipefail
umask 077

revision=${1:?expected the Git commit}
deploy_dir=${2:?expected the directory of compose.prod.yml and .env}
if [[ ! "$revision" =~ ^[0-9a-f]{40}$ || "$deploy_dir" != /* ]]; then
  echo "Expected a full commit SHA and absolute deployment path." >&2
  exit 1
fi
cd "$deploy_dir"
if [[ ! -f compose.prod.yml || ! -f .env ]]; then
  echo "compose.prod.yml and .env are required in $deploy_dir." >&2
  exit 1
fi

deploy_dir=$(pwd -P)
state="$deploy_dir/.ottugi-deploy"
mkdir -p "$state/backups"
exec 9>"$state/deploy.lock"
flock -w 120 9
work=$(mktemp -d "$state/work.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
compose=(docker compose --project-directory "$deploy_dir" --env-file "$deploy_dir/.env" -f "$deploy_dir/compose.prod.yml")

repo="$state/source.git"
upstream=https://github.com/Yanggochi2/backend.git
if [[ ! -f "$repo/HEAD" ]]; then
  git init --bare --quiet "$repo"
fi

main_tip_is_current() {
  GIT_TERMINAL_PROMPT=0 git -C "$repo" fetch --quiet --depth=1 --no-tags "$upstream" refs/heads/main || return 2
  [[ $(git -C "$repo" rev-parse FETCH_HEAD) == "$revision" ]]
}

# A slower CI run must not overwrite a newer commit that reached main during the run.
require_current_main() {
  local status=0
  main_tip_is_current || status=$?
  if ((status == 1)); then
    echo "Skipped $revision because main has moved."
    exit 0
  elif ((status != 0)); then
    echo "Could not verify the current GitHub main commit." >&2
    exit 1
  fi
}

healthy() {
  local expected=$1 container
  container=$("${compose[@]}" ps -q backend) || return 1
  [[ -n "$container" && $(docker inspect --format '{{.Image}}' "$container") == "$expected" ]] || return 1
  timeout 8 docker exec "$container" python -c '
from urllib.request import urlopen
from sqlalchemy import text
from app.persistence.db import engine

with urlopen("http://127.0.0.1:8000/openapi.json", timeout=4) as response:
    assert response.status == 200
with engine.connect() as connection:
    connection.execute(text("SELECT 1"))
' >/dev/null 2>&1
}

wait_healthy() {
  local expected=$1
  for _ in {1..24}; do
    healthy "$expected" && return 0
    sleep 3
  done
  return 1
}

start_backend() {
  printf 'services:\n  backend:\n    image: %s\n    pull_policy: never\n' "$1" > "$work/release.yml" || return 1
  "${compose[@]}" -f "$work/release.yml" up -d --no-deps --no-build --pull never --force-recreate backend
}

require_current_main
previous_container=$("${compose[@]}" ps -aq backend)
if [[ ! "$previous_container" =~ ^[a-f0-9]{12,64}$ ]]; then
  echo "Expected one existing Compose backend container to roll back to." >&2
  exit 1
fi
previous_image=$(docker inspect --format '{{.Image}}' "$previous_container")
image="ottugi-backend:$revision"
rollback_image=ottugi-backend:rollback
previous_revision=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$previous_image")
if [[ "$previous_revision" == "$revision" ]] && healthy "$previous_image"; then
  echo "Backend is already healthy at $revision."
  exit 0
fi

# Keep the running image available even if a rebuild replaces its commit tag.
docker tag "$previous_image" "$rollback_image"
mkdir "$work/source"
# Keep Git file modes so the non-root Docker user can read sources even with umask 077.
git -C "$repo" archive "$revision" | tar -xp -C "$work/source"
timeout 900 docker build --label "org.opencontainers.image.revision=$revision" -t "$image" "$work/source"
new_image=$(docker image inspect --format '{{.Id}}' "$image")
require_current_main

backup="$state/backups/$(date -u +%Y%m%dT%H%M%SZ)-${revision:0:12}.dump"
# PostgreSQL credentials are read inside the running container.
# shellcheck disable=SC2016
timeout 180 "${compose[@]}" exec -T postgres sh -ec 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$work/predeploy.dump"
"${compose[@]}" exec -T postgres pg_restore --list < "$work/predeploy.dump" >/dev/null
mv -- "$work/predeploy.dump" "$backup"
echo "PostgreSQL backup: $backup"

if start_backend "$image" && wait_healthy "$new_image" && docker tag "$image" ottugi-backend:latest; then
  echo "Backend deployed and healthy at $revision."
  exit 0
fi

echo "Backend deployment failed. Restoring the previous image." >&2
if start_backend "$rollback_image" && wait_healthy "$previous_image"; then
  echo "Previous backend image is healthy." >&2
else
  echo "Previous image did not recover. Inspect Compose logs. Backup: $backup" >&2
fi
exit 1
