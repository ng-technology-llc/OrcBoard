#!/bin/bash
# 新 Mac 或 Linux（Ubuntu）上一条命令装好看板：把 docs/setup.md 第 1–6 节做完，最后跑 orcboard doctor。
#
#   gh api repos/ng-technology-llc/OrcBoard/contents/install.sh -H 'Accept: application/vnd.github.raw' > /tmp/orcboard-install.sh && bash /tmp/orcboard-install.sh
#       先存成文件，取成功了才运行。不在检出里时，先把 orcboard clone 到 ~/project/orcboard（已有就用），再从那份检出接着做。
#   ./install.sh            在检出里：直接安装
#   ./install.sh --dry-run  只打印每一步要做什么：不写文件、不装东西、不调用 security add-generic-password，也不调用 Vault
#   ./install.sh --with-usage[=claude|agy] | --without-usage  可选：装 claude-swap（cswap）和 agy-swap（--without-usage 不装也不问；不传且在终端里会问）
#
# 每一步先检查，已经做好的打印「已有，跳过」，所以可以反复跑。
# Mac 上四处要人亲手做，脚本会停下来等：Homebrew 要的系统密码、Claude Code 登录（没登录时才要）、gh auth login、钥匙串里的 key。
# Linux 上不用 brew、不跑 sudo：缺 git、Python、gh、herdr、Codex 就停下，给出 apt 或官方安装页；自有技能由
# orcboard skills install 安装，外部技能（如 account-pool）按需读取不阻断安装；PATH 写进 ~/.profile；开机自启是 systemd 用户服务。要人亲手做的几处：
# Claude Code 登录（没登录时才要）、gh auth login、Vault 凭据（第 5、6 步改从 Vault 取 modelproxy key，docs/setup.md 第 4 节）、
# linger 没开时跑 sudo loginctl enable-linger（最后「还要你手工做的」里会列出）。
# Vault 里的位置可以用 ORCBOARD_VAULT_PROJECT、ORCBOARD_VAULT_ENV、ORCBOARD_VAULT_KEY 覆盖，写进取 key 脚本的是校验过的字面值。
# 安装前要设的环境变量，都没有默认值（docs/setup.md）：ORCBOARD_CODEX_BASE_URL（Codex 用的模型接口地址，不设就不写 Codex 的两份配置）、
# ORCBOARD_SKILLS_REPO（技能仓库，「组织/仓库」）、ORCBOARD_AGY_SWAP_REPO（agy-swap 的仓库，只有装 agy-swap 时要）。
# 脚本任何时候都不读取、不打印、不保存 key 的值。
# 只用 macOS 自带的 bash 3.2 能跑的写法，不依赖 Python 3.11。
set -eu

DRY_RUN=0
USAGE_CHOICE=""
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --with-usage) USAGE_CHOICE=both ;;
    --with-usage=claude) USAGE_CHOICE=claude ;;
    --with-usage=agy) USAGE_CHOICE=agy ;;
    --without-usage) USAGE_CHOICE=none ;;
    -h | --help)
      sed -n '2,20p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数：${arg}。用法：./install.sh [--dry-run] [--with-usage[=claude|agy]|--without-usage]" >&2
      exit 2
      ;;
  esac
done

say() { printf '%s\n' "$*"; }
step() { say ""; say "== $*"; }
skip() { say "  已有，跳过：$*"; }
die() { say "❌ $*" >&2; exit 1; }

# act <说明> <命令...>：dry-run 只打印；否则打印后执行，失败就停
act() {
  local desc=$1
  shift
  if [ "$DRY_RUN" = 1 ]; then
    say "  [dry-run] 将：$desc"
    return 0
  fi
  say "  → $desc"
  "$@"
}

# write_file <路径> <权限>：内容从标准输入读；dry-run 只打印
write_file() {
  if [ "$DRY_RUN" = 1 ]; then
    say "  [dry-run] 将写：$1（权限 $2）"
    return 0
  fi
  mkdir -p "$(dirname "$1")"
  cat > "$1"
  chmod "$2" "$1"
  say "  → 写出 $1（权限 $2）"
}

realpath_of() { python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"; }

has_python() { python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; }

has_node() {
  if command -v node >/dev/null 2>&1; then
    node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 20 ? 0 : 1)' >/dev/null 2>&1
  else
    return 1
  fi
}

find_brew() {
  if command -v brew >/dev/null 2>&1; then
    command -v brew
  elif [ -x /opt/homebrew/bin/brew ]; then
    echo /opt/homebrew/bin/brew
  elif [ -x /usr/local/bin/brew ]; then
    echo /usr/local/bin/brew
  fi
}

# 找到了 brew 但它不在 PATH 上（新开的终端常见）：把它的环境加进本脚本的 PATH
use_brew() {
  local bin
  bin=$(find_brew)
  if [ -n "$bin" ] && ! command -v brew >/dev/null 2>&1; then
    eval "$("$bin" shellenv)"
  fi
}

brew_install() { act "brew install $*" brew install "$@"; }

# 平台只判一次：先看 ORCBOARD_PLATFORM（darwin 或 linux，只给测试用，子进程也看得见），没有再看 uname -s
detect_platform() {
  case "${ORCBOARD_PLATFORM:-}" in
    darwin | linux)
      printf '%s\n' "$ORCBOARD_PLATFORM"
      return 0
      ;;
    "") ;;
    *)
      say "ORCBOARD_PLATFORM=${ORCBOARD_PLATFORM} 不认识：只能是 darwin 或 linux" >&2
      return 1
      ;;
  esac
  case "$(uname -s 2>/dev/null || true)" in
    Linux) echo linux ;;
    *) echo darwin ;;
  esac
}
PLATFORM=$(detect_platform) || exit 2

# Linux 上从 Vault 取 key 的位置（#2162）。安装时可以覆盖；不合规就在动手之前停下，什么也不写。
# 字符逐个列出，不用 A-Z 这类区间：区间在一些 locale 下会混进小写字母
UPPER=ABCDEFGHIJKLMNOPQRSTUVWXYZ
LOWER=abcdefghijklmnopqrstuvwxyz
DIGITS=0123456789
REPO=$(cd "$(dirname "$0")" && pwd -P)

_resolve_builtin_skill() {
  _skill=$1
  _rel=$2
  _env=${3:-}
  if [ -n "$_env" ]; then
    printf '%s\n' "$_env"
    return 0
  fi
  if [ -f "$REPO/skills/$_skill/$_rel" ]; then
    printf '%s\n' "$REPO/skills/$_skill/$_rel"
    return 0
  fi
  for _root in .claude/skills .codex/skills .agents/skills; do
    if [ -f "$HOME/$_root/$_skill/$_rel" ]; then
      printf '%s\n' "$HOME/$_root/$_skill/$_rel"
      return 0
    fi
  done
  printf '%s\n' "$REPO/skills/$_skill/$_rel"
}

_resolve_external_skill() {
  _skill=$1
  _rel=$2
  _env=${3:-}
  if [ -n "$_env" ]; then
    printf '%s\n' "$_env"
    return 0
  fi
  _cfg=${ORCBOARD_SKILLS_CONFIG:-$HOME/.config/orcboard/skills.json}
  if [ -f "$_cfg" ] && command -v python3 >/dev/null 2>&1; then
    _from_cfg=$(python3 -c '
import json, os, sys
from pathlib import Path
cfg_path, skill, rel = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    data = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
    val = data.get(skill) or (data.get("skills") or {}).get(skill)
    if isinstance(val, dict):
        val = val.get("path")
    if isinstance(val, str) and val.strip():
        p = Path(os.path.expanduser(val.strip()))
        if rel and p.is_dir():
            p = p / rel
        if p.is_file() if rel else p.exists():
            print(p)
except Exception:
    pass
' "$_cfg" "$_skill" "$_rel" 2>/dev/null || true)
    if [ -n "$_from_cfg" ]; then
      printf '%s\n' "$_from_cfg"
      return 0
    fi
  fi
  for _root in .claude/skills .codex/skills .agents/skills; do
    if [ -f "$HOME/$_root/$_skill/$_rel" ]; then
      printf '%s\n' "$HOME/$_root/$_skill/$_rel"
      return 0
    fi
  done
  printf '%s\n' "$HOME/.claude/skills/$_skill/$_rel"
}

VAULT_PROJECT_SET=0
if [ -n "${ORCBOARD_VAULT_PROJECT:-}" ]; then VAULT_PROJECT_SET=1; fi
VAULT_ENV_SET=0
if [ -n "${ORCBOARD_VAULT_ENV:-}" ]; then VAULT_ENV_SET=1; fi
VAULT_KEY_SET=0
if [ -n "${ORCBOARD_VAULT_KEY:-}" ]; then VAULT_KEY_SET=1; fi
VAULT_PROJECT=${ORCBOARD_VAULT_PROJECT:-orcboard}
VAULT_ENV=${ORCBOARD_VAULT_ENV:-production}
VAULT_KEY=${ORCBOARD_VAULT_KEY:-MODELPROXY_API_KEY}
VAULT_PY=$(_resolve_external_skill vault-project-secrets scripts/vault_project_secrets.py "${ORCBOARD_VAULT_PY:-}")
if [ "$PLATFORM" = linux ]; then
  # project、env 只允许字母、数字和 -，首尾是字母或数字；key 要以大写字母开头，后面只有大写字母、数字和 _（Vault 的命名规则）
  case "$VAULT_PROJECT" in
    "" | -* | *- | *[!"$UPPER$LOWER$DIGITS"-]*) die "ORCBOARD_VAULT_PROJECT 不合规：只能用字母、数字和 -，首尾要是字母或数字。没有写任何文件" ;;
  esac
  case "$VAULT_ENV" in
    "" | -* | *- | *[!"$UPPER$LOWER$DIGITS"-]*) die "ORCBOARD_VAULT_ENV 不合规：只能用字母、数字和 -，首尾要是字母或数字。没有写任何文件" ;;
  esac
  case "$VAULT_KEY" in
    "" | [!"$UPPER"]* | *[!"$UPPER$DIGITS"_]*) die "ORCBOARD_VAULT_KEY 不合规：要以大写字母开头，只能用大写字母、数字和 _。没有写任何文件" ;;
  esac
  # 取 key 脚本里路径用单引号括起来；路径里有单引号就括不住，干脆不支持
  case "$HOME" in
    *"'"*) die "HOME（${HOME}）里有单引号，取 key 脚本写不进这个路径。没有写任何文件" ;;
  esac
  case "$VAULT_PY" in
    *"'"*) die "VAULT_PY（${VAULT_PY}）里有单引号，取 key 脚本写不进这个路径。没有写任何文件" ;;
  esac
fi

# 写进 Codex 两份配置的模型接口地址，没有默认值；写在 TOML 的双引号里，带空白、引号、反斜杠的不收
CODEX_BASE_URL=${ORCBOARD_CODEX_BASE_URL:-}
case "$CODEX_BASE_URL" in
  "") ;;
  *[[:space:][:cntrl:]]* | *\"* | *\'* | *\\*) die "ORCBOARD_CODEX_BASE_URL 不合规：不能带空白、引号或反斜杠。没有写任何文件" ;;
  http://?* | https://?*) ;;
  *) die "ORCBOARD_CODEX_BASE_URL 不合规：要以 http:// 或 https:// 开头。没有写任何文件" ;;
esac

# check_repo_var <变量名> <值>：空着可以；不空就要是「组织/仓库」
check_repo_var() {
  if [ -z "$2" ]; then return 0; fi
  case "${2%%/*}" in
    "" | [-.]* | *[!"$UPPER$LOWER$DIGITS"._-]*) die "$1 不合规：要写成「组织/仓库」。没有写任何文件" ;;
  esac
  case "${2#*/}" in
    "" | "$2" | [-.]* | *[!"$UPPER$LOWER$DIGITS"._-]*) die "$1 不合规：要写成「组织/仓库」。没有写任何文件" ;;
  esac
}
SKILLS_REPO=${ORCBOARD_SKILLS_REPO:-}
AGY_SWAP_REPO=${ORCBOARD_AGY_SWAP_REPO:-}
check_repo_var ORCBOARD_SKILLS_REPO "$SKILLS_REPO"
check_repo_var ORCBOARD_AGY_SWAP_REPO "$AGY_SWAP_REPO"
SKILLS_NAME=${SKILLS_REPO##*/}

# vault_check：第 6 步用 Vault 技能核对 key 在不在。不带 --reveal（值被换成 ***），输出丢掉，只看退出码
vault_check() {
  env -u CF_ACCESS_CLIENT_ID -u CF_ACCESS_CLIENT_SECRET -u VAULT_TOKEN -u VAULT_ADDR \
    "$python_bin" -E -s "$VAULT_PY" get-key --project "$VAULT_PROJECT" --env "$VAULT_ENV" --key "$VAULT_KEY" \
    </dev/null >/dev/null 2>&1
}

LOCAL_BIN=$HOME/.local/bin
case ":$PATH:" in
  *":$LOCAL_BIN:"*) LOCAL_BIN_ON_PATH=1 ;;
  *) LOCAL_BIN_ON_PATH=0 ;;
esac
manual_log=""

# ---------------------------------------------------------------- 0. 不在检出里：先取得检出
# 经上面的 gh api 那一行拉起时，这里不是 orcboard 检出：
# ~/project/orcboard 没有就 gh repo clone 过去，有就直接用，然后从那份检出接着做。
if [ ! -f "$REPO/install.sh" ] || [ ! -f "$REPO/orcboard" ] || [ ! -f "$REPO/tools/doctor.py" ]; then
  step "0. 不在 orcboard 检出里运行：取得检出（不用先手动 clone）"
  if ! command -v gh >/dev/null 2>&1; then
    if [ "$PLATFORM" = linux ]; then
      die "没有 gh。先装 gh（Ubuntu：sudo apt install gh，或照官方安装页 https://github.com/cli/cli/blob/trunk/docs/install_linux.md），gh auth login 登录后，重跑这一行命令"
    fi
    die "没有 gh。先装 Homebrew（官方命令见 docs/setup.md）再 brew install gh，gh auth login 登录后，重跑这一行命令"
  fi
  checkout=$HOME/project/orcboard
  if [ -f "$checkout/install.sh" ] && [ -f "$checkout/orcboard" ]; then
    skip "${checkout}（已有 orcboard 检出，直接用）"
  elif [ -e "$checkout" ]; then
    die "$checkout 已存在，但不是 orcboard 检出；挪开它或手动处理后重跑"
  elif [ "$DRY_RUN" = 1 ]; then
    say "  [dry-run] 将：gh repo clone ng-technology-llc/OrcBoard ${checkout}，然后从那份检出接着做"
    say ""
    say "dry-run 结束：没有写任何文件，也没有装任何东西。"
    exit 0
  else
    if ! gh auth status >/dev/null 2>&1; then
      say "  clone 需要先登录 GitHub"
      gh auth login
    fi
    mkdir -p "$HOME/project"
    say "  → gh repo clone ng-technology-llc/OrcBoard $checkout"
    gh repo clone ng-technology-llc/OrcBoard "$checkout"
  fi
  if [ "$DRY_RUN" = 1 ]; then
    say "  [dry-run] 将：从 $checkout/install.sh 接着做"
  fi
  exec bash "$checkout/install.sh" "$@"
fi

if [ -z "$USAGE_CHOICE" ]; then
  if [ -t 0 ] || [ "${ORCBOARD_INSTALL_ASK:-}" = 1 ]; then
    printf '%s' "看板可以显示 Claude 和 agy 各账号的剩余用量，要装 claude-swap（cswap）和 agy-swap。装哪个？1 两个都装，2 只装 claude-swap，3 只装 agy-swap，直接回车不装："
    usage_reply=""
    read -r usage_reply || true
    case "$usage_reply" in
      1) USAGE_CHOICE=both ;;
      2) USAGE_CHOICE=claude ;;
      3) USAGE_CHOICE=agy ;;
      *) USAGE_CHOICE=none ;;
    esac
  else
    USAGE_CHOICE=none
    say "未选：不装用量工具（要装：./install.sh --with-usage）"
  fi
fi

# ---------------------------------------------------------------- 1. 工具
# need_tool <说明>：Linux 上缺工具时停下（不 sudo、不 apt，只给提示）；dry-run 只打印，接着往下看
need_tool() {
  if [ "$DRY_RUN" = 1 ]; then
    say "  [dry-run] $1。真装时会停在这里"
  else
    die "$1。装好后重跑 ./install.sh"
  fi
}

USE_HC=0
USE_HERDR=0
if command -v hc >/dev/null 2>&1 && { ! command -v herdr >/dev/null 2>&1 || [ -n "${HC_TERMINAL_ID:-}" ]; }; then
  USE_HC=1
elif command -v herdr >/dev/null 2>&1; then
  USE_HERDR=1
fi

if [ "$PLATFORM" = linux ]; then
  step "1. 工具：git、Python 3.11 以上、gh、hc/herdr、Claude Code、Codex（docs/setup.md 第 1 步）"
  if git --version >/dev/null 2>&1; then
    skip "git"
  else
    need_tool "没有 git：sudo apt install git，或照官方安装页 https://git-scm.com/download/linux"
  fi
  if has_python; then
    skip "Python 3.11 以上（$(python3 -V 2>&1)）"
  else
    need_tool "没有 Python 3.11 以上的 python3：sudo apt install python3（系统自带的版本要 3.11 以上），或照官方安装页 https://www.python.org/downloads/"
  fi
  if command -v gh >/dev/null 2>&1; then
    skip "gh"
  else
    need_tool "没有 gh：sudo apt install gh，或照官方安装页 https://github.com/cli/cli/blob/trunk/docs/install_linux.md"
  fi
  if [ "$USE_HC" = 1 ]; then
    skip "hc"
  elif command -v herdr >/dev/null 2>&1; then
    skip "herdr"
  else
    need_tool "没有 hc 或 herdr：安装 hc 或照官方安装页 https://herdr.dev 装 herdr 0.9.5 以上"
  fi
else
  step "1. 工具：git、Homebrew、Python 3.11 以上、gh、hc/herdr、Claude Code、Codex（docs/setup.md 第 1 步）"
  if git --version >/dev/null 2>&1; then
    skip "git"
  elif [ "$DRY_RUN" = 1 ]; then
    say "  [dry-run] 将：xcode-select --install（弹出安装窗口，装完重跑）"
  else
    xcode-select --install >/dev/null 2>&1 || true
    die "git 还没有。已弹出 Command Line Tools 的安装窗口；装完后重跑 ./install.sh"
  fi

  use_brew
  if [ -n "$(find_brew)" ]; then
    skip "Homebrew（$(find_brew)）"
  else
    # shellcheck disable=SC2016 # 单引号里的 $(...) 要等 sh -c 再展开，这是故意的
    act "安装 Homebrew（官方安装命令；它会自己向你要系统密码）" \
      sh -c '/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
    use_brew
    if [ "$DRY_RUN" = 0 ] && [ -z "$(find_brew)" ]; then
      die "Homebrew 装完了还找不到 brew；看上面的输出"
    fi
  fi

  if has_python; then
    skip "Python 3.11 以上（$(python3 -V 2>&1)）"
  else
    brew_install python
    if [ "$DRY_RUN" = 0 ] && ! has_python; then
      die "装完 Python 后 python3 仍不是 3.11 以上；检查 PATH 上的 python3"
    fi
  fi

  if command -v gh >/dev/null 2>&1; then skip "gh"; else brew_install gh; fi
  if [ "$USE_HC" = 1 ]; then
    skip "hc"
  elif command -v herdr >/dev/null 2>&1; then
    skip "herdr"
  else
    brew_install herdr
  fi
fi

if has_node; then
  skip "Node.js 20 以上（$(node -v 2>&1)）"
else
  if [ "$PLATFORM" = linux ]; then
    say "  没有 Node.js 20 以上（编译前端新页面需要）；照官方安装页 https://nodejs.org/en/download 安装（apt 自带的版本常常低于 20）"
  else
    say "  没有 Node.js 20 以上（编译前端新页面需要）；运行 brew install node 或从 https://nodejs.org 安装"
  fi
fi

if command -v claude >/dev/null 2>&1; then
  skip "Claude Code（claude）"
else
  act "安装 Claude Code（官方原生安装，装到 ~/.local/bin）" sh -c 'curl -fsSL https://claude.ai/install.sh | bash'
  if [ "$DRY_RUN" = 0 ]; then
    PATH="$LOCAL_BIN:$PATH"
    export PATH
  fi
fi

# Claude Code 要登录：lead 和 Claude 工人都用它。只看 claude auth status --json 的 loggedIn，不读凭据
claude_logged_in() {
  claude auth status --json 2>/dev/null | grep -Eq '"loggedIn"[[:space:]]*:[[:space:]]*true'
}
if claude_logged_in; then
  skip "Claude Code 已登录（claude auth status）"
elif [ "$DRY_RUN" = 1 ]; then
  say "  [dry-run] 将：claude auth login（交互式：按提示在浏览器里完成登录）"
else
  act "claude auth login（交互式：按提示在浏览器里完成登录）" claude auth login
  claude_logged_in || die "claude auth login 之后仍未登录；看上面的输出，修好后重跑 ./install.sh"
fi

if command -v codex >/dev/null 2>&1; then
  skip "Codex CLI（codex）"
elif [ "$PLATFORM" = linux ]; then
  need_tool "没有 Codex CLI（codex）：照官方安装说明 https://github.com/openai/codex 装好，codex 要在 PATH 上"
else
  brew_install --cask codex
fi

if [ "$USE_HERDR" = 1 ]; then
  integ=$(herdr integration status 2>/dev/null || true)
  case "$integ" in
    *"claude: current"*) skip "herdr 的 Claude Code 集成" ;;
    *) act "herdr integration install claude" herdr integration install claude ;;
  esac
  say "  注意：herdr 的服务要先启动一次 Herdr；doctor 的 herdr server 行会报告。"
elif [ "$USE_HC" = 1 ]; then
  skip "终端集成（当前使用 hc，跳过 herdr integration）"
fi

# ---------------------------------------------------------------- 2. GitHub 登录
step "2. GitHub 登录与仓库权限（docs/setup.md 第 5 步）"
gh_ready=0
if gh auth status >/dev/null 2>&1; then
  skip "gh auth（已登录）"
  gh_ready=1
else
  act "gh auth login（交互式：按提示在浏览器里完成）" gh auth login
  if [ "$DRY_RUN" = 0 ]; then gh_ready=1; fi
fi

# 只读：当前账号对看板仓库和技能仓库（设了 ORCBOARD_SKILLS_REPO 才看）要能读（pull）。没有写权限（push）只提醒，不停。
write_reminder=""
# check_repo_access <组织/仓库>
check_repo_access() {
  repo=${1##*/}
  pull=$(gh api "repos/$1" --jq .permissions.pull 2>/dev/null || true)
  if [ "$pull" != "true" ]; then
    die "当前 GitHub 账号 ${gh_login} 没有 ${repo} 的权限，请让组织管理员把你加进去（${1}）"
  fi
  push=$(gh api "repos/$1" --jq .permissions.push 2>/dev/null || true)
  if [ "$push" != "true" ]; then write_reminder="${write_reminder} ${repo}"; fi
}
if [ "$gh_ready" = 1 ]; then
  gh_login=$(gh api user --jq .login 2>/dev/null || true)
  if [ -z "$gh_login" ]; then gh_login="（读不到账号名）"; fi
  check_repo_access ng-technology-llc/OrcBoard
  if [ -n "$SKILLS_REPO" ]; then check_repo_access "$SKILLS_REPO"; fi
  if [ -n "$write_reminder" ]; then
    say "  账号 ${gh_login} 能读${write_reminder}，但没有写权限（push）；装完会再提醒。"
  else
    say "  账号 ${gh_login} 对 orcboard${SKILLS_NAME:+、${SKILLS_NAME}} ${SKILLS_NAME:+都}有读写权限"
  fi
else
  say "  [dry-run] 登录后才能检查仓库权限，这里先跳过"
fi

# ---------------------------------------------------------------- 3. skills
step "3. 安装自有 skills 并检查外部技能（docs/setup.md 第 3 步）"
if [ "$DRY_RUN" = 1 ]; then
  act "orcboard skills install（安装 OrcBoard 自有技能 lead、catch-up 到 ~/.claude/skills、~/.codex/skills、~/.agents/skills）" "$REPO/orcboard" skills install
else
  say "  → orcboard skills install（安装 OrcBoard 自有技能 lead、catch-up）"
  skills_rc=0
  "$REPO/orcboard" skills install || skills_rc=$?
  if [ "$skills_rc" -eq 3 ]; then
    say "  注意：目标位置存在外部同步或未托管目录（退出 3），已按迁移指引保留原目录；继续完成后续安装步骤"
  elif [ "$skills_rc" -ne 0 ]; then
    die "orcboard skills install 失败（退出码 ${skills_rc}）"
  fi
fi

lead_skill=$(_resolve_builtin_skill lead SKILL.md)
pool_py=$(_resolve_external_skill account-pool scripts/pool.py "${LEAD_POOL_SCRIPT:-}")
herdr_skill=$(_resolve_external_skill herdr SKILL.md "${ORCBOARD_HERDR_SKILL:-}")
herdr_skill_ok=1
if [ "$USE_HERDR" = 1 ] && [ ! -f "$herdr_skill" ]; then
  herdr_skill_ok=0
fi
if [ -f "$lead_skill" ] && [ -f "$pool_py" ] && [ "$herdr_skill_ok" = 1 ]; then
  if [ "$USE_HERDR" = 1 ]; then
    skip "skills（lead、herdr、account-pool 已就绪）"
  else
    skip "skills（lead、account-pool 已就绪）"
  fi
else
  missing_ext=""
  if [ ! -f "$pool_py" ]; then missing_ext="account-pool"; fi
  if [ "$herdr_skill_ok" = 0 ]; then missing_ext="${missing_ext:+$missing_ext、}herdr"; fi
  if [ -n "$missing_ext" ]; then
    if [ -n "$SKILLS_REPO" ]; then
      say "  注意：外部技能（${missing_ext}）未就绪；多账号调度或旧 herdr 集成可由外部技能仓库（${SKILLS_REPO}）按需提供，不阻断 OrcBoard 安装"
    else
      say "  注意：外部技能（${missing_ext}）未就绪（已查 ~/.claude/skills、~/.codex/skills、~/.agents/skills）；如需多账号调度或旧 herdr 集成，可由外部技能仓库或 ~/.config/orcboard/skills.json 提供，不阻断 OrcBoard 安装"
    fi
  fi
fi

# ---------------------------------------------------------------- 4. orcboard 命令与 PATH
step "4. orcboard 命令与 PATH（docs/setup.md 第 2 步）"
link=$LOCAL_BIN/orcboard
if [ -e "$link" ] || [ -L "$link" ]; then
  skip "$link"
  linked=$(realpath_of "$link")
  if [ "$linked" != "$(realpath_of "$REPO/orcboard")" ]; then
    say "  注意：$link 指向 ${linked}，不是本仓库的 orcboard。没有改它；doctor 认同同一仓库的其他检出。"
  fi
elif [ "$DRY_RUN" = 1 ]; then
  say "  [dry-run] 将：ln -s $REPO/orcboard $link"
else
  mkdir -p "$LOCAL_BIN"
  ln -s "$REPO/orcboard" "$link"
  say "  → 链接 $link → $REPO/orcboard"
fi

# Mac 写 ~/.zprofile（zsh 的登录 shell 读它）；Linux 写 ~/.profile（Ubuntu 自带的那份在 ~/.local/bin 存在时已会加进 PATH）
if [ "$PLATFORM" = linux ]; then rc_file=$HOME/.profile; else rc_file=$HOME/.zprofile; fi
if [ "$LOCAL_BIN_ON_PATH" = 1 ]; then
  skip "$LOCAL_BIN 已在 PATH 上"
elif grep -qF '.local/bin' "$rc_file" 2>/dev/null; then
  skip "$rc_file 里已有 .local/bin 的 PATH 行"
elif [ "$DRY_RUN" = 1 ]; then
  say "  [dry-run] 将：在 $rc_file 末尾追加 export PATH=\"\$HOME/.local/bin:\$PATH\""
else
  # shellcheck disable=SC2016 # 写进去的是字面的 ${HOME}，要在新终端里展开
  printf '%s\n' 'export PATH="$HOME/.local/bin:$PATH"' >> "$rc_file"
  say "  → 已在 $rc_file 末尾追加：export PATH=\"\$HOME/.local/bin:\$PATH\"（新开终端生效）"
fi

# ---------------------------------------------------------------- 4b. 答题钩子（#1385）
# 装进 ~/.claude/settings.json 的 hooks.PermissionRequest。已装（hooks status 退出 0）就跳过；
# 读不懂的设置文件 hooks on 不会覆盖，这里停下来让人修。
step "4b. 答题钩子：装进 Claude Code 设置（已装就跳过）"
if "$REPO/orcboard" hooks status >/dev/null 2>&1; then
  skip "$HOME/.claude/settings.json 里的答题钩子"
elif ! act "orcboard hooks on（装进 ~/.claude/settings.json，改前留一份备份）" "$REPO/orcboard" hooks on; then
  die "orcboard hooks on 失败；看上面的原因（读不懂的设置文件没有被改动）"
fi

# ---------------------------------------------------------------- 5. Codex 配置
step "5. Codex 配置（docs/setup.md 第 4 步）"
codex_dir=$HOME/.codex
config=$codex_dir/config.toml
profile=$codex_dir/modelproxy.config.toml
token=$codex_dir/bin/modelproxy-token
# 取 key 的脚本里写的是本机 security 的绝对路径（找不到就用 macOS 的默认位置）
security_bin=$(command -v security 2>/dev/null || echo /usr/bin/security)

# 两份配置内容相同：默认 provider 与 worker profile 都是 modelproxy，取 key 都走 auth.command
modelproxy_toml() {
  cat <<EOF
model_provider = "modelproxy"

[model_providers.modelproxy]
name = "Model proxy"
base_url = "$CODEX_BASE_URL"
wire_api = "responses"

[model_providers.modelproxy.auth]
command = "$token"
timeout_ms = 5000
EOF
}

# write_codex_toml <路径>：没设接口地址就不写，说明缺什么，接着做后面的步骤
write_codex_toml() {
  if [ -z "$CODEX_BASE_URL" ]; then
    say "  没有设 ORCBOARD_CODEX_BASE_URL，没写 ${1}；把它设成模型接口地址后重跑 ./install.sh"
  else
    modelproxy_toml | write_file "$1" 600
  fi
}

if [ -f "$config" ]; then
  skip "${config}（已有，不改）"
  for want in 'model_provider =' '[model_providers.modelproxy]' '[model_providers.modelproxy.auth]'; do
    grep -qF "$want" "$config" || say "  缺：${want}（doctor 会报告；按 docs/setup.md 第 4 步补上）"
  done
else
  write_codex_toml "$config"
fi

if [ -f "$profile" ]; then
  skip "${profile}（已有，不改）"
else
  write_codex_toml "$profile"
fi

if [ "$PLATFORM" = linux ]; then
  # 取 key 脚本里写的是安装时解析出的 python3 绝对路径
  python_bin=$(command -v python3 2>/dev/null || true)
  case "$python_bin" in
    /*) ;;
    *) die "找不到 python3 的绝对路径（command -v python3 得到「${python_bin}」）；装好 Python 3.11 以上后重跑 ./install.sh" ;;
  esac
  case "$python_bin" in
    *"'"*) die "python3 的路径（${python_bin}）里有单引号，取 key 脚本写不进这个路径" ;;
  esac
fi

if [ "$PLATFORM" = linux ]; then
  if [ ! -f "$VAULT_PY" ]; then
    if [ "$DRY_RUN" = 1 ]; then
      say "  [dry-run] 没有 ${VAULT_PY}，跳过写 ${token}"
    else
      say "  缺少 ${VAULT_PY}，暂不写 ${token}"
    fi
  else
    token_state="refresh"
    if [ -f "$token" ]; then
      vault_token_info=$("$python_bin" -I -c '
import os, re, shlex, sys
from pathlib import Path
token_path, current_vault, cur_project, cur_env, cur_key, set_project, set_env, set_key = sys.argv[1:9]
proj_env_re = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
key_re = re.compile(r"^[A-Z][A-Z0-9_]*$")
def emit(state, proj, env, key):
    sys.stdout.write(f"{state} {proj} {env} {key}\n")
    sys.exit(0)
try:
    text = Path(token_path).read_text(encoding="utf-8", errors="replace")
except OSError:
    emit("skip", cur_project, cur_env, cur_key)
if "# 从 Vault 取 modelproxy key" not in text:
    emit("skip", cur_project, cur_env, cur_key)
try:
    tokens = shlex.split(text, comments=True)
except ValueError:
    tokens = []
recorded = None
rec_project = None
rec_env = None
rec_key = None
for idx, tok in enumerate(tokens):
    if tok == "-c" and idx + 2 < len(tokens):
        cand = tokens[idx + 2]
        if cand and not re.match(r"^(?:\d*[<>]|&>)", cand):
            recorded = cand
            if idx + 3 < len(tokens) and proj_env_re.fullmatch(tokens[idx + 3]):
                rec_project = tokens[idx + 3]
            if idx + 4 < len(tokens) and proj_env_re.fullmatch(tokens[idx + 4]):
                rec_env = tokens[idx + 4]
            if idx + 5 < len(tokens) and key_re.fullmatch(tokens[idx + 5]):
                rec_key = tokens[idx + 5]
        break
if not recorded:
    emit("keep_unparsed", cur_project, cur_env, cur_key)
next_project = cur_project if set_project == "1" or not rec_project else rec_project
next_env = cur_env if set_env == "1" or not rec_env else rec_env
next_key = cur_key if set_key == "1" or not rec_key else rec_key
needs_refresh = (
    not os.path.isfile(recorded)
    or recorded != current_vault
    or next_project != rec_project
    or next_env != rec_env
    or next_key != rec_key
)
emit("refresh" if needs_refresh else "skip", next_project, next_env, next_key)
' "$token" "$VAULT_PY" "$VAULT_PROJECT" "$VAULT_ENV" "$VAULT_KEY" "$VAULT_PROJECT_SET" "$VAULT_ENV_SET" "$VAULT_KEY_SET")
      IFS=' ' read -r token_state VAULT_PROJECT VAULT_ENV VAULT_KEY <<EOF
$vault_token_info
EOF
    fi
    if [ "$token_state" = refresh ]; then
      # Linux 没有钥匙串：同一个 Python 进程起 Vault 子进程、读它的输出、看退出码，把 value 原样写到标准输出。
      # 值不进 shell 变量，也不进任何进程的命令行参数；Vault 路径、python3 路径和位置都是安装时定下的字面值。
      # 调 Vault 前去掉调用方环境里的 Vault 变量，固定走 Vault 技能自己的凭据声明文件；两步的标准错误都丢掉。
      write_file "$token" 700 <<EOF
#!/bin/sh
# 从 Vault 取 modelproxy key（install.sh 第 5 步写出，docs/setup.md 第 4 节）。取不到时退出 1，标准输出什么也不打。
exec /usr/bin/env -u CF_ACCESS_CLIENT_ID -u CF_ACCESS_CLIENT_SECRET -u VAULT_TOKEN -u VAULT_ADDR \\
  '$python_bin' -I -c '
import json, subprocess, sys
vault, project, env, key = sys.argv[1:5]
try:
    done = subprocess.run(
        [sys.executable, "-E", "-s", vault, "get-key", "--project", project, "--env", env, "--key", key, "--reveal"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    if done.returncode != 0:
        sys.exit(1)
    value = json.loads(done.stdout).get("value")
except Exception:
    sys.exit(1)
if not isinstance(value, str) or not value:
    sys.exit(1)
sys.stdout.write(value)
' '$VAULT_PY' '$VAULT_PROJECT' '$VAULT_ENV' '$VAULT_KEY' 2>/dev/null
EOF
    elif [ "$token_state" = keep_unparsed ]; then
      say "  ${token} 含有第 5 步注释但无法解析 Vault 路径，保留原文件不改"
    else
      skip "$token"
    fi
  fi
elif [ -f "$token" ]; then
  skip "$token"
else
  write_file "$token" 700 <<EOF
#!/bin/sh
k=\$($security_bin find-generic-password -s orcboard-proxy-api-key -a modelproxy -w 2>/dev/null) || exit 1
[ -n "\$k" ] || exit 1
printf '%s' "\$k"
EOF
fi

# ---------------------------------------------------------------- 5b. 角色表
# 机器级角色设置 ~/.config/lead/roles.local.json 是可选的。已有就不改；没有时不建，用领队技能自带的默认表。
step "5b. 角色表：看本机有没有自己的设置（docs/setup.md 第 4 节末尾）"
roles_dst=$HOME/.config/lead/roles.local.json
if [ -f "$roles_dst" ]; then
  skip "${roles_dst}（已有，不改）"
else
  say "  这台机器没有自己的角色设置，派工用领队技能自带的默认表；装好后在看板的「工人用的模型」页可以看到每个角色用哪个模型"
fi

# ---------------------------------------------------------------- 6. 钥匙串里的 key（Linux 上：Vault 里的 key）
if [ "$PLATFORM" = linux ]; then
  step "6. Vault 里的 modelproxy key（docs/setup.md 第 4 步）"
  where="Vault 的 ${VAULT_PROJECT}/${VAULT_ENV} 里的 ${VAULT_KEY}"
  if [ ! -f "$VAULT_PY" ]; then
    if [ "$DRY_RUN" = 1 ]; then
      say "  [dry-run] 没有 ${VAULT_PY}：vault-project-secrets 技能还没投递到这台机器，真装时会停在这里"
    else
      die "没有 ${VAULT_PY}：vault-project-secrets 技能还没投递到这台机器。先把技能同步过来（docs/setup.md 第 3 步），再重跑 ./install.sh"
    fi
  elif [ "$DRY_RUN" = 1 ]; then
    say "  [dry-run] 将：用 Vault 技能核对 ${where} 在不在（get-key 不带 --reveal，输出丢掉，只看退出码）"
  elif vault_check; then
    skip "$where"
  else
    die "用 Vault 技能核对 ${where} 没通过（get-key 退出非 0）。按 vault-project-secrets 技能的 SKILL.md 配好凭据：在带着完整凭据的终端里跑一次 python3 ${VAULT_PY} configure，再用 check-access 看令牌有没有权限、用 list-keys --project ${VAULT_PROJECT} --env ${VAULT_ENV} 看 key 在不在（只看名字）。脚本不替你配；配好后重跑 ./install.sh"
  fi
else
  step "6. 钥匙串里的 modelproxy key（docs/setup.md 第 4 步）"
  # 只看退出码：不带 -w，也不把输出存下来
  if security find-generic-password -s orcboard-proxy-api-key -a modelproxy >/dev/null 2>&1; then
    skip "钥匙串条目 orcboard-proxy-api-key（账号 modelproxy）"
  else
    act "security add-generic-password -s orcboard-proxy-api-key -a modelproxy -w（-w 后不带值：提示出来后由你输入 key，脚本不接触它）" \
      security add-generic-password -s orcboard-proxy-api-key -a modelproxy -w
  fi
fi

# ---------------------------------------------------------------- 7. 开机自启
step "7. 开机自启（docs/setup.md 第 6 步）"
if [ "$PLATFORM" = linux ]; then
  # 从 Mac 经 SSH 转发打开时，浏览器发来的 Host 是 Mac 上的 127.0.0.1:7789（web/access.py 默认只认 7788）。
  # shell 里已有的 ORCBOARD_ALLOWED_HOSTS 保留，只补上缺的那两个
  hosts=${ORCBOARD_ALLOWED_HOSTS:-}
  for h in 127.0.0.1:7789 localhost:7789; do
    case ",$(printf '%s' "$hosts" | tr -d ' ')," in
      *",$h,"*) ;;
      *) hosts=${hosts:+$hosts,}$h ;;
    esac
  done
  unit=$HOME/.config/systemd/user/orcboard.service
  if [ -f "$unit" ]; then
    skip "${unit}（要刷新环境快照，手动跑 orcboard autostart on）"
    if ! grep -qF '127.0.0.1:7789' "$unit"; then
      say "  注意：单元里的 ORCBOARD_ALLOWED_HOSTS 没有 127.0.0.1:7789，从 Mac 经 SSH 转发打开会 403。跑一次：ORCBOARD_ALLOWED_HOSTS=${hosts} orcboard autostart on"
    fi
  elif ! act "ORCBOARD_ALLOWED_HOSTS=${hosts} orcboard autostart on（systemd 用户服务）" \
    env ORCBOARD_ALLOWED_HOSTS="$hosts" "$REPO/orcboard" autostart on; then
    die "orcboard autostart on 失败；看上面的输出"
  fi
else
  plist=$HOME/Library/LaunchAgents/orcboard.plist
  if [ -f "$plist" ]; then
    skip "${plist}（要刷新 PATH 快照，手动跑 orcboard autostart on）"
  elif ! act "orcboard autostart on" "$REPO/orcboard" autostart on; then
    die "orcboard autostart on 失败；看上面的输出"
  fi
fi

# ---------------------------------------------------------------- 7b. 编译前端页面
if [ -f "$REPO/ui/package.json" ]; then
  step "7b. 编译前端页面（docs/setup.md）"
  if has_node; then
    act "orcboard ui-build（首次编译新页面）" "$REPO/orcboard" ui-build
  else
    say "  没有 Node.js 20 以上，跳过页面编译；装好 Node.js 后运行 orcboard ui-build"
  fi
fi

# ---------------------------------------------------------------- 7c. 可选：用量工具
usage_fail() { say "  ❌ 装 $1 失败，看上面的输出；看板不显示这部分用量，其他功能不受影响"; }

step "7c. 可选：用量工具（docs/setup.md「可选：看板显示各账号剩余用量」）"
if [ "$USAGE_CHOICE" = none ]; then
  say "  未选，跳过"
else
  want_claude=0
  want_agy=0
  case "$USAGE_CHOICE" in
    both) want_claude=1; want_agy=1 ;;
    claude) want_claude=1 ;;
    agy) want_agy=1 ;;
  esac

  need_uv=0
  if [ "$want_claude" = 1 ] && ! command -v cswap >/dev/null 2>&1; then need_uv=1; fi
  if [ "$want_agy" = 1 ] && ! command -v agy-swap >/dev/null 2>&1; then need_uv=1; fi

  uv_ok=1
  if [ "$need_uv" = 1 ]; then
    if command -v uv >/dev/null 2>&1; then
      skip "uv"
    elif [ "$PLATFORM" = linux ]; then
      if ! act "安装 uv（官方安装脚本，装到 ~/.local/bin）" sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'; then
        usage_fail "uv"
        uv_ok=0
      elif [ "$DRY_RUN" = 0 ]; then
        PATH="$LOCAL_BIN:$PATH"
        export PATH
      fi
    else
      if ! brew_install uv; then
        usage_fail "uv"
        uv_ok=0
      fi
    fi
    if [ "$uv_ok" = 1 ] && [ "$DRY_RUN" = 0 ] && ! command -v uv >/dev/null 2>&1; then
      usage_fail "uv"
      uv_ok=0
    fi
  fi

  usage_installed=0
  if [ "$want_claude" = 1 ]; then
    if command -v cswap >/dev/null 2>&1; then
      cswap_ver=$(cswap --version 2>/dev/null | head -n 1 || true)
      if [ -n "$cswap_ver" ]; then
        skip "claude-swap（${cswap_ver}）"
      else
        skip "claude-swap"
      fi
      usage_installed=1
    elif [ "$uv_ok" = 1 ]; then
      if act "uv tool install claude-swap" uv tool install claude-swap; then
        usage_installed=1
      else
        usage_fail "claude-swap"
      fi
    fi
  fi

  if [ "$want_agy" = 1 ]; then
    agy_dir=$HOME/project/agy-swap
    if command -v agy-swap >/dev/null 2>&1; then
      skip "agy-swap"
      usage_installed=1
    elif [ "$uv_ok" = 1 ]; then
      agy_ready=0
      if [ -f "$agy_dir/pyproject.toml" ]; then
        skip "${agy_dir}（已有 agy-swap 检出，直接用）"
        agy_ready=1
      elif [ -e "$agy_dir" ] || [ -L "$agy_dir" ]; then
        say "  ${agy_dir} 已存在，但不是 agy-swap 检出（缺少 pyproject.toml），跳过 agy-swap"
      elif [ -z "$AGY_SWAP_REPO" ]; then
        say "  没有设 ORCBOARD_AGY_SWAP_REPO（agy-swap 的「组织/仓库」），跳过 agy-swap"
      elif [ "$DRY_RUN" = 1 ]; then
        act "gh repo clone $AGY_SWAP_REPO ${agy_dir}" gh repo clone "$AGY_SWAP_REPO" "$agy_dir"
        agy_ready=1
      else
        agy_pull=$(gh api "repos/$AGY_SWAP_REPO" --jq .permissions.pull 2>/dev/null || true)
        if [ "$agy_pull" != "true" ]; then
          say "  当前 GitHub 账号没有 $AGY_SWAP_REPO 的权限，跳过 agy-swap"
        elif ! mkdir -p "$HOME/project" || ! act "gh repo clone $AGY_SWAP_REPO ${agy_dir}" gh repo clone "$AGY_SWAP_REPO" "$agy_dir"; then
          usage_fail "agy-swap"
        else
          agy_ready=1
        fi
      fi

      if [ "$agy_ready" = 1 ]; then
        if act "uv tool install --from ${agy_dir} agy-swap" uv tool install --from "$agy_dir" agy-swap; then
          usage_installed=1
        else
          usage_fail "agy-swap"
        fi
      fi
    fi
  fi

  if [ "$DRY_RUN" = 0 ] && [ "$usage_installed" = 1 ]; then
    say "  添加账号：Claude 用 cswap add，agy 用 agy-swap add；看板读到账号后才显示用量"
  fi
fi

# ---------------------------------------------------------------- 8. 自检
step "8. 自检：角色表检查，再跑 orcboard doctor（docs/setup.md 第 4、7 节）"
roles_py=$(_resolve_builtin_skill lead scripts/roles.py "${ORCBOARD_ROLES_PY:-}")
if [ "$DRY_RUN" = 1 ]; then
  say "  [dry-run] 将：python3 ${roles_py} check（只读，看角色表是否有效）"
  say "  [dry-run] 将：orcboard doctor（只读）。dry-run 不跑它：它会探测正在跑的看板，并运行 auth.command 看退出码。"
  say ""
  say "dry-run 结束：没有写任何文件，也没有装任何东西。"
  exit 0
fi
set +e
python3 "$roles_py" check
roles_rc=$?
if [ "$roles_rc" != 0 ]; then
  say "❌ 角色表无效（roles.py check 退出 ${roles_rc}），原因见上面；修好后重跑 ./install.sh"
fi
"$REPO/orcboard" doctor
doctor_rc=$?
set -e

# Linux：linger 没开时，重启后要先登录一次服务才会起。开 linger 要 sudo，脚本不替你跑，放进最后手工做的那段
linger_todo=""
if [ "$PLATFORM" = linux ]; then
  me=${USER:-$(id -un)}
  linger=$(loginctl show-user "$me" -p Linger --value 2>/dev/null || true)
  if [ "$linger" != yes ]; then linger_todo="sudo loginctl enable-linger $me"; fi
fi

if [ -n "$manual_log" ]; then
  say ""
  say "== 还要你手工做的（bootstrap_mac.py 列出，原样抄在这里）"
  cat "$manual_log"
  rm -f "$manual_log"
fi

if [ -n "$linger_todo" ]; then
  say ""
  say "== 还要你手工做的"
  say "  linger 没开：重启后要先登录一次，看板才会起。要开机就起，跑一次：${linger_todo}"
fi

if [ -n "$write_reminder" ]; then
  say ""
  say "提醒：能看看板，但 lead 开单、提 PR、合并要写权限。当前账号对${write_reminder} 只有读权限，请找组织管理员开通。"
fi

if [ "$roles_rc" != 0 ]; then exit "$roles_rc"; fi
exit "$doctor_rc"
