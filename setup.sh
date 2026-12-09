#!/bin/sh
set -eu
cd -P "$(dirname "$0")"
umask 077
mode=--setup
accounts=3
while [ "$#" -gt 0 ]; do
    case "$1" in
        --qr|--check) mode=$1 ;;
        --accounts)
            shift
            case "${1:-}" in 1|2|3) accounts=$1 ;; *) echo "Choose 1, 2, or 3 accounts." >&2; exit 2 ;; esac ;;
        *) echo "Usage: ./setup.sh [--qr | --check] [--accounts 1|2|3]" >&2; exit 2 ;;
    esac
    shift
done
docker compose version >/dev/null
if [ "$mode" != --check ]; then
    mkdir -p data sessions backups
    if [ ! -e .env ]; then
        project_id=$(printf '%s' "$PWD" | cksum)
        project_name=${COMPOSE_PROJECT_NAME:-telegram-file-search-${project_id%% *}}
        case "$project_name" in
            -*|_*|*[!0-9a-z_-]*) echo "COMPOSE_PROJECT_NAME must be a valid Compose project name." >&2; exit 1 ;;
        esac
        (set -C; {
            cat .env.example
            printf '\nAPP_UID=%s\nAPP_GID=%s\nCOMPOSE_PROJECT_NAME=%s\n' "$(id -u)" "$(id -g)" "$project_name"
        } > .env)
    fi
fi
if [ ! -f .env ]; then
    echo "Missing .env. Run ./setup.sh first." >&2
    exit 1
fi
check_checkout() {
    containers=$(docker compose ps --all -q bot)
    for container in $containers; do
        checkout=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$container")
        if [ "$checkout" != "$PWD" ]; then
            echo "That Compose project already belongs to a different checkout. Set a unique COMPOSE_PROJECT_NAME in .env and retry." >&2
            exit 1
        fi
    done
    running=$(docker compose ps --status running -q bot)
    if [ -n "$running" ]; then
        echo "Stop this checkout's bot with docker compose stop bot before checking or changing its session files." >&2
        exit 1
    fi
    running=$(docker ps -q --filter "label=com.docker.compose.project.working_dir=$PWD" +        --filter "label=com.docker.compose.service=bot")
    if [ -n "$running" ]; then
        echo "This checkout has a bot running under another Compose project name. Stop that service before changing its session files." >&2
        exit 1
    fi
}
check_checkout
docker compose run --build --rm --no-deps -v "$PWD:/setup" bot python -m scripts.login "$mode" --accounts "$accounts"
if [ "$mode" != --check ]; then
    check_checkout
    docker compose up -d --wait bot
fi
