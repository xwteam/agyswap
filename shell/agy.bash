# agy 启动函数（放进 ~/.bashrc）。只影响在终端里手动敲的 agy。
#  - 默认全权限：给 agy 加上 --dangerously-skip-permissions，所有工具权限请求自动批准。
#    不想要就把本文件里两处 --dangerously-skip-permissions 删掉。
#  - 交互界面默认挂在共享后台服务 agy-server 上：agyswap 换号后服务会被重启，开着的界面自动重连、
#    接着原来的对话、改用新号。只有下面白名单里的常见启动方式才挂；其它参数一律照旧单独运行。
#    挂不上（服务起不来、刚好被停掉、连不上）就自动退回单独运行，不会让 agy 打不开。
#  - 子命令（models/mcp/update…）原样透传。
# 临时不挂后台服务：AGY_NO_SERVER=1 agy；临时恢复权限询问、也不挂：command agy
__agy_server_ok() {
  while [ $# -gt 0 ]; do
    case "$1" in
      -c|--continue) shift ;;
      --model|--effort|--mode|-r|--resume|--conversation|-i|--prompt-interactive)
        [ $# -ge 2 ] || return 1
        case "$2" in -*) return 1 ;; esac   # 后面跟的像是另一个选项：拿不准，不挂
        shift 2 ;;
      --model=*|--effort=*|--mode=*|--resume=*|--conversation=*|--prompt-interactive=*) shift ;;
      *) return 1 ;;
    esac
  done
  return 0
}
# 挂到后台服务上跑一次界面。返回 97 = 没挂上（调用方退回单独运行）；其它 = agy 自己的退出码。
__agy_attach() {
  local lock="${AGY_FOLLOW_LOCK:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/agy-server.attach.lock}"
  ( : >>"$lock" ) 2>/dev/null || return 97
  (
    # 界面开着的时候一直拿着这把共享锁：跟班看到有人拿着，就不会因为「没人用」把服务停掉
    flock -s -w 20 9 || exit 97
    timeout -k 5 60 systemctl --user start agy-server.service >/dev/null 2>&1 || exit 97
    t0=$SECONDS
    command agy --server --dangerously-skip-permissions "$@"
    rc=$?
    # 几秒内就失败退出 = 没连上后台服务（实测 0.2 秒、退出码 1）；用过一阵再退、或被 Ctrl-C 结束的不算
    if [ "$rc" -ne 0 ] && [ "$rc" -lt 128 ] && [ $((SECONDS - t0)) -lt 5 ]; then exit 97; fi
    exit "$rc"
  ) 9>>"$lock"
}
agy() {
  case "${1:-}" in
    agent|agents|changelog|help|install|mcp|mic-serve|models|plugin|plugins|remote-control|update) command agy "$@"; return ;;
  esac
  if [ -z "${AGY_NO_SERVER:-}" ] && __agy_server_ok "$@"; then
    __agy_attach "$@"
    local rc=$?
    [ "$rc" -eq 97 ] || return "$rc"
  fi
  command agy --dangerously-skip-permissions "$@"
}
