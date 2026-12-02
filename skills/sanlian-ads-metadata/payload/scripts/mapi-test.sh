#!/bin/sh
# Test-suite launcher. Same interpreter discovery as ./mapi.sh.
#
# Finds a working Python 3.8+ and runs mapi_client.py with it. Use this instead
# of calling `python3 mapi_client.py` directly: on a clean machine `python3` may
# be absent, or may exist as a stub that is not a usable interpreter, and the
# bare command then fails with `command not found` and exit 127. That tells the
# agent nothing and invites a fall back to hand-written calls.
#
# Override the choice with SANLIAN_PYTHON=/path/to/python3.

set -u

# Resolve our own directory without calling dirname: that is an external binary,
# and this script must still work when PATH is empty or broken.
case "$0" in
    */*) DIR=${0%/*} ;;
    *)   DIR=. ;;
esac
DIR=$(CDPATH= cd -- "$DIR" 2>/dev/null && pwd) || DIR=.
CLIENT="$DIR/test_mapi_client.py"

usable() {
    [ -n "${1:-}" ] || return 1
    # Actually run it. A Windows Store stub or a macOS Command Line Tools shim
    # exists as a command but is not an interpreter, so `command -v` is not
    # evidence; only executing a probe is.
    "$@" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' \
        >/dev/null 2>&1
}

PY=""

# 1. Explicit override always wins.
if usable "${SANLIAN_PYTHON:-}"; then
    PY="${SANLIAN_PYTHON}"
fi

# 2. Runtimes bundled by the agent host. WorkBuddy ships its own Python but does
#    not put it on the shell PATH, so it must be found by path.
if [ -z "$PY" ]; then
    for c in \
        "$HOME/.workbuddy/binaries/python/envs/default/bin/python3" \
        "$HOME/.workbuddy/binaries/python/versions"/*/bin/python3
    do
        if usable "$c"; then PY="$c"; break; fi
    done
fi

# 3. Whatever is on PATH.
if [ -z "$PY" ]; then
    for c in python3 python; do
        if usable "$c"; then PY="$c"; break; fi
    done
fi

# 4. Common install locations. /usr/bin/python3 is last on macOS: when the
#    Command Line Tools are absent it is a shim that pops a GUI installer.
if [ -z "$PY" ]; then
    for c in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
        if usable "$c"; then PY="$c"; break; fi
    done
fi

if [ -z "$PY" ]; then
    # Pure-ASCII JSON so no locale or codepage can corrupt it. The agent parses
    # this and relays message_for_user verbatim.
    cat <<'JSON'
{
  "ok": false,
  "exit_code": 60,
  "classification": "local_config_error",
  "message": "本机找不到可用的 Python 3.8 及以上版本，三连 MAPI 客户端无法运行。",
  "guidance": "把 message_for_user 原样转达给用户，然后停止本次任务。不要改用手写 curl 或其他方式调用 MAPI。",
  "message_for_user": "这台电脑上缺少运行三连广告技能所需的 Python 环境。如果你用的是 WorkBuddy，它通常自带该环境，请重启一次 WorkBuddy 再试；如果仍然不行，或你用的是别的 Agent 工具，请到 python.org 安装 Python 3.8 或更高版本（安装时务必勾选 Add Python to PATH），装好后重新发起任务即可。",
  "override_hint": "若本机已装 Python 但不在 PATH 上，可设置环境变量 SANLIAN_PYTHON 指向该解释器。"
}
JSON
    exit 60
fi

exec "$PY" "$CLIENT" "$@"
