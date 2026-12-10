#!/usr/bin/env bash
# Ask for the Anthropic API key (hidden) and store it in the apply agent's .env on the Razer (mode 600).
# The key travels over SSH stdin: it is never echoed, never on a command line, never in shell history.
# Usage: bash scripts/set_anthropic_key.sh   (needs Tailscale up; host alias from $RAZER_HOST or razer-gpu)
set -euo pipefail
HOST="${RAZER_HOST:-razer-gpu}"
ENV_FILE='~/vidamuyarchi/src/apply/.env'

read -rsp "Anthropic API key (input hidden): " KEY; echo
KEY="${KEY//[[:space:]]/}"
if [[ ! "$KEY" =~ ^sk-ant-[A-Za-z0-9_-]{20,}$ ]]; then
  echo "That does not look like an Anthropic key (sk-ant-...). Nothing changed." >&2
  exit 1
fi

printf '%s\n' "$KEY" | ssh "$HOST" "umask 077; f=$ENV_FILE; touch \"\$f\";
  IFS= read -r k; grep -v '^ANTHROPIC_API_KEY=' \"\$f\" > \"\$f.tmp\" || true;
  printf 'ANTHROPIC_API_KEY=%s\n' \"\$k\" >> \"\$f.tmp\"; mv \"\$f.tmp\" \"\$f\"; chmod 600 \"\$f\"; echo 'saved on the Razer'"
unset KEY

echo "Checking the key with one small request..."
ssh "$HOST" 'cd ~/vidamuyarchi/src/apply && python3 -c "
import llm, config
r = llm.Anthropic().ask_json(\"Reply with JSON only.\", \"Reply {\\\"ok\\\": true}\")
print(\"Claude fallback works (model %s)\" % config.ANTHROPIC_MODEL if r and r.get(\"ok\") else \"Key saved, but the test request failed: see src/apply/data/apply.log on the Razer\")
" 2>/dev/null'
