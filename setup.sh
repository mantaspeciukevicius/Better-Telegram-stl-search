#!/bin/sh
set -eu
cd "$(dirname "$0")"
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
        (set -C; { cat .env.example; printf '\nAPP_UID=%s\nAPP_GID=%s\n' "$(id -u)" "$(id -g)"; } > .env)
    fi
fi
if [ ! -f .env ]; then
    echo "Missing .env. Run ./setup.sh first." >&2
    exit 1
fi
if [ -n "$(docker compose ps --status running -q bot)" ]; then
    echo "Stop the bot with docker compose stop bot before checking or changing its session files." >&2
    exit 1
fi
docker compose run --build --rm --no-deps -v "$PWD:/setup" bot python -m scripts.login "$mode" --accounts "$accounts"
if [ "$mode" != --check ]; then
    docker compose up -d --wait bot
fi
