#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SKILL_NAME="xxn-lite-loop"
HELP_SKILL_NAME="xxn-lite-loop-help"
RETRO_SKILL_NAME="xxn-lite-loop-retro"
LEGACY_LOOP_HELP_SHA256="187e417108e7c7f2bb02c683216b448947dae8c615d35d413db5a91965299989"
DRY_RUN=0
WITH_HELPER_SKILLS=0
SKIP_TOOL_INSTALL=0
CUSTOM_TARGET=""
WHEEL_PATH=""

usage() {
  cat <<'EOF'
用法: bash install.sh [选项]

选项:
  --target <目录>          指定技能安装根目录（默认 ~/.agents/skills，若 ~/.claude 存在则同步 ~/.claude/skills）
  --wheel <路径>           指定本地 .whl 文件供 uv tool install 安装（默认安装当前仓库目录）
  --with-helper-skills     额外注册随包辅助技能（绝不覆盖目标目录中已存在的同名技能）
  --skip-tool-install      跳过 uv tool install，仅注册技能与执行升级检查
  --dry-run                仅预览计划动作，不写入或删除任何文件
  -h, --help               显示本帮助
EOF
}

require_value() {
  local flag="$1"
  local val="${2:-}"
  if [ -z "$val" ] || [[ "$val" == -* ]]; then
    echo "ERROR: ${flag} 缺少参数值" >&2
    usage >&2
    exit 2
  fi
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --with-helper-skills) WITH_HELPER_SKILLS=1; shift ;;
    --skip-tool-install) SKIP_TOOL_INSTALL=1; shift ;;
    --target)
      require_value "--target" "${2:-}"
      CUSTOM_TARGET="$2"; shift 2 ;;
    --wheel)
      require_value "--wheel" "${2:-}"
      WHEEL_PATH="$2"; shift 2 ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: 未知参数: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ "$SKIP_TOOL_INSTALL" -eq 0 ]; then
  if ! command -v uv >/dev/null 2>&1; then
    echo "ERROR: 未找到 uv。请先安装 uv（无需系统 python3）：" >&2
    echo "  curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    exit 1
  fi
  INSTALL_SRC="$SCRIPT_DIR"
  if [ -n "$WHEEL_PATH" ]; then
    INSTALL_SRC="$WHEEL_PATH"
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] 将执行: uv tool install --force --reinstall \"$INSTALL_SRC\""
  else
    uv tool install --force --reinstall "$INSTALL_SRC"
  fi
fi

SKILL_ROOTS=()
if [ -n "$CUSTOM_TARGET" ]; then
  SKILL_ROOTS+=("$CUSTOM_TARGET")
else
  SKILL_ROOTS+=("$HOME/.agents/skills")
  if [ -d "$HOME/.claude" ]; then
    SKILL_ROOTS+=("$HOME/.claude/skills")
  fi
fi

BUNDLED_SKILLS_DIR="$SCRIPT_DIR/src/xxn_lite_loop/skills"

install_main_skill() {
  local root_dir="$1"
  local dest="$root_dir/$SKILL_NAME"

  if ([ -e "$dest" ] && [ "$SCRIPT_DIR" -ef "$dest" ]) || [ -e "$dest/.git" ]; then
    echo "[skip] 目标目录与源码仓库相同或为 Git 检出，跳过写操作: $dest"
    return 0
  fi

  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] 将注册主技能 $SKILL_NAME -> $dest"
    for legacy in references scripts hooks; do
      if [ -e "$dest/$legacy" ]; then
        echo "[dry-run] 将清理目标安装目录旧 v2 副本: $dest/$legacy"
      fi
    done
    return 0
  fi

  mkdir -p "$dest"
  for legacy in references scripts hooks; do
    if [ -e "$dest/$legacy" ]; then
      rm -rf "$dest/$legacy"
      echo "🧹 已清理目标安装目录旧 v2 副本: $dest/$legacy"
    fi
  done

  cp "$SCRIPT_DIR/SKILL.md" "$dest/SKILL.md"
  if [ -f "$SCRIPT_DIR/README.md" ]; then
    cp "$SCRIPT_DIR/README.md" "$dest/README.md"
  fi
  echo "✅ 已注册 $SKILL_NAME -> $dest"
}

expand_tilde() {
  local p="$1"
  case "$p" in
    "~") printf '%s\n' "$HOME" ;;
    "~/"*) printf '%s\n' "$HOME/${p#\~/}" ;;
    *) printf '%s\n' "$p" ;;
  esac
}

install_native_skill() {
  local root_dir="$1"
  local name="$2"
  local src="$BUNDLED_SKILLS_DIR/$name"
  local dest="$root_dir/$name"
  if [ ! -f "$src/SKILL.md" ]; then
    return 1
  fi
  if [ -L "$dest" ]; then
    echo "WARNING: 目标原生技能目录是符号链接，未覆盖: $dest" >&2
    return 1
  fi
  if [ -e "$dest" ] && [ ! -d "$dest" ]; then
    echo "WARNING: 目标原生技能路径不是目录，未覆盖: $dest" >&2
    return 1
  fi
  if ([ -e "$dest" ] && [ "$src" -ef "$dest" ]) || [ -e "$dest/.git" ] || [ -L "$dest/.git" ]; then
    echo "[skip] 目标目录与源码目录相同或为 Git 检出，跳过写操作: $dest"
    return 1
  fi
  if [ -L "$dest/SKILL.md" ] || ([ -e "$dest/SKILL.md" ] && [ ! -f "$dest/SKILL.md" ]); then
    echo "WARNING: 目标原生技能文件是符号链接或非常规文件，未覆盖: $dest/SKILL.md" >&2
    return 1
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] 将注册默认原生技能 $name -> $dest"
    return 0
  fi
  if ! mkdir -p "$dest" 2>/dev/null; then
    echo "WARNING: 无法创建默认原生技能目录，已跳过该根目录: $dest" >&2
    return 1
  fi
  local tmp_skill
  if ! tmp_skill="$(mktemp "$dest/.SKILL.md.tmp.XXXXXX" 2>/dev/null)"; then
    echo "WARNING: 写入默认原生技能失败，已跳过该根目录: $dest" >&2
    return 1
  fi
  if cp "$src/SKILL.md" "$tmp_skill" && chmod 0644 "$tmp_skill" && mv -f "$tmp_skill" "$dest/SKILL.md"; then
    echo "✅ 已注册 $name -> $dest"
    return 0
  fi
  rm -f "$tmp_skill" 2>/dev/null || true
  echo "WARNING: 写入默认原生技能失败，已跳过该根目录: $dest" >&2
  return 1
}

hash_file_lf_sha256() {
  local target_file="$1"
  local out
  if command -v shasum >/dev/null 2>&1; then
    out="$(LC_ALL=C tr -d '\r' < "$target_file" | shasum -a 256)" || return 1
    printf '%s\n' "${out%% *}"
    return 0
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    out="$(LC_ALL=C tr -d '\r' < "$target_file" | sha256sum)" || return 1
    printf '%s\n' "${out%% *}"
    return 0
  fi
  return 1
}

cleanup_legacy_loop_help_skill() {
  local root_dir="$1"
  local legacy="$root_dir/loop-help"

  if [ -L "$legacy" ]; then
    echo "WARNING: 旧名技能目录是符号链接，未处理: $legacy" >&2
    return 0
  fi
  if [ ! -e "$legacy" ]; then
    return 0
  fi
  local loop_home
  loop_home="$(expand_tilde "${XXN_LOOP_HOME:-$HOME/.xxn-loop}")"
  local personal_skills_root="$loop_home/skills"
  local personal_legacy="$personal_skills_root/loop-help"
  if ([ -e "$personal_skills_root" ] && [ "$root_dir" -ef "$personal_skills_root" ]) || ([ -e "$personal_legacy" ] && [ "$legacy" -ef "$personal_legacy" ]); then
    echo "WARNING: 检测到个人覆盖目录，不由安装器删除；请手动改名为 $HELP_SKILL_NAME: $legacy" >&2
    return 0
  fi
  if [ ! -d "$legacy" ]; then
    echo "WARNING: 检测到旧名技能目录含非托管内容，已保留；确认无用后可手动删除: $legacy" >&2
    return 0
  fi
  if [ -e "$legacy/.git" ] || [ -L "$legacy/.git" ]; then
    echo "WARNING: 旧名目录是 Git 检出，未处理: $legacy" >&2
    return 0
  fi

  local had_nullglob=0 had_dotglob=0
  shopt -q nullglob && had_nullglob=1
  shopt -q dotglob && had_dotglob=1
  shopt -s nullglob dotglob
  local entry_count=0
  local only_entry=""
  local entry base
  for entry in "$legacy"/*; do
    base="$(basename "$entry")"
    if [ "$base" = "." ] || [ "$base" = ".." ]; then
      continue
    fi
    entry_count=$((entry_count + 1))
    only_entry="$base"
  done
  [ "$had_nullglob" -eq 1 ] || shopt -u nullglob
  [ "$had_dotglob" -eq 1 ] || shopt -u dotglob

  local skill_file="$legacy/SKILL.md"
  local actual_sha=""
  if [ "$entry_count" -eq 1 ] && [ "$only_entry" = "SKILL.md" ] && [ -f "$skill_file" ] && [ ! -L "$skill_file" ] && [ -r "$skill_file" ]; then
    if ! actual_sha="$(hash_file_lf_sha256 "$skill_file" 2>/dev/null)"; then
      actual_sha=""
    fi
  fi

  if [ "$actual_sha" = "$LEGACY_LOOP_HELP_SHA256" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "[dry-run] 将清理旧名托管技能目录: $legacy"
    else
      if rm -rf "$legacy" 2>/dev/null; then
        echo "🧹 已清理旧名托管技能目录: $legacy"
      else
        echo "WARNING: 无法清理旧名托管技能目录，已跳过并继续；请检查权限后手动删除: $legacy" >&2
      fi
    fi
    return 0
  fi

  echo "WARNING: 检测到旧名技能目录含非托管内容，已保留；确认无用后可手动删除: $legacy" >&2
}

install_helper_skills() {
  local root_dir="$1"
  if [ ! -d "$BUNDLED_SKILLS_DIR" ]; then
    return 0
  fi
  for src in "$BUNDLED_SKILLS_DIR"/*; do
    [ -d "$src" ] || continue
    [ -f "$src/SKILL.md" ] || continue
    local name
    name="$(basename "$src")"
    if [ "$name" = "$HELP_SKILL_NAME" ] || [ "$name" = "$RETRO_SKILL_NAME" ]; then
      continue
    fi
    local dest="$root_dir/$name"
    if [ -e "$dest" ]; then
      echo "⏭️  辅助技能已存在，跳过不覆盖: $dest"
      continue
    fi
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "[dry-run] 将注册辅助技能 $name -> $dest"
    else
      mkdir -p "$root_dir"
      cp -R "$src" "$dest"
      echo "✅ 已注册辅助技能 $name -> $dest"
    fi
  done
}

check_legacy_guard_hook_conflicts() (
  local loop_home
  loop_home="$(expand_tilde "${XXN_LOOP_HOME:-$HOME/.xxn-loop}")"
  local candidates=(
    "$HOME/.claude/settings.json"
    "$HOME/.claude/settings.local.json"
    "$HOME/.codex/hooks.json"
    "$HOME/.gemini/config/hooks.json"
    "$HOME/.agents/hooks.json"
    "$loop_home/hooks.json"
    "$PWD/.claude/settings.json"
    "$PWD/.codex/hooks.json"
    "$PWD/.agents/hooks.json"
  )
  local agy_base="$HOME/.t3/userdata/providers/antigravity"
  shopt -s nullglob dotglob
  for inst in "$agy_base"/*; do
    [ -d "$inst/config" ] || continue
    candidates+=("$inst/config/hooks.json")
  done
  local found=0
  local seen=""
  for cfg in "${candidates[@]}"; do
    [ -f "$cfg" ] || continue
    case "$seen" in
      *"|$cfg|"*) continue ;;
    esac
    seen="${seen}|${cfg}|"
    if grep -Fq "guard-command.mjs" "$cfg" 2>/dev/null; then
      echo "WARNING: 检测到旧版 v2 守门 Hook 引用 (guard-command.mjs): $cfg" >&2
      found=1
    fi
  done
  if [ "$found" -eq 1 ]; then
    echo "WARNING: 请将上述旧版 guard-command.mjs 配置替换为 v3 守门脚本（运行 \`loop guard --print-hook-paths\` 获取 loop-guard.sh 路径）。" >&2
  fi
)

sync_guard_hooks() (
  local home_dir hooks_dir name tmp
  home_dir="$(expand_tilde "${XXN_LOOP_HOME:-$HOME/.xxn-loop}")"
  hooks_dir="$home_dir/hooks"
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] 将同步守门脚本到 $hooks_dir"
    return
  fi
  mkdir -p "$hooks_dir"
  for name in loop-guard.sh loop-guard.ps1; do
    tmp="$(mktemp "$hooks_dir/.$name.XXXXXX")"
    trap 'rm -f "$tmp"' EXIT
    cp "$SCRIPT_DIR/src/xxn_lite_loop/hooks/$name" "$tmp"
    if [ "$name" = loop-guard.sh ]; then chmod 755 "$tmp"; else chmod 644 "$tmp"; fi
    [ ! -d "$hooks_dir/$name" ] || exit 1
    mv -f "$tmp" "$hooks_dir/$name"
    trap - EXIT
  done
)

sync_guard_hooks
for root_dir in "${SKILL_ROOTS[@]}"; do
  install_main_skill "$root_dir"
  install_native_skill "$root_dir" "$RETRO_SKILL_NAME" || true
  if install_native_skill "$root_dir" "$HELP_SKILL_NAME"; then
    cleanup_legacy_loop_help_skill "$root_dir"
  fi
  if [ "$WITH_HELPER_SKILLS" -eq 1 ]; then
    install_helper_skills "$root_dir"
  fi
done

check_legacy_guard_hook_conflicts

if [ "$DRY_RUN" -eq 1 ]; then
  echo "🎉 预览完成（--dry-run 未做任何磁盘改动）。"
else
  echo "🎉 安装完成。"
  echo "下一步：在任意仓库目录运行 loop help 查看当前状态与推荐动作"
  echo "体检：loop doctor --format text"
fi
