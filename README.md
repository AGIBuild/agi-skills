# agi-skills

Custom Agent Skills for Codex, ChatGPT Desktop, GitHub Copilot, Claude Code, and other tools that support the Agent Skills format.

## Installation

### Option 1: `skills` CLI (recommended)

Install directly with one command:

```bash
npx skills add AGIBuild/agi-skills
```

### Option 2: Git + symlinks (macOS / Linux, no Node.js required)

Clone the repository and run `install.sh` if you prefer local symlinks or want to edit skills directly:

```bash
git clone https://github.com/AGIBuild/agi-skills.git ~/projects/agi-skills
~/projects/agi-skills/install.sh
```

By default, `install.sh` links every skill under `skills/` into:

- `~/.agents/skills/<skill>` (shared location)
- Existing client skill directories on your machine (`~/.codex/skills`, `~/.copilot/skills`, `~/.claude/skills`, `~/.cursor/skills`)

To target specific clients, update, or uninstall:

```bash
# Link into Codex and Copilot explicitly (creates dirs if missing)
~/projects/agi-skills/install.sh --targets codex,copilot

# Update a single skill via skills CLI
npx -y skills update agent-controller -g -y --json
# Or invoke agent-controller's built-in updater (works for both skills CLI and git-symlink installs)
python3 ~/.agents/skills/agent-controller/scripts/agent_controller.py update --self-test --pretty

# Update to latest skills from GitHub (git-symlink install)
git -C ~/projects/agi-skills pull --ff-only && ~/projects/agi-skills/install.sh

# Uninstall symlinks created by this repo
~/projects/agi-skills/install.sh --uninstall
```

## Available Skills

| Skill | Purpose |
| :--- | :--- |
| [`agent-controller`](./skills/agent-controller/SKILL.md) | Desktop-first multi-turn controller for **Cursor Desktop** (`Cursor` / `Grok Build`) and **VS Code (GitHub Copilot) Desktop** via a native macOS Accessibility engine (`desktop-ax-driver`), with structured turn extraction, interactive approval/question card handling, session circuit breakers, and an optional hardened headless CLI fallback (`--transport cli`). |
| [`codex-local-model`](./skills/codex-local-model/SKILL.md) | Configure, verify, and toggle any local LLM engine (Ollama, LM Studio, Splash, oMLX, llama.cpp, vLLM, SGLang, or any OpenAI-compatible server) for Codex CLI and ChatGPT Desktop. |
| [`meeting-intelligence`](./skills/meeting-intelligence/SKILL.md) | Turn meeting transcripts or meeting links into shareable public minutes and a separate private brief covering speaker talk ratios, evidence-backed subtext and latent intent, vague commitments, and follow-up questions, written in the language of your request. |

### Model requirements for `meeting-intelligence`

The skill cannot check or choose the model that runs it, so pick one yourself. It needs a model that can:

- hold a long transcript plus connector results in context (200k tokens or more is a reasonable target);
- run dozens of tool calls and change route when one fails;
- stop and ask when most of a call is missing, instead of writing from a fragment;
- keep answering in your language after long English tool output;
- quote only words that are really in the transcript.

Use a flagship reasoning model. Avoid lightweight or fast-tier models, and avoid automatic model routing because you cannot tell which model ran. This is provisional guidance: no model has yet been qualified end to end.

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
