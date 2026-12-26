#!/bin/sh
set -euC
umask 077
cd "$(dirname "$0")/.."
if [ -e .env ] || [ -L .env ]; then
    echo '.env уже существует. Файл не изменён.' >&2
    exit 1
fi
password=$(openssl rand -hex 32)
while IFS= read -r line; do
    case "$line" in
        POSTGRES_PASSWORD=) printf 'POSTGRES_PASSWORD=%s\n' "$password" ;;
        *) printf '%s\n' "$line" ;;
    esac
done < .env.example > .env
echo 'Создан .env с правами 600 и случайным паролем PostgreSQL.'
