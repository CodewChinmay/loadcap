#!/usr/bin/env bash
# <xbar.title>loadcap queue</xbar.title>
# <xbar.version>v1.0</xbar.version>
# <xbar.author>Ibrahem-al</xbar.author>
# <xbar.author.github>Ibrahem-al</xbar.author.github>
# <xbar.desc>Builds and tests that run or wait in loadcap's queue. Pause or end one, or limit what all may use.</xbar.desc>
# <xbar.dependencies>loadcap 0.6.0 or newer,jq</xbar.dependencies>
# <xbar.abouturl>https://github.com/Ibrahem-al/loadcap</xbar.abouturl>
# <xbar.var>string(LOADCAP_PORT="7777"): Port of loadcap, if you have changed it.</xbar.var>
# <swiftbar.refreshOnOpen>true</swiftbar.refreshOnOpen>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>

# Menu bar apps don't see the PATH of your shell.
export PATH="$PATH:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/opt/local/bin:/usr/bin:/bin"

# ---- A click: this file again, with the port and what to do
if [ $# -ge 2 ]; then
  export LOADCAP_PORT="$1"
  shift
  case "$1" in
    pause-all | resume-all) said=$(curl -sS -f -m 10 -X POST "http://127.0.0.1:$LOADCAP_PORT/$1" 2>&1) ;;
    *) said=$(loadcap "$@" 2>&1) ;;
  esac
  code=$?
  # Say what went wrong, and how to undo a new limit. The rest shows in the menu.
  [ "$1" = limits ] && [ $code = 0 ] && said=$(printf '%s\n' "$said" | grep '^Undo:')
  if [ $code != 0 ] || [ "$1" = limits ]; then
    osascript -e 'on run a' -e 'display notification (item 1 of a) with title "loadcap"' -e 'end run' "$said"
  fi
  exit $code
fi

# ---- The menu
port="${LOADCAP_PORT:-7777}"
export LOADCAP_PORT="$port"

only() { # only <menu bar> <line in the menu>...
  printf '%s\n---\n' "$1"
  shift
  printf '%s\n' "$@"
  exit 0
}
item="shell=\"$0\" param1=$port terminal=false refresh=true"

command -v jq > /dev/null || only "▷ ?" "This plugin needs jq: brew install jq"
command -v loadcap > /dev/null || only "▷ ?" "loadcap wasn't found | href=https://github.com/Ibrahem-al/loadcap#readme"
line=$(curl -s -m 2 "http://127.0.0.1:$port/line") || only "▷ off" "loadcap doesn't run" "Start it | $item param2=start"
jq -e '.waiting and .cores' > /dev/null 2>&1 <<< "$line" || only "▷ ?" "This plugin needs loadcap 0.6.0 or newer on port $port"

# Without jobs, the small answer above is enough.
jobs='{"snapshot_status": "fresh", "jobs": []}'
if jq -e '.running + .paused + (.waiting | length) > 0' > /dev/null <<< "$line"; then
  jobs=$(loadcap status --json 2> /dev/null)
  jq -e '.snapshot_status == "fresh"' > /dev/null 2>&1 <<< "$jobs" || only "▷ ?" "loadcap doesn't answer now"
fi

# Show a label as it is: no emoji, colours or symbols from it. xbar rejects the whole menu for a parameter that only SwiftBar has.
plain="emojize=false ansi=false length=70${SWIFTBAR:+ symbolize=false}"

jq -rn --argjson line "$line" --argjson now "$jobs" --arg item "$item" --arg plain "$plain" --arg port "$port" '
  # A label is part of a command: "|" in it would begin parameters of the menu, such as shell=.
  def text: gsub("[[:cntrl:]]+"; " ") | gsub("\\|"; "¦");
  def plain: " | \($plain)";
  def click($what): " | \($item) \($what)";
  def short: . * 100 | round / 100;
  def size: if .asked.cpu_cores then ", \(.asked.cpu_cores | short) core\(if .asked.cpu_cores == 1 then "" else "s" end), \(.asked.ram_gb | short) GB" else "" end;
  def why: if .reason and .reason != "user" then "--" + (.reason | text) + plain else empty end;

  ($line.waiting | length) as $waiting
  | ($now.jobs | map(select(.state == "queued")) | sort_by(.position // 999)) as $queue
  | ($now.jobs | map(select(.state != "queued"))) as $others
  | (if $line.running > 0 then "▶ \($line.running)" else "▷" end)
    + (if $waiting > 0 then " +\($waiting)" else "" end)
    + (if $line.paused > 0 then " ‖ \($line.paused)" else "" end),
  "---",
  "\($line.running) running, \($waiting) waiting" + (if $line.paused > 0 then ", \($line.paused) paused" else "" end),
  "Asked for: \($line.cores[0] | short) of \($line.cores[1] | short) cores, \($line.ram_gb[0] | short) of \($line.ram_gb[1] | short) GB",
  (if ($others | length) > 0 then "---" else empty end),
  ($others[]
    | (if .state == "paused" then "‖ " else "▶ " end) + (.label | text)
        + (if .state == "running" then size else " (\(.state | gsub("_"; " ")))" end) + plain,
      why,
      (if .state == "running" then "--Pause" + click("param2=pause param3=\(.id)") else "--Resume" + click("param2=resume param3=\(.id)") end),
      "--End it", "----Yes, end it now" + click("param2=stop param3=\(.id)")),
  (if ($queue | length) > 0 then "---" else empty end),
  ($queue[]
    | "\(.position // "-"). " + (.label | text) + plain,
      why,
      "--Give it priority" + click("param2=priority param3=\(.id) param4=1"),
      "--Take it out of the queue", "----Yes, take it out" + click("param2=stop param3=\(.id)")),
  "---",
  (if $line.running + $waiting > 0 then "Pause all" + click("param2=pause-all") else empty end),
  (if $line.paused > 0 then "Resume all" + click("param2=resume-all") else empty end),
  "All jobs together may use",
  ("25%", "50%", "75%" | "--\(.) of the computer" + click("param2=limits param3=\(.)")),
  "--No limit" + click("param2=limits param3=--cpu param4=off param5=--ram param6=off param7=--cap param8=off"),
  "Open the dashboard | href=http://127.0.0.1:\($port)"
'
