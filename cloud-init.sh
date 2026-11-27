#!/bin/bash
# First-boot setup for the Oracle VM: Docker, firewall, GlitchTip (+ Postgres, Valkey, Caddy).
# Oracle runs this once as root when the VM is created. Log: /var/log/glitchtip-setup.log
set -euxo pipefail
exec > /var/log/glitchtip-setup.log 2>&1
export DEBIAN_FRONTEND=noninteractive

# Oracle's Ubuntu image rejects everything except SSH; allow 80/443 before its REJECT rule.
n=$(iptables -L INPUT --line-numbers | awk '/REJECT/{print $1; exit}')
for port in 443 80; do
  if [ -n "$n" ]; then iptables -I INPUT "$n" -m state --state NEW -p tcp --dport "$port" -j ACCEPT
  else iptables -A INPUT -m state --state NEW -p tcp --dport "$port" -j ACCEPT; fi
done
netfilter-persistent save || true

apt-get update
apt-get install -y docker.io docker-compose-v2
systemctl enable --now docker

mkdir -p /opt/glitchtip && cd /opt/glitchtip
SECRET_KEY=$(openssl rand -hex 32)
PG_PASSWORD=$(openssl rand -hex 16)
PUBLIC_IP=$(curl -fsS --max-time 10 https://ifconfig.me || hostname -I | awk '{print $1}')

cat > .env <<EOF
SECRET_KEY=$SECRET_KEY
PG_PASSWORD=$PG_PASSWORD
GLITCHTIP_DOMAIN=http://$PUBLIC_IP
EOF
chmod 600 .env

# Based on https://glitchtip.com/assets/compose.sample.yml
cat > compose.yml <<'EOF'
x-environment: &default-environment
  DATABASE_URL: postgres://postgres:${PG_PASSWORD}@postgres:5432/postgres
  VALKEY_URL: redis://valkey:6379
  SECRET_KEY: ${SECRET_KEY}
  EMAIL_URL: consolemail://
  GLITCHTIP_DOMAIN: ${GLITCHTIP_DOMAIN}
  DEFAULT_FROM_EMAIL: glitchtip@localhost
  ENABLE_USER_REGISTRATION: "False" # only the first account can sign up
  ENABLE_ADMIN: "False"
  ENABLE_OPENAPI: "False"

services:
  postgres:
    image: postgres:18
    command: -c max_locks_per_transaction=512
    environment:
      POSTGRES_PASSWORD: ${PG_PASSWORD}
    restart: unless-stopped
    volumes:
      - pg-data:/var/lib/postgresql
  valkey:
    image: valkey/valkey:9
    restart: unless-stopped
  web:
    image: glitchtip/glitchtip:6
    depends_on: [postgres, valkey]
    environment:
      <<: *default-environment
      SERVER_ROLE: all_in_one
    restart: unless-stopped
    volumes:
      - uploads:/code/uploads
  caddy:
    image: caddy:2
    depends_on: [web]
    ports:
      - "80:80"
      - "443:443"
    restart: unless-stopped
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy-data:/data

volumes:
  pg-data:
  uploads:
  caddy-data:
EOF

# Plain HTTP on the IP for now. For HTTPS, replace ":80" with your domain and restart caddy.
cat > Caddyfile <<'EOF'
:80 {
  request_body {
    max_size 40MB
  }
  reverse_proxy web:8000
}
EOF

docker compose up -d
touch /opt/glitchtip/SETUP_DONE
