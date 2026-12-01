#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname -- "${BASH_SOURCE[0]}")/.."

if [[ -e .env || -L .env ]]; then
  echo "An .env already exists. Use docker compose to manage this deployment." >&2
  exit 1
fi
for command in docker openssl ip sudo; do
  command -v "$command" >/dev/null || { echo "Install $command before running setup." >&2; exit 1; }
done
sudo -v
sudo docker compose version

printf '\nIPv4 addresses on this VM:\n'
ip -br -4 address show up
read -r -p "Private LAN IPv4 address to use for RMM: " rmm_ip
if [[ ! "$rmm_ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ || "$rmm_ip" == 127.* || "$rmm_ip" == 0.0.0.0 ]] ||
   ! ip -o -4 address show up | awk -v ip="$rmm_ip" '{ split($4, address, "/"); if (address[1] == ip) found = 1 } END { exit !found }'; then
  echo "Choose a non-loopback IPv4 address already assigned to this VM." >&2
  exit 1
fi

echo "Use a DHCP reservation or a static IP so Windows agents can keep reaching this address."
rmm_db_secret=$(openssl rand -hex 32)
rmm_django_secret=$(openssl rand -hex 32)
(
  umask 077
  set -C
  printf 'POSTGRES_PASSWORD=%s\nDJANGO_SECRET_KEY=%s\nRMM_PROXY_HOSTNAME=\nRMM_HTTP_LAN_IP=%s\nRMM_BIND_IP=%s\n' \
    "$rmm_db_secret" "$rmm_django_secret" "$rmm_ip" "$rmm_ip" > .env
)

sudo docker compose up -d --build
for attempt in {1..30}; do
  if sudo docker compose exec -T web python -c 'from urllib.request import urlopen; urlopen("http://localhost:8000/sign-in/", timeout=2).close()' </dev/null >/dev/null 2>&1; then
    sudo docker compose exec web python manage.py createsuperuser
    printf '\nOpen http://%s:8000/ from a PC on your LAN.\n' "$rmm_ip"
    exit 0
  fi
  sleep 2
done

echo "The web container did not become ready. Check: sudo docker compose logs --tail=50 web" >&2
exit 1
