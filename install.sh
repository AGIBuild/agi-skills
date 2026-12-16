#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILLS_SRC="$REPO_ROOT/skills"
CANONICAL_DIR="$HOME/.agents/skills"

MODE="install"
EXPLICIT_TARGETS=""

usage() {
  cat <<'EOF'
Usage: ./install.sh [OPTIONS]

Install or uninstall skills from this repository via symlinks.

Options:
  --targets LIST   Comma-separated targets: codex,copilot,claude,cursor
                   (default: link into ~/.agents/skills plus any existing client dirs)
  --uninstall      Remove symlinks pointing into this repository
  --list           List skills available in this repository
  -h, --help       Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --targets)
      EXPLICIT_TARGETS="${2:-}"
      shift 2
      ;;
    --uninstall)
      MODE="uninstall"
      shift
      ;;
    --list)
      MODE="list"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ ! -d "$SKILLS_SRC" ]]; then
  echo "Error: skills directory not found at $SKILLS_SRC" >&2
  exit 1
fi

skill_names=()
for dir in "$SKILLS_SRC"/*/; do
  [[ -f "${dir}SKILL.md" ]] || continue
  skill_names+=("$(basename "$dir")")
done

if [[ "$MODE" == "list" ]]; then
  for name in "${skill_names[@]}"; do
    echo "$name"
  done
  exit 0
fi

target_dir_for() {
  case "$1" in
    codex)   echo "$HOME/.codex/skills" ;;
    copilot) echo "$HOME/.copilot/skills" ;;
    claude)  echo "$HOME/.claude/skills" ;;
    cursor)  echo "$HOME/.cursor/skills" ;;
    *)
      echo "Unknown target: $1 (expected codex, copilot, claude, cursor)" >&2
      exit 1
      ;;
  esac
}

client_dirs=()
if [[ -n "$EXPLICIT_TARGETS" ]]; then
  IFS=',' read -r -a requested <<< "$EXPLICIT_TARGETS"
  for item in "${requested[@]}"; do
    [[ -z "$item" ]] && continue
    client_dirs+=("$(target_dir_for "$item")")
  done
else
  for pair in "codex:$HOME/.codex" "copilot:$HOME/.copilot" "claude:$HOME/.claude" "cursor:$HOME/.cursor"; do
    key="${pair%%:*}"
    root="${pair#*:}"
    if [[ -d "$root" ]]; then
      client_dirs+=("$(target_dir_for "$key")")
    fi
  done
fi

link_one() {
  local src="$1"
  local dst="$2"
  local parent
  parent="$(dirname "$dst")"
  mkdir -p "$parent"

  if [[ -L "$dst" ]]; then
    local current
    current="$(readlink "$dst")"
    if [[ "$current" == "$src" ]]; then
      echo "  [ok] $dst -> $src"
      return
    fi
    ln -sfn "$src" "$dst"
    echo "  [updated] $dst -> $src"
  elif [[ -e "$dst" ]]; then
    echo "  [skip] $dst already exists and is not a symlink; remove manually to replace" >&2
  else
    ln -s "$src" "$dst"
    echo "  [linked] $dst -> $src"
  fi
}

unlink_one() {
  local expected_prefix="$1"
  local dst="$2"
  if [[ -L "$dst" ]]; then
    local current
    current="$(readlink "$dst")"
    if [[ "$current" == "$expected_prefix"* || "$current" == "$CANONICAL_DIR/"* ]]; then
      rm "$dst"
      echo "  [removed] $dst"
    fi
  fi
}

if [[ "$MODE" == "install" ]]; then
  echo "Installing ${#skill_names[@]} skill(s) from $REPO_ROOT"
  for name in "${skill_names[@]}"; do
    src="$SKILLS_SRC/$name"
    canonical="$CANONICAL_DIR/$name"
    echo "Skill: $name"
    link_one "$src" "$canonical"
    for cdir in "${client_dirs[@]}"; do
      link_one "$canonical" "$cdir/$name"
    done
  done
  echo "Done. Restart Codex or ChatGPT Desktop if open to pick up newly linked skills."
else
  echo "Uninstalling skills linked from $REPO_ROOT"
  for name in "${skill_names[@]}"; do
    for cdir in "${client_dirs[@]}"; do
      unlink_one "$SKILLS_SRC/$name" "$cdir/$name"
    done
    unlink_one "$SKILLS_SRC/$name" "$CANONICAL_DIR/$name"
  done
  echo "Done."
fi
