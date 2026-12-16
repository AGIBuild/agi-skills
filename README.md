# agi-skills

Unified repository for custom Agent Skills across **Codex**, **ChatGPT Desktop**, **GitHub Copilot**, **Claude Code**, and other Agent Skills-compatible tools.

## Quick Install

### Option 1: Zero-dependency Git + Symlink (macOS / Linux)

```bash
git clone https://github.com/AGIBuild/agi-skills.git ~/projects/agi-skills
~/projects/agi-skills/install.sh
```

By default, `install.sh` links every skill under `skills/` into:

- `~/.agents/skills/<skill>` (canonical shared location)
- Any detected client skill directory that already exists (`~/.codex/skills`, `~/.copilot/skills`, `~/.claude/skills`)

Target specific clients or uninstall:

```bash
# Link into Codex and Copilot explicitly (creates dirs if missing)
~/projects/agi-skills/install.sh --targets codex,copilot

# Update to latest skills from GitHub
git -C ~/projects/agi-skills pull --ff-only && ~/projects/agi-skills/install.sh

# Uninstall symlinks created by this repo
~/projects/agi-skills/install.sh --uninstall
```

### Option 2: `skills` CLI

```bash
npx skills add AGIBuild/agi-skills
```

## Available Skills

| Skill | Purpose |
| :--- | :--- |
| [`codex-local-model`](./skills/codex-local-model/SKILL.md) | Configure, verify, and toggle any local LLM engine (Ollama, LM Studio, Splash, oMLX, llama.cpp, vLLM, SGLang, or any OpenAI-compatible server) for Codex CLI and ChatGPT Desktop. |

## Repository Conventions

Each skill lives in `skills/<skill-name>/` and follows the Agent Skills layout:

```text
skills/<skill-name>/
├── SKILL.md           # Required entrypoint with YAML frontmatter
├── agents/openai.yaml # Optional Codex / ChatGPT UI metadata
├── scripts/           # Optional zero-dependency helper scripts
├── references/        # Optional reference docs loaded on demand
└── assets/            # Optional templates or static files
```
