#!/usr/bin/env bash
set -euo pipefail

target="${APUANA_TRAIN_AGENT_HOME:-$HOME/.apuana-train-agent}"
bin_dir="$HOME/bin"

mkdir -p "$target" "$bin_dir"
cp "$(dirname "$0")/agent.py" "$target/agent.py"
cp "$(dirname "$0")/event_store.py" "$target/event_store.py"
chmod +x "$target/agent.py"

if [[ ! -f "$target/config.json" ]]; then
  "$target/agent.py" doctor >/dev/null || true
fi

cat > "$bin_dir/apuana-train-agent" <<EOF
#!/usr/bin/env bash
exec "$target/agent.py" "\$@"
EOF
chmod +x "$bin_dir/apuana-train-agent"

echo "Installed Apuana Train Agent in $target"
echo "Command: $bin_dir/apuana-train-agent"
echo
echo "Try:"
echo "  $bin_dir/apuana-train-agent once"
echo "  $bin_dir/apuana-train-agent status"
echo
echo "Recommended cron entry:"
echo "  */5 * * * * $bin_dir/apuana-train-agent once >/dev/null 2>&1"
