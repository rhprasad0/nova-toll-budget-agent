#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 || -z "${SUDO_USER:-}" ]]; then
  echo "run as: sudo factory/sandbox/setup.sh" >&2
  exit 1
fi
here="$(cd "$(dirname "$0")" && pwd)"
owner="$SUDO_USER"
owner_home="$(getent passwd "$owner" | cut -d: -f6)"
state="$owner_home/.local/state/factory-sandbox"
read_token="$owner_home/.config/factory/github-read-token"
write_token="$owner_home/.config/factory/github-write-token"
phoenix="$owner_home/.config/factory/phoenix.env"
models="$owner_home/.config/factory/models.env"
factory_env="$owner_home/.config/factory/factory.env"
toolchain="$(sed -n '1s/^FROM //p' "$here/Dockerfile")"
declare -A ports=([factory-read]=18080 [factory-write]=18081 [factory-corpus]=18082)

if [[ ! -s "$read_token" ]]; then
  echo "missing $read_token: a fine-grained PAT for this repository with read-only" >&2
  echo "contents, issues and pull requests, mode 0600" >&2
  exit 1
fi
push_token="$(tr -d '[:space:]' <"$write_token" 2>/dev/null || true)"
if [[ -z "$push_token" ]]; then
  echo "missing $write_token: a fine-grained PAT for this repository with read and" >&2
  echo "write contents and no other permission, mode 0600" >&2
  exit 1
fi

phoenix_endpoint="$(sed -n 's/^PHOENIX_ENDPOINT=//p' "$phoenix" 2>/dev/null || true)"
phoenix_endpoint="${phoenix_endpoint%/}"
phoenix_key="$(sed -n 's/^PHOENIX_API_KEY=//p' "$phoenix" 2>/dev/null || true)"
if [[ "$phoenix_endpoint" != https://* || -z "$phoenix_key" ]]; then
  echo "missing $phoenix: PHOENIX_ENDPOINT=<url from terraform output phoenix in infra/>" >&2
  echo "and PHOENIX_API_KEY=<a Phoenix system API key>, mode 0600" >&2
  exit 1
fi

openai_key="$(sed -n 's/^OPENAI_API_KEY=//p' "$models" 2>/dev/null || true)"
anthropic_key="$(sed -n 's/^ANTHROPIC_API_KEY=//p' "$models" 2>/dev/null || true)"
if [[ -z "$openai_key" || -z "$anthropic_key" ]]; then
  echo "missing $models: OPENAI_API_KEY=<key> and ANTHROPIC_API_KEY=<key>, each used" >&2
  echo "only by the factory and with a low spending limit, mode 0600" >&2
  exit 1
fi

exa_key="$(sed -n 's/^EXA_API_KEY=//p' "$models" 2>/dev/null || true)"
if [[ -z "$exa_key" ]]; then
  echo "missing EXA_API_KEY=<key> in $models, used only by the corpus proxy" >&2
  exit 1
fi
trust_anchor="$(sed -n 's/^FACTORY_TRUST_ANCHOR_ARN=//p' "$factory_env" 2>/dev/null || true)"
profile="$(sed -n 's/^FACTORY_PROFILE_ARN=//p' "$factory_env" 2>/dev/null || true)"
if [[ -z "$trust_anchor" || -z "$profile" ]]; then
  echo "missing $factory_env: FACTORY_TRUST_ANCHOR_ARN and FACTORY_PROFILE_ARN from" >&2
  echo "terraform output factory in infra/" >&2
  exit 1
fi

as_owner() { sudo -u "$owner" -H "$@"; }
as_user() {
  local user="$1" uid
  shift
  uid="$(id -u "$user")"
  sudo -u "$user" -H env XDG_RUNTIME_DIR="/run/user/$uid" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
    DOCKER_HOST="unix:///run/user/$uid/docker.sock" "$@"
}
subuids() { awk -F: -v user="$1" '$1 == user { printf "%s-%s", $2, $2 + $3 - 1 }' /etc/subuid; }

apt-get update -qq
apt-get install -y -qq uidmap passt jq nftables util-linux >/dev/null

install -m 644 "$here/systemd/50-factory0.netdev" "$here/systemd/50-factory0.network" \
  /etc/systemd/network/
networkctl reload
for _ in {1..20}; do
  ip -4 addr show factory0 2>/dev/null | grep -q 10.249.0.1 && break
  sleep 1
done
ip -4 addr show factory0 | grep -q 10.249.0.1

if [[ -f /etc/apparmor.d/usr.bin.rootlesskit ]]; then
  apparmor_parser -R /etc/apparmor.d/usr.bin.rootlesskit || true
  rm -f /etc/apparmor.d/usr.bin.rootlesskit
fi
apparmor_parser -r /etc/apparmor.d/rootlesskit

ant_version="$(sed -n 's/^ARG ANT_VERSION=//p' "$here/Dockerfile")"
ant_sha256="$(sed -n 's/^ARG ANT_SHA256=//p' "$here/Dockerfile")"
if [[ "$(/usr/local/bin/ant --version 2>/dev/null)" != *"$ant_version"* ]]; then
  archive="$(mktemp)"
  curl -fsSLo "$archive" \
    "https://github.com/anthropics/anthropic-cli/releases/download/v${ant_version}/ant_${ant_version}_linux_amd64.tar.gz"
  echo "$ant_sha256  $archive" | sha256sum --check --quiet
  tar -xzf "$archive" -C /usr/local/bin ant
  rm -f "$archive"
fi
install -D -m 755 -o root -g root "$here/spawn.sh" /usr/local/libexec/factory-spawn
install -D -m 755 -o root -g root "$here/clean.sh" /usr/local/libexec/factory-clean

for user in "${!ports[@]}"; do
  getent passwd "$user" >/dev/null || useradd --create-home --shell /bin/bash "$user"
  grep -q "^$user:" /etc/subuid || usermod --add-subuids "$(($(id -u "$user") * 65536))-$(($(id -u "$user") * 65536 + 65535))" "$user"
  grep -q "^$user:" /etc/subgid || usermod --add-subgids "$(($(id -u "$user") * 65536))-$(($(id -u "$user") * 65536 + 65535))" "$user"
done
install -d -m 755 /etc/factory-sandbox
sed -e "s/@READ_UIDS@/$(id -u factory-read), $(subuids factory-read)/" \
  -e "s/@WRITE_UIDS@/$(id -u factory-write), $(subuids factory-write)/" \
  -e "s/@CORPUS_UIDS@/$(id -u factory-corpus), $(subuids factory-corpus)/" \
  "$here/egress.nft" >/etc/factory-sandbox/egress.nft
chmod 644 /etc/factory-sandbox/egress.nft
install -m 644 "$here/systemd/factory-egress.service" \
  "$here/systemd/factory-sessions-clean@.service" "$here/systemd/factory-sessions-clean@.timer" \
  /etc/systemd/system/
systemctl daemon-reload
systemctl enable factory-egress.service
nft -f /etc/factory-sandbox/egress.nft
systemctl start factory-egress.service

as_owner mkdir -p "$state/certs" "$state/flows-read" "$state/flows-write" "$state/flows-corpus"
if [[ ! -f "$state/certs/mitmproxy-ca-cert.pem" ]]; then
  as_owner docker run --rm --user "$(id -u "$owner"):$(id -g "$owner")" \
    -v "$state/certs:/certs" mitmproxy/mitmproxy:12.2.3 \
    sh -c 'timeout 5 mitmdump --set confdir=/certs >/dev/null 2>&1; true'
fi
install -m 644 "$state/certs/mitmproxy-ca-cert.pem" /etc/factory-sandbox/mitm-ca.pem
cat /etc/ssl/certs/ca-certificates.crt /etc/factory-sandbox/mitm-ca.pem \
  >/etc/factory-sandbox/ca-bundle.pem
chmod 644 /etc/factory-sandbox/ca-bundle.pem
GITHUB_TOKEN="$push_token"
GITHUB_API_TOKEN="$(cat "$read_token")"
PHOENIX_ENDPOINT="$phoenix_endpoint"
PHOENIX_API_KEY="$phoenix_key"
OPENAI_API_KEY="$openai_key"
ANTHROPIC_API_KEY="$anthropic_key"
EXA_API_KEY="$exa_key"
FACTORY_TRUST_ANCHOR_ARN="$trust_anchor"
FACTORY_PROFILE_ARN="$profile"
OWNER_UID="$(id -u "$owner")"
OWNER_GID="$(id -g "$owner")"
export OWNER_UID OWNER_GID
export GITHUB_TOKEN GITHUB_API_TOKEN PHOENIX_ENDPOINT PHOENIX_API_KEY OPENAI_API_KEY ANTHROPIC_API_KEY
export EXA_API_KEY FACTORY_TRUST_ANCHOR_ARN FACTORY_PROFILE_ARN
(cd "$here" && sudo --preserve-env=GITHUB_TOKEN,GITHUB_API_TOKEN,PHOENIX_ENDPOINT,PHOENIX_API_KEY,OPENAI_API_KEY,ANTHROPIC_API_KEY,EXA_API_KEY,FACTORY_TRUST_ANCHOR_ARN,FACTORY_PROFILE_ARN,OWNER_UID,OWNER_GID -u "$owner" -H \
  docker compose up --detach --build --quiet-pull)
unset push_token GITHUB_TOKEN GITHUB_API_TOKEN PHOENIX_ENDPOINT PHOENIX_API_KEY phoenix_key
unset OPENAI_API_KEY ANTHROPIC_API_KEY openai_key anthropic_key EXA_API_KEY exa_key

for user in "${!ports[@]}"; do
  home="$(getent passwd "$user" | cut -d: -f6)"
  uid="$(id -u "$user")"
  proxy="http://10.249.0.1:${ports[$user]}"
  install -d -m 755 "/etc/systemd/system/user@$uid.service.d"
  printf '[Unit]\nRequires=factory-egress.service\nAfter=factory-egress.service\n' \
    >"/etc/systemd/system/user@$uid.service.d/factory-egress.conf"
  systemctl daemon-reload
  loginctl enable-linger "$user"
  for _ in {1..20}; do
    [[ -S "/run/user/$uid/bus" ]] && break
    sleep 1
  done

  units="$home/.config/systemd/user"
  as_user "$user" systemctl --user disable --now factory-sessions-clean.timer 'factory-worker@*' \
    >/dev/null 2>&1 || true
  rm -f "$units/factory-worker@.service" "$units/factory-sessions-clean.service" \
    "$units/factory-sessions-clean.timer" "$home/.local/bin/factory-spawn"
  install -d -o "$user" -g "$user" "$home/.config" "$home/.config/systemd" "$units" \
    "$units/docker.service.d" "$home/.docker" "$home/sessions"
  printf '[Service]\nEnvironment=HTTPS_PROXY=%s HTTP_PROXY=%s NO_PROXY=localhost,127.0.0.1\nEnvironment=SSL_CERT_FILE=/etc/factory-sandbox/ca-bundle.pem\n' \
    "$proxy" "$proxy" >"$units/docker.service.d/proxy.conf"
  printf '{"proxies": {"default": {"httpsProxy": "%s", "httpProxy": "%s", "noProxy": "localhost,127.0.0.1"}}}\n' \
    "$proxy" "$proxy" >"$home/.docker/config.json"
  chown "$user:$user" "$units/docker.service.d/proxy.conf" "$home/.docker/config.json"

  environment="/etc/factory-sandbox/$user.env"
  key="$(sed -n 's/^ANTHROPIC_ENVIRONMENT_KEY=\(..*\)/\1/p' "$environment" 2>/dev/null | tail -n 1 || true)"
  id="$(sed -n 's/^ANTHROPIC_ENVIRONMENT_ID=\(..*\)/\1/p' "$environment" 2>/dev/null | tail -n 1 || true)"
  umask 077
  printf 'FACTORY_PROXY=%s\nHTTPS_PROXY=%s\nNO_PROXY=localhost,127.0.0.1\nANTHROPIC_ENVIRONMENT_ID=%s\nANTHROPIC_ENVIRONMENT_KEY=%s\n' \
    "$proxy" "$proxy" "$id" "$key" >"$environment"
  {
    case "$user" in
      factory-write) echo "FACTORY_SANDBOX_DATABASE_URL=postgresql://factory_sandbox@10.249.0.1:15432/factory_sandbox" ;;
      factory-read) echo "FACTORY_SANDBOX_DATABASE_URL=postgresql://factory_sandbox_reader@10.249.0.1:15433/factory_sandbox" ;;
      factory-corpus) echo "AWS_EC2_METADATA_SERVICE_ENDPOINT=http://10.249.0.1:18092" ;;
    esac
    if [[ "$user" != factory-corpus ]]; then
      echo "TOLLCHAT_PRICING_DATABASE_URL=postgresql://pricing_caller_development@10.249.0.1:15435/nova_toll_development"
      echo "TOLLCHAT_AGENT_DATABASE_URL=postgresql://tollchat_agent_development@10.249.0.1:15436/nova_toll_development"
    fi
    printf 'PHOENIX_ENDPOINT=%s\nPHOENIX_COLLECTOR_ENDPOINT=%s/v1/traces\n' \
      "$phoenix_endpoint" "$phoenix_endpoint"
  } >>"$environment"
  umask 022
  chmod 600 "$environment"
  sed -e "s/@USER@/$user/g" -e "s/@UID@/$uid/g" "$here/systemd/factory-worker.service.in" \
    >"/etc/systemd/system/factory-worker-${user#factory-}@.service"

  if ! as_user "$user" docker info >/dev/null 2>&1; then
    as_user "$user" systemctl --user reset-failed docker.service 2>/dev/null || true
    as_user "$user" dockerd-rootless-setuptool.sh install --force >/dev/null
  fi
  as_user "$user" systemctl --user daemon-reload
  as_user "$user" systemctl --user restart docker.service
  as_user "$user" docker pull --quiet postgis/postgis:17-3.5 >/dev/null
  as_user "$user" docker pull --quiet "$toolchain" >/dev/null
  build="$(mktemp -d)"
  cp "$here/Dockerfile" "$build/"
  install -m 644 /etc/factory-sandbox/mitm-ca.pem "$build/mitmproxy-ca-cert.pem"
  chmod 755 "$build"
  as_user "$user" docker build --quiet --tag factory-sandbox:latest \
    --build-context "certs=$build" "$build" >/dev/null
  rm -rf "$build"
  as_user "$user" docker images --digests --format '{{.Repository}}@{{.Digest}}' "${toolchain%@*}" |
    grep -vxF "$toolchain" |
    as_user "$user" xargs --no-run-if-empty docker image rm >/dev/null || true
  systemctl daemon-reload
  systemctl enable --now "factory-sessions-clean@$user.timer"
done
systemctl try-restart 'factory-worker-*.service'

echo "ok: proxies on 10.249.0.1:18080 (read), :18081 (write) and :18082 (corpus)"
echo "next: set ANTHROPIC_ENVIRONMENT_ID and ANTHROPIC_ENVIRONMENT_KEY in /etc/factory-sandbox/factory-{read,write,corpus}.env"
echo "then: sudo systemctl enable --now factory-worker-read@{1,2} factory-worker-write@{1,2} factory-worker-corpus@1"
