#!/usr/bin/env bash
set -euo pipefail

for candidate_bin in \
  "/opt/homebrew/bin" \
  "/usr/local/bin" \
  "$HOME/.local/bin" \
  $(ls -d "$HOME/.nvm/versions/node/"*/bin 2>/dev/null | sort -V | tail -n 1); do
  if [[ -n "$candidate_bin" && -d "$candidate_bin" && ":$PATH:" != *":$candidate_bin:"* ]]; then
    export PATH="$PATH:$candidate_bin"
  fi
done

SCRIPT_DIR="${DEALER_SCRIPT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
REPO_ROOT="${DEALER_REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
RUN_DIR="$REPO_ROOT/.dev-run"
LOG_DIR="$RUN_DIR/logs"
STATE_FILE="$RUN_DIR/processes.posix.tsv"

SKIP_SKILLS=0
SKIP_AGENT=0
SKIP_WEB=0
KEEP_EXISTING=0
FORCE_CLEAN="${FORCE_CLEAN:-0}"

usage() {
  cat <<'EOF'
Usage: ./scripts/dev-start.sh [options]

Starts the local live stack with concurrent web startup:
  - Web lane: npm install (when needed) -> Next.js dev server + HTTP readiness
  - Backend lane: Azurite -> 4 Hosted Skills -> deal-finder agent

Options:
  --skip-skills   Do not start Azurite or the 4 Hosted Skills
  --skip-agent    Do not start the deal-finder agent
  --skip-web      Do not start the Next.js web app
  --keep-existing Reuse live processes already tracked for this workspace
  --clean         Force clean reinstall of npm and Python virtual environments
  -h, --help      Show this help
EOF
}

while (($#)); do
  case "$1" in
    --skip-skills) SKIP_SKILLS=1 ;;
    --skip-agent) SKIP_AGENT=1 ;;
    --skip-web) SKIP_WEB=1 ;;
    --keep-existing) KEEP_EXISTING=1 ;;
    --clean|-Clean) FORCE_CLEAN=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

PORT_LOADER="$SCRIPT_DIR/load-ports.sh"
if [[ ! -f "$PORT_LOADER" ]]; then
  PORT_LOADER="$REPO_ROOT/../shared/load-ports.sh"
fi
if [[ ! -f "$PORT_LOADER" ]]; then
  echo "Port loader not found. Expected scripts/load-ports.sh or the Azure App Platform shared loader." >&2
  exit 1
fi
# shellcheck source=/dev/null
source "$PORT_LOADER"
load_app_ports "$REPO_ROOT"

WEB_PORT="${WEB_PORT:-3000}"
AGENT_PORT="${AGENT_PORT:-8088}"
INVENTORY_SEARCH_PORT="${INVENTORY_SEARCH_PORT:-7071}"
TRADE_IN_VALUE_PORT="${TRADE_IN_VALUE_PORT:-7072}"
RATE_SHEET_PORT="${RATE_SHEET_PORT:-7073}"
DEAL_DOC_PORT="${DEAL_DOC_PORT:-7074}"
AZURITE_BLOB_PORT="${AZURITE_BLOB_PORT:-10000}"
AZURITE_QUEUE_PORT="${AZURITE_QUEUE_PORT:-10001}"
AZURITE_TABLE_PORT="${AZURITE_TABLE_PORT:-10002}"

validate_ports() {
  local name value seen="|"
  for name in \
    WEB_PORT AGENT_PORT INVENTORY_SEARCH_PORT TRADE_IN_VALUE_PORT \
    RATE_SHEET_PORT DEAL_DOC_PORT AZURITE_BLOB_PORT AZURITE_QUEUE_PORT \
    AZURITE_TABLE_PORT; do
    value="${!name}"
    if [[ ! "$value" =~ ^[0-9]{4,5}$ ]] || ((10#$value < 1024 || 10#$value > 65535)); then
      echo "$name must be an integer from 1024 to 65535." >&2
      return 1
    fi
    value="$((10#$value))"
    printf -v "$name" '%s' "$value"
    export "$name"
    if [[ "$seen" == *"|$value|"* ]]; then
      echo "Dealer ports must be unique; port $value was selected more than once." >&2
      return 1
    fi
    seen="$seen$value|"
  done
}
validate_ports

mkdir -p "$LOG_DIR"

if ((KEEP_EXISTING == 0)); then
  echo "[setup] stopping this workspace's tracked processes so startup order is deterministic..."
  "$SCRIPT_DIR/dev-stop.sh"
  sleep 0.3
  : >"$STATE_FILE"
elif [[ ! -f "$STATE_FILE" ]]; then
  : >"$STATE_FILE"
fi

if ((SKIP_SKILLS == 0 || SKIP_AGENT == 0)); then
  command -v uv >/dev/null || {
    echo "uv was not found on PATH. Install uv, then rerun this script." >&2
    exit 1
  }
fi

unset UV_FROZEN UV_LOCKED UV_NO_SYNC UV_OFFLINE
index_url="${PIP_INDEX_URL:-${UV_INDEX_URL:-${UV_DEFAULT_INDEX:-}}}"
if [[ -z "$index_url" ]] && command -v pip3 >/dev/null; then
  index_url="$(pip3 config get global.index-url 2>/dev/null || true)"
fi
if [[ -n "$index_url" ]]; then
  unset PIP_EXTRA_INDEX_URL UV_EXTRA_INDEX_URL
  export PIP_INDEX_URL="$index_url" UV_INDEX_URL="$index_url" UV_DEFAULT_INDEX="$index_url"
fi

npm_registry="${npm_config_registry:-${NPM_CONFIG_REGISTRY:-${MICROSOFT_CORPORATE_NPM_REGISTRY:-}}}"
if [[ -n "$npm_registry" ]]; then
  export npm_config_registry="$npm_registry"
fi

now_ms() {
  if [[ -n "${EPOCHREALTIME:-}" ]]; then
    local sec="${EPOCHREALTIME%.*}" frac="${EPOCHREALTIME#*.}"
    frac="${frac:0:3}"
    while ((${#frac} < 3)); do frac="${frac}0"; done
    printf '%s\n' "$((10#$sec * 1000 + 10#$frac))"
  elif command -v perl >/dev/null 2>&1; then
    perl -MTime::HiRes=time -e 'printf "%.0f\n", time() * 1000'
  elif command -v node >/dev/null 2>&1; then
    node -e 'process.stdout.write(String(Date.now()) + "\n")'
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import time; print(int(time.time() * 1000))'
  else
    printf '%s\n' "$((SECONDS * 1000))"
  fi
}

format_elapsed_ms() {
  local delta_ms=$(($2 - $1))
  ((delta_ms < 0)) && delta_ms=0
  printf '%d.%ds' "$((delta_ms / 1000))" "$(((delta_ms % 1000) / 100))"
}

log_phase() {
  printf '[phase] %s\n' "$1"
}

port_listening() {
  (echo >/dev/tcp/127.0.0.1/"$1") >/dev/null 2>&1
}

pid_alive() {
  local pid="$1" state
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null || return 1
  state="$(ps -p "$pid" -o state= 2>/dev/null | tr -d '[:space:]')" || return 1
  [[ -n "$state" && "$state" != Z* ]]
}

process_started_at() {
  ps -p "$1" -o lstart= 2>/dev/null | sed 's/^[[:space:]]*//;s/[[:space:]]*$//'
}

tracked_pid() {
  local name="$1" port="$2"
  awk -F '\t' -v target_name="$name" -v target_port="$port" \
    '$1 == target_name && $2 == target_port { value = $3 } END { print value }' "$STATE_FILE"
}

tracked_process_alive() {
  local name="$1" port="$2" pid started current
  pid="$(tracked_pid "$name" "$port")"
  pid_alive "$pid" || return 1
  started="$(awk -F '\t' -v target_name="$name" -v target_port="$port" \
    '$1 == target_name && $2 == target_port { value = $4 } END { print value }' "$STATE_FILE")"
  [[ -n "$started" ]] || return 1
  current="$(process_started_at "$pid")"
  [[ -n "$current" && "$current" == "$started" ]] || return 1
}

tail_logs() {
  local name="$1"
  local path
  for path in "$LOG_DIR/$name.out.log" "$LOG_DIR/$name.err.log"; do
    if [[ -f "$path" ]]; then
      echo "--- tail: $path ---" >&2
      tail -n 40 "$path" >&2
    fi
  done
}

wait_port() {
  local name="$1" port="$2" timeout="${3:-120}" phase_label="${4:-$1}"
  local deadline=$((SECONDS + timeout)) next_heartbeat=$((SECONDS + 15)) start_ms pid
  start_ms="$(now_ms)"
  pid="$(awk -F '\t' -v target="$name" '$1 == target { value = $3 } END { print value }' "$STATE_FILE")"
  while true; do
    if port_listening "$port"; then
      echo "[$name] READY on port $port"
      return 0
    fi
    if [[ -n "$pid" ]] && ! pid_alive "$pid"; then
      echo "[$name] process exited before opening port $port" >&2
      tail_logs "$name"
      return 1
    fi
    if [[ "$name" != "web" ]]; then
      advance_web_startup
      if port_listening "$port"; then
        echo "[$name] READY on port $port"
        return 0
      fi
    fi
    ((SECONDS < deadline)) || break
    if ((SECONDS >= next_heartbeat)); then
      log_phase "$phase_label: waiting on port $port ($(format_elapsed_ms "$start_ms" "$(now_ms)"))..."
      next_heartbeat=$((SECONDS + 15))
    fi
    sleep 0.15
  done
  echo "[$name] FAILED to listen on port $port within ${timeout}s" >&2
  tail_logs "$name"
  return 1
}

wait_web_http() {
  local deadline=$((SECONDS + 45)) status remaining request_timeout
  while ((SECONDS < deadline)); do
    if ! tracked_process_alive web "$WEB_PORT"; then
      echo "[web] process exited before HTTP readiness" >&2
      tail_logs web
      return 1
    fi
    remaining=$((deadline - SECONDS))
    request_timeout=$((remaining < 5 ? remaining : 5))
    if status="$(curl --silent --output /dev/null --write-out '%{http_code}' \
      --connect-timeout 2 --max-time "$request_timeout" "http://127.0.0.1:$WEB_PORT/")" &&
      [[ "$status" =~ ^[1-4][0-9][0-9]$ ]]; then
      echo "[web] HTTP READY on port $WEB_PORT"
      return 0
    fi
    sleep 0.15
  done
  echo "[web] FAILED HTTP readiness within 45s" >&2
  tail_logs web
  return 1
}

start_tracked() {
  local name="$1" port="$2" workdir="$3"
  shift 3

  if port_listening "$port"; then
    if tracked_process_alive "$name" "$port"; then
      echo "[$name] already running for this workspace on port $port"
      return 0
    fi
    echo "[$name] cannot start: port $port is owned by an untracked process. Reallocate this app's ports and retry." >&2
    return 1
  fi

  local stdout="$LOG_DIR/$name.out.log"
  local stderr="$LOG_DIR/$name.err.log"
  echo "[$name] starting in $workdir -> port $port (log: $stdout)"
  (
    cd "$workdir"
    exec "$@"
  ) >"$stdout" 2>"$stderr" &
  local pid=$!
  local started_at
  started_at="$(process_started_at "$pid")" || started_at=""
  printf '%s\t%s\t%s\t%s\n' "$name" "$port" "$pid" "$started_at" >>"$STATE_FILE"
  if [[ -z "$started_at" ]]; then
    echo "Could not record process identity for $name. Verify PID $pid manually." >&2
    return 1
  fi
}

track_alias() {
  local name="$1" port="$2" source_name="$3" pid started_at
  pid="$(tracked_pid "$source_name" "$AZURITE_BLOB_PORT")"
  started_at="$(awk -F '\t' -v target_name="$source_name" -v target_port="$AZURITE_BLOB_PORT" \
    '$1 == target_name && $2 == target_port { value = $4 } END { print value }' "$STATE_FILE")"
  [[ -n "$pid" ]] || return 1
  if ! awk -F '\t' -v target_name="$name" -v target_port="$port" \
    '$1 == target_name && $2 == target_port { found = 1 } END { exit !found }' "$STATE_FILE"; then
    printf '%s\t%s\t%s\t%s\n' "$name" "$port" "$pid" "$started_at" >>"$STATE_FILE"
  fi
}

web_dir="$REPO_ROOT/src/web"
web_state="skipped"
web_install_pid=""
web_install_exit_file="$RUN_DIR/web-install.exit"
web_start_ms=0
web_install_start_ms=0
web_port_deadline=0
web_next_heartbeat=0

stop_web_install() {
  if [[ -n "$web_install_pid" ]]; then
    local child
    while read -r child; do
      [[ "$child" =~ ^[0-9]+$ ]] && kill "$child" 2>/dev/null || true
    done < <(pgrep -P "$web_install_pid" 2>/dev/null || true)
    kill "$web_install_pid" 2>/dev/null || true
    wait "$web_install_pid" 2>/dev/null || true
    web_install_pid=""
  fi
  rm -f "$web_install_exit_file" "$web_install_exit_file.tmp"
}

fail_and_stop() {
  echo "$1" >&2
  stop_web_install
  "$SCRIPT_DIR/dev-stop.sh"
  exit 1
}

interrupt_and_stop() {
  echo
  echo "Startup interrupted; stopping the partial local stack..." >&2
  stop_web_install
  "$SCRIPT_DIR/dev-stop.sh"
  exit 130
}

trap interrupt_and_stop INT TERM

launch_web_dev() {
  start_tracked web "$WEB_PORT" "$web_dir" env \
    AGENT_URL="http://127.0.0.1:$AGENT_PORT" npm run dev -- --port "$WEB_PORT" ||
    fail_and_stop "The web app could not start on port $WEB_PORT."
  web_state="waiting_port"
  web_port_deadline=$((SECONDS + 120))
  web_next_heartbeat=$((SECONDS + 15))
}

start_web_lane() {
  ((SKIP_WEB == 0)) || return 0
  command -v curl >/dev/null || fail_and_stop "curl is required to check the web app's HTTP readiness."
  command -v npm >/dev/null || {
    fail_and_stop "npm was not found on PATH. Install Node.js/npm, then rerun this script."
  }

  web_start_ms="$(now_ms)"
  if port_listening "$WEB_PORT"; then
    if tracked_process_alive web "$WEB_PORT"; then
      echo "[web] already running for this workspace on port $WEB_PORT"
      web_state="waiting_http"
      return 0
    fi
    fail_and_stop "[web] cannot start: port $WEB_PORT is owned by an untracked process. Reallocate this app's ports and retry."
  fi

  if [[ "$FORCE_CLEAN" == "1" ]]; then
    log_phase "web: cleaning node_modules and .next..."
    rm -rf "$web_dir/node_modules" "$web_dir/.next"
  fi

  if [[ "$FORCE_CLEAN" == "1" || ! -e "$web_dir/node_modules/.bin/next" || ! -d "$web_dir/node_modules/next" ]]; then
    web_install_start_ms="$(now_ms)"
    web_next_heartbeat=$((SECONDS + 15))
    rm -f "$web_install_exit_file" "$web_install_exit_file.tmp"
    log_phase "web: installing npm dependencies..."
    (
      rc=0
      (
        cd "$web_dir"
        npm install --prefer-offline --no-audit --no-fund
      ) >"$LOG_DIR/web-install.out.log" 2>"$LOG_DIR/web-install.err.log" || rc=$?
      printf '%s\n' "$rc" >"$web_install_exit_file.tmp"
      mv "$web_install_exit_file.tmp" "$web_install_exit_file"
      exit "$rc"
    ) &
    web_install_pid=$!
    web_state="installing"
  else
    log_phase "web: npm dependencies ready (0.0s); starting Next.js on port $WEB_PORT..."
    launch_web_dev
  fi
}

advance_web_startup() {
  ((SKIP_WEB == 0)) || return 0
  case "$web_state" in
    skipped|ready)
      return 0
      ;;
    installing)
      if [[ -f "$web_install_exit_file" ]]; then
        local install_rc=1 install_elapsed path
        read -r install_rc <"$web_install_exit_file" || install_rc=1
        wait "$web_install_pid" 2>/dev/null || true
        web_install_pid=""
        rm -f "$web_install_exit_file" "$web_install_exit_file.tmp"
        if [[ "$install_rc" != "0" ]]; then
          for path in "$LOG_DIR/web-install.out.log" "$LOG_DIR/web-install.err.log"; do
            if [[ -f "$path" ]]; then
              echo "--- tail: $path ---" >&2
              tail -n 40 "$path" >&2
            fi
          done
          fail_and_stop "The web app's npm dependencies failed to install (exit $install_rc). The local stack was stopped."
        fi
        install_elapsed="$(format_elapsed_ms "$web_install_start_ms" "$(now_ms)")"
        log_phase "web: npm dependencies ready ($install_elapsed); starting Next.js on port $WEB_PORT..."
        launch_web_dev
      elif [[ -n "$web_install_pid" ]] && ! pid_alive "$web_install_pid" && [[ ! -f "$web_install_exit_file" ]]; then
        wait "$web_install_pid" 2>/dev/null || true
        web_install_pid=""
        fail_and_stop "The web app's npm dependency installer exited unexpectedly. The local stack was stopped."
      elif ((SECONDS >= web_next_heartbeat)); then
        log_phase "web: installing npm dependencies ($(format_elapsed_ms "$web_install_start_ms" "$(now_ms)"))..."
        web_next_heartbeat=$((SECONDS + 15))
      fi
      ;;
  esac

  if [[ "$web_state" == "waiting_port" ]]; then
    if port_listening "$WEB_PORT"; then
      echo "[web] READY on port $WEB_PORT"
      web_state="waiting_http"
    else
      local web_pid
      web_pid="$(tracked_pid web "$WEB_PORT")"
      if [[ -n "$web_pid" ]] && ! pid_alive "$web_pid"; then
        echo "[web] process exited before opening port $WEB_PORT" >&2
        tail_logs web
        fail_and_stop "The web app failed to start."
      fi
      if ((SECONDS >= web_port_deadline)); then
        echo "[web] FAILED to listen on port $WEB_PORT within 120s" >&2
        tail_logs web
        fail_and_stop "The web app failed to start."
      fi
      if ((SECONDS >= web_next_heartbeat)); then
        log_phase "web: waiting for Next.js on port $WEB_PORT ($(format_elapsed_ms "$web_start_ms" "$(now_ms)"))..."
        web_next_heartbeat=$((SECONDS + 15))
      fi
    fi
  fi

  if [[ "$web_state" == "waiting_http" ]]; then
    wait_web_http || fail_and_stop "The web app failed HTTP readiness."
    log_phase "web: listening on http://127.0.0.1:$WEB_PORT ($(format_elapsed_ms "$web_start_ms" "$(now_ms)"))"
    web_state="ready"
  fi
}

complete_web_startup() {
  ((SKIP_WEB == 0)) || return 0
  while [[ "$web_state" != "ready" ]]; do
    advance_web_startup
    [[ "$web_state" == "ready" ]] || sleep 0.15
  done
}

declare -a skill_names=(
  inventory-search
  trade-in-value
  rate-sheet
  deal-doc
)
declare -a skill_ports=(
  "$INVENTORY_SEARCH_PORT"
  "$TRADE_IN_VALUE_PORT"
  "$RATE_SHEET_PORT"
  "$DEAL_DOC_PORT"
)

AZURITE_ACCOUNT_NAME="devstoreaccount1"
AZURITE_ACCOUNT_KEY="Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=="
AZURITE_CONNECTION_STRING="DefaultEndpointsProtocol=http;AccountName=$AZURITE_ACCOUNT_NAME;AccountKey=$AZURITE_ACCOUNT_KEY;BlobEndpoint=http://127.0.0.1:$AZURITE_BLOB_PORT/$AZURITE_ACCOUNT_NAME;QueueEndpoint=http://127.0.0.1:$AZURITE_QUEUE_PORT/$AZURITE_ACCOUNT_NAME;TableEndpoint=http://127.0.0.1:$AZURITE_TABLE_PORT/$AZURITE_ACCOUNT_NAME;"

if ((SKIP_SKILLS == 0)); then
  command -v azurite >/dev/null || {
    echo "Azurite is required. Install it with 'npm install -g azurite', then rerun this script." >&2
    exit 1
  }

  command -v node >/dev/null || {
    echo "Node.js is required to configure the Hosted Skills and run Azurite." >&2
    exit 1
  }
fi

if ((SKIP_AGENT == 0)); then
  [[ -f "$REPO_ROOT/src/agent/.env" ]] ||
    fail_and_stop "src/agent/.env is missing. New git worktrees do not inherit gitignored Azure state or environment files. Copy .azure and the .env/local.settings.json files from an already-provisioned sibling worktree, or run 'azd provision' in infra-ai-gateway for this worktree."
fi

start_web_lane

if ((SKIP_SKILLS == 0)); then
  for azurite_target in \
    "azurite:$AZURITE_BLOB_PORT" \
    "azurite-queue:$AZURITE_QUEUE_PORT" \
    "azurite-table:$AZURITE_TABLE_PORT"; do
    target_name="${azurite_target%%:*}"
    target_port="${azurite_target##*:}"
    if port_listening "$target_port" && ! tracked_process_alive "$target_name" "$target_port"; then
      fail_and_stop "[$target_name] port $target_port is owned by an untracked process. Reallocate this app's ports and retry."
    fi
  done

  azurite_start_ms="$(now_ms)"
  log_phase "azurite: starting storage emulator on ports $AZURITE_BLOB_PORT, $AZURITE_QUEUE_PORT, $AZURITE_TABLE_PORT..."
  start_tracked azurite "$AZURITE_BLOB_PORT" "$REPO_ROOT" \
    azurite --silent --inMemoryPersistence --skipApiVersionCheck --disableTelemetry \
      --blobPort "$AZURITE_BLOB_PORT" --queuePort "$AZURITE_QUEUE_PORT" --tablePort "$AZURITE_TABLE_PORT" ||
    fail_and_stop "Azurite could not start on the selected ports."
  track_alias azurite-queue "$AZURITE_QUEUE_PORT" azurite
  track_alias azurite-table "$AZURITE_TABLE_PORT" azurite
  wait_port azurite "$AZURITE_BLOB_PORT" 30 azurite &&
    wait_port azurite-queue "$AZURITE_QUEUE_PORT" 30 azurite &&
    wait_port azurite-table "$AZURITE_TABLE_PORT" 30 azurite ||
    fail_and_stop "Azurite failed to start. Stopping partial stack."
  log_phase "azurite: ready on ports $AZURITE_BLOB_PORT, $AZURITE_QUEUE_PORT, $AZURITE_TABLE_PORT ($(format_elapsed_ms "$azurite_start_ms" "$(now_ms)"))"

  agent_env="$REPO_ROOT/src/agent/.env"
  gateway_endpoint=""
  gateway_key=""
  gateway_model=""
  if [[ -f "$agent_env" ]]; then
    gateway_endpoint="$(sed -n 's/^[[:space:]]*AZURE_AI_GATEWAY_ENDPOINT[[:space:]]*=[[:space:]]*"\{0,1\}\([^"]*\)"\{0,1\}[[:space:]]*$/\1/p' "$agent_env" | head -n 1)"
    gateway_endpoint="${gateway_endpoint%/}"
    gateway_key="$(sed -n 's/^[[:space:]]*AZURE_AI_GATEWAY_API_KEY[[:space:]]*=[[:space:]]*"\{0,1\}\([^"]*\)"\{0,1\}[[:space:]]*$/\1/p' "$agent_env" | head -n 1)"
    for model_key in AZURE_AI_GATEWAY_MINI_MODEL AZURE_AI_GATEWAY_MODEL AI_GATEWAY_MODEL OPENAI_MODEL; do
      gateway_model="$(sed -n "s/^[[:space:]]*${model_key}[[:space:]]*=[[:space:]]*\"\\{0,1\\}\\([^\"]*\\)\"\\{0,1\\}[[:space:]]*\$/\\1/p" "$agent_env" | head -n 1)"
      [[ -n "$gateway_model" ]] && break
    done
  fi

  for i in "${!skill_names[@]}"; do
    name="${skill_names[$i]}"
    port="${skill_ports[$i]}"
    skill_dir="$REPO_ROOT/src/skills/$name"
    settings="$skill_dir/local.settings.json"
    example="$skill_dir/local.settings.json.example"

    if [[ ! -f "$settings" ]]; then
      if [[ -z "$gateway_endpoint" || -z "$gateway_key" ]]; then
        fail_and_stop "[$name] missing worktree-local gateway configuration. New git worktrees do not inherit gitignored .azure, src/agent/.env, or skill local.settings.json files. Copy them from an already-provisioned sibling worktree, or run 'azd provision' in infra-ai-gateway for this worktree."
      fi
      echo "[$name] no local.settings.json yet - creating it from src/agent/.env..."
    fi

    if ! SETTINGS_PATH="$settings" SETTINGS_EXAMPLE="$example" \
      GATEWAY_ENDPOINT="$gateway_endpoint" GATEWAY_KEY="$gateway_key" GATEWAY_MODEL="$gateway_model" \
      AZURITE_CONNECTION_STRING="$AZURITE_CONNECTION_STRING" node <<'NODE'
const fs = require("node:fs");
const path = process.env.SETTINGS_PATH;
let source;
if (fs.existsSync(path)) {
  source = fs.readFileSync(path, "utf8");
} else {
  source = fs.readFileSync(process.env.SETTINGS_EXAMPLE, "utf8")
    .replaceAll("<AZURE_AI_GATEWAY_ENDPOINT>", process.env.GATEWAY_ENDPOINT)
    .replaceAll("<AZURE_AI_GATEWAY_API_KEY>", process.env.GATEWAY_KEY);
}
const settings = JSON.parse(source);
settings.Values ||= {};
settings.Values.AzureWebJobsStorage = process.env.AZURITE_CONNECTION_STRING;
if (settings.Values.AZURE_FUNCTIONS_AGENTS_PROVIDER !== "foundry") {
  if (process.env.GATEWAY_ENDPOINT && (
    !settings.Values.OPENAI_BASE_URL
    || settings.Values.OPENAI_BASE_URL.includes("<AZURE_AI_GATEWAY_ENDPOINT>")
    || settings.Values.AZURE_FUNCTIONS_AGENTS_PROVIDER === "openai"
  )) {
    settings.Values.OPENAI_BASE_URL = `${process.env.GATEWAY_ENDPOINT}/default/models/openai/v1/`;
  }
  if (process.env.GATEWAY_KEY && (
    !settings.Values.OPENAI_CUSTOM_HEADERS
    || settings.Values.OPENAI_CUSTOM_HEADERS.includes("<AZURE_AI_GATEWAY_API_KEY>")
    || settings.Values.AZURE_FUNCTIONS_AGENTS_PROVIDER === "openai"
  )) {
    settings.Values.OPENAI_CUSTOM_HEADERS = `Api-Key: ${process.env.GATEWAY_KEY}`;
  }
  if (process.env.GATEWAY_MODEL && (
    !settings.Values.AZURE_FUNCTIONS_AGENTS_MODEL
    || settings.Values.AZURE_FUNCTIONS_AGENTS_MODEL.includes("<")
    || settings.Values.AZURE_FUNCTIONS_AGENTS_PROVIDER === "openai"
  )) {
    settings.Values.AZURE_FUNCTIONS_AGENTS_MODEL = process.env.GATEWAY_MODEL;
  }
}
fs.writeFileSync(path, `${JSON.stringify(settings, null, 2)}\n`, { mode: 0o600 });
NODE
    then
      fail_and_stop "[$name] could not update local.settings.json for the selected Azurite ports."
    fi

    if [[ "$FORCE_CLEAN" == "1" && -d "$skill_dir/.venv" ]]; then
      rm -rf "$skill_dir/.venv"
    fi
    skill_start_ms="$(now_ms)"
    log_phase "skill/$name: starting Functions host on port $port..."
    for attempt in 1 2; do
      start_tracked "$name" "$port" "$skill_dir" uv run func start --port "$port" ||
        fail_and_stop "[$name] could not start on port $port."
      if wait_port "$name" "$port" 120 "skill/$name"; then
        log_phase "skill/$name: listening on http://127.0.0.1:$port ($(format_elapsed_ms "$skill_start_ms" "$(now_ms)"))"
        break
      fi
      if ((attempt == 1)) && ! tracked_process_alive "$name" "$port" &&
        grep -Fq "Value cannot be null. (Parameter 'provider')" "$LOG_DIR/$name.err.log"; then
        echo "[$name] Azure Functions Core Tools reported a startup provider error. Retrying once." >&2
        continue
      fi
      fail_and_stop "[$name] failed to start. Stopping partial stack."
    done
  done
fi

if ((SKIP_AGENT == 0)); then
  agent_dir="$REPO_ROOT/src/agent"
  if [[ "$FORCE_CLEAN" == "1" && -d "$agent_dir/.venv" ]]; then
    rm -rf "$agent_dir/.venv"
  fi
  agent_start_ms="$(now_ms)"
  if [[ ! -d "$agent_dir/.venv" ]]; then
    log_phase "agent: syncing Python environment..."
  fi
  log_phase "agent: starting deal-finder on port $AGENT_PORT..."
  start_tracked agent "$AGENT_PORT" "$agent_dir" env \
    -u OTEL_EXPORTER_OTLP_ENDPOINT \
    -u OTEL_EXPORTER_OTLP_PROTOCOL \
    -u OTEL_EXPORTER_OTLP_TRACES_PROTOCOL \
    -u OTEL_EXPORTER_OTLP_METRICS_PROTOCOL \
    uv run main.py ||
    fail_and_stop "The deal-finder agent could not start on port $AGENT_PORT."
  wait_port agent "$AGENT_PORT" 180 agent ||
    fail_and_stop "The deal-finder agent failed to start. Stopping partial stack."
  log_phase "agent: listening on http://127.0.0.1:$AGENT_PORT ($(format_elapsed_ms "$agent_start_ms" "$(now_ms)"))"
fi

complete_web_startup

echo
echo "=== dev-start summary ==="
while IFS=$'\t' read -r name port pid _started_at; do
  if [[ -n "$pid" ]]; then
    printf '%-18s port %-6s STARTED pid=%s\n' "$name" "$port" "$pid"
  else
    printf '%-18s port %-6s ALREADY RUNNING\n' "$name" "$port"
  fi
done <"$STATE_FILE"

printf '\nEndpoints:\n'
printf '  %-18s http://127.0.0.1:%s (Blob Storage emulator)\n' azurite "$AZURITE_BLOB_PORT"
printf '  %-18s http://127.0.0.1:%s (Queue Storage emulator)\n' azurite-queue "$AZURITE_QUEUE_PORT"
printf '  %-18s http://127.0.0.1:%s (Table Storage emulator)\n' azurite-table "$AZURITE_TABLE_PORT"
printf '  %-18s http://localhost:%s/runtime/webhooks/mcp\n' inventory-search "$INVENTORY_SEARCH_PORT"
printf '  %-18s http://localhost:%s/runtime/webhooks/mcp\n' trade-in-value "$TRADE_IN_VALUE_PORT"
printf '  %-18s http://localhost:%s/runtime/webhooks/mcp\n' rate-sheet "$RATE_SHEET_PORT"
printf '  %-18s http://localhost:%s/runtime/webhooks/mcp\n' deal-doc "$DEAL_DOC_PORT"
printf '  %-18s http://127.0.0.1:%s/responses\n' agent "$AGENT_PORT"
printf '  %-18s http://localhost:%s\n' web "$WEB_PORT"

echo
echo "Logs: $LOG_DIR  (tail with: tail -f <file>)"
echo "State: $STATE_FILE"
echo "Watch the agent log for 'CONNECTED, discovered N tool(s)' or 'FAILED to connect' per skill."
echo "Stop everything this script started with: ./scripts/dev-stop.sh"
