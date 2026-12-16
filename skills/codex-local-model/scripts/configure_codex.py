#!/usr/bin/env python3
"""Configure, inspect, or disable a local LLM provider for Codex CLI and ChatGPT Desktop."""

from __future__ import annotations

import argparse
import copy
import json
import re
import shutil
import sys
import tomllib
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
TEMPLATE_PATH = SCRIPT_DIR.parent / "assets" / "model_entry_template.json"
DEFAULT_CONFIG_PATH = Path.home() / ".codex" / "config.toml"
DEFAULT_CATALOG_PATH = Path.home() / ".codex" / "local-models.json"
DEFAULT_CONTEXT_WINDOW = 131072

sys.path.insert(0, str(SCRIPT_DIR))
import discover_engine  # noqa: E402

MANAGED_TOP_KEYS = (
    "model_provider",
    "model",
    "model_catalog_json",
    "web_search",
    "model_context_window",
    "model_auto_compact_token_limit",
)

SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
KEY_RE = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=")


def toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    raise TypeError(f"Unsupported TOML scalar type: {type(value).__name__}")


def split_toml_sections(text: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """Split a TOML document into top-level lines and ordered (header, lines) sections."""
    top_lines: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    current_header: str | None = None
    current_lines: list[str] = []

    for line in text.splitlines(keepends=True):
        m = SECTION_RE.match(line)
        if m:
            if current_header is not None:
                sections.append((current_header, current_lines))
            current_header = m.group(1).strip()
            current_lines = [line]
        elif current_header is None:
            top_lines.append(line)
        else:
            current_lines.append(line)

    if current_header is not None:
        sections.append((current_header, current_lines))
    return top_lines, sections


def update_key_lines(
    lines: list[str],
    updates: dict[str, Any],
    removals: set[str] | None = None,
    *,
    has_header: bool = False,
) -> list[str]:
    """Update or remove scalar key assignments inside a block while preserving other lines."""
    removals = removals or set()
    header = lines[:1] if has_header and lines else []
    body = lines[1:] if has_header and lines else list(lines)

    seen: set[str] = set()
    out: list[str] = []
    for line in body:
        m = KEY_RE.match(line)
        if m:
            key = m.group(1)
            if key in removals:
                continue
            if key in updates:
                if key not in seen:
                    out.append(f"{key} = {toml_value(updates[key])}\n")
                    seen.add(key)
                continue
        out.append(line)

    missing = [
        f"{k} = {toml_value(v)}\n" for k, v in updates.items() if k not in seen
    ]
    if missing:
        if has_header:
            insert_at = len(out)
            while insert_at > 0 and out[insert_at - 1].strip() == "":
                insert_at -= 1
            out[insert_at:insert_at] = missing
        else:
            out = missing + out

    return header + out


def upsert_section(
    sections: list[tuple[str, list[str]]],
    section_name: str,
    updates: dict[str, Any],
    removals: set[str] | None = None,
) -> list[tuple[str, list[str]]]:
    for idx, (name, lines) in enumerate(sections):
        if name == section_name:
            sections[idx] = (
                name,
                update_key_lines(lines, updates, removals, has_header=True),
            )
            return sections
    new_lines = [f"\n[{section_name}]\n"]
    for k, v in updates.items():
        new_lines.append(f"{k} = {toml_value(v)}\n")
    sections.append((section_name, new_lines))
    return sections


def render_toml(
    top_lines: list[str], sections: list[tuple[str, list[str]]]
) -> str:
    content = "".join(top_lines)
    if content and not content.endswith("\n"):
        content += "\n"
    if content and sections and not content.endswith("\n\n"):
        content += "\n"
    for _, lines in sections:
        block = "".join(lines)
        if content and not content.endswith("\n\n") and not block.startswith("\n"):
            content += "\n"
        content += block
        if not content.endswith("\n"):
            content += "\n"
    return content


def safe_write_toml(config_path: Path, new_text: str) -> None:
    # Validate syntax strictly before touching the file on disk.
    tomllib.loads(new_text)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(new_text, encoding="utf-8")


def backup_cloud_config(config_path: Path) -> Path | None:
    if not config_path.exists():
        return None
    backup_path = config_path.with_name(config_path.name + ".cloud.bak")
    if not backup_path.exists():
        shutil.copy2(config_path, backup_path)
        return backup_path
    return None


def build_catalog(
    models: list[dict[str, Any]],
    selected_model: str,
    *,
    engine: str,
    base_url: str,
    context_override: int | None,
    vision_override: bool | None,
) -> dict[str, Any]:
    template = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))

    ordered = sorted(models, key=lambda m: (0 if m["id"] == selected_model else 1))
    if not any(m["id"] == selected_model for m in ordered):
        ordered.insert(
            0,
            {
                "id": selected_model,
                "context_window": context_override or DEFAULT_CONTEXT_WINDOW,
                "vision": bool(vision_override),
                "reasoning_efforts": None,
            },
        )

    entries: list[dict[str, Any]] = []
    for priority, info in enumerate(ordered):
        entry = copy.deepcopy(template)
        ctx = context_override or info.get("context_window") or DEFAULT_CONTEXT_WINDOW
        vision = (
            vision_override
            if vision_override is not None
            else bool(info.get("vision", False))
        )
        slug = info["id"]
        entry["slug"] = slug
        entry["display_name"] = f"{slug} ({engine})"
        entry["description"] = f"Local model served by {engine} at {base_url}"
        entry["context_window"] = ctx
        entry["max_context_window"] = ctx
        entry["input_modalities"] = ["text", "image"] if vision else ["text"]
        entry["priority"] = priority
        # Hard invariants for local Responses servers
        entry["tool_mode"] = None
        entry["supports_search_tool"] = False
        entry["prefer_websockets"] = False

        efforts = info.get("reasoning_efforts")
        if isinstance(efforts, list) and efforts:
            desc_map = {
                "low": "Fast responses with lighter reasoning",
                "medium": "Balances speed and reasoning depth",
                "high": "Greater reasoning depth for complex problems",
                "xhigh": "Extra high reasoning depth for complex problems",
            }
            entry["supported_reasoning_levels"] = [
                {"effort": e, "description": desc_map.get(e, f"{e} reasoning effort")}
                for e in efforts
                if isinstance(e, str) and e in desc_map
            ]
            if entry["supported_reasoning_levels"]:
                levels = [x["effort"] for x in entry["supported_reasoning_levels"]]
                entry["default_reasoning_level"] = (
                    "medium" if "medium" in levels else levels[0]
                )
        entries.append(entry)

    return {"models": entries}


def cmd_enable(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser()
    catalog_path = Path(args.catalog).expanduser()

    endpoint = None
    if args.base_url:
        base_url = discover_engine.normalize_base_url(args.base_url)
        endpoint = discover_engine.inspect_endpoint(
            base_url,
            "custom",
            api_key=args.api_key,
            skip_probe=True,
            timeout=5.0,
        )
    else:
        for url, hint in discover_engine.DEFAULT_ENDPOINTS:
            endpoint = discover_engine.inspect_endpoint(
                url, hint, api_key=args.api_key, skip_probe=True, timeout=1.5
            )
            if endpoint and endpoint["models"]:
                break
        if not endpoint:
            print(
                "Error: no running local LLM engine found. Pass --base-url explicitly.",
                file=sys.stderr,
            )
            return 1
        base_url = endpoint["base_url"]

    engine = endpoint["engine"] if endpoint else "local"
    models = endpoint["models"] if endpoint else []
    selected_model = args.model or (models[0]["id"] if models else None)
    if not selected_model:
        print(
            "Error: no models reported by server and --model was not specified.",
            file=sys.stderr,
        )
        return 1

    matched = next((m for m in models if m["id"] == selected_model), None)
    context_window = (
        args.context_window
        or (matched.get("context_window") if matched else None)
        or DEFAULT_CONTEXT_WINDOW
    )
    compact_limit = int(context_window * 0.9)
    vision_override = True if args.vision else (False if args.no_vision else None)

    catalog = build_catalog(
        models,
        selected_model,
        engine=engine,
        base_url=base_url,
        context_override=args.context_window,
        vision_override=vision_override,
    )
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    catalog_path.write_text(
        json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    backup = backup_cloud_config(config_path)
    original_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    top_lines, sections = split_toml_sections(original_text)

    provider_name = args.provider_name
    provider_updates: dict[str, Any] = {
        "name": provider_name,
        "base_url": base_url,
        "wire_api": "responses",
    }
    provider_removals: set[str] = set()
    if args.env_key:
        provider_updates["env_key"] = args.env_key
        provider_removals.add("experimental_bearer_token")
    elif args.api_key:
        provider_updates["experimental_bearer_token"] = args.api_key
        provider_removals.add("env_key")

    sections = upsert_section(
        sections,
        f"model_providers.{provider_name}",
        provider_updates,
        provider_removals,
    )

    model_settings: dict[str, Any] = {
        "model_provider": provider_name,
        "model": selected_model,
        "model_catalog_json": str(catalog_path),
        "web_search": "disabled",
        "model_context_window": context_window,
        "model_auto_compact_token_limit": compact_limit,
    }

    if args.profile:
        sections = upsert_section(sections, f"profiles.{args.profile}", model_settings)
    else:
        top_lines = update_key_lines(top_lines, model_settings)

    safe_write_toml(config_path, render_toml(top_lines, sections))

    print(f"Configured local model successfully:")
    print(f"  config:         {config_path}")
    print(f"  catalog:        {catalog_path} ({len(catalog['models'])} model(s))")
    print(f"  provider:       {provider_name} ({engine} @ {base_url})")
    print(f"  model:          {selected_model}")
    print(f"  context_window: {context_window} (auto_compact: {compact_limit})")
    if args.profile:
        print(f"  profile:        {args.profile} (launch Codex CLI with: codex -p {args.profile})")
    else:
        print("  scope:          global (ChatGPT Desktop + Codex CLI)")
    if backup:
        print(f"  cloud backup:   {backup}")
    return 0


def cmd_disable(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser()
    if not config_path.exists():
        print(f"Config not found: {config_path}")
        return 0

    original_text = config_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(original_text)
    current_provider = parsed.get("model_provider")
    providers = parsed.get("model_providers", {})

    if (
        current_provider
        and current_provider not in providers
        and not args.force
    ):
        print(
            f"Current model_provider={current_provider!r} is not a custom provider; nothing changed."
        )
        return 0

    top_lines, sections = split_toml_sections(original_text)
    top_lines = update_key_lines(top_lines, {}, removals=set(MANAGED_TOP_KEYS))
    safe_write_toml(config_path, render_toml(top_lines, sections))
    print(f"Restored cloud default in {config_path} (custom [model_providers.*] blocks preserved).")
    print("Quit (Cmd+Q) and reopen ChatGPT Desktop to apply.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser()
    if not config_path.exists():
        print(f"No Codex config found at {config_path}")
        return 1

    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    scope = data.get("profiles", {}).get(args.profile, {}) if args.profile else data
    provider_key = scope.get("model_provider")
    providers = data.get("model_providers", {})
    provider = providers.get(provider_key, {}) if provider_key else {}

    mode = "local/custom" if provider_key and provider_key in providers else "cloud-default"
    print(f"Config:   {config_path}" + (f" [profile={args.profile}]" if args.profile else ""))
    print(f"Mode:     {mode}")
    print(f"Provider: {provider_key or '(default OpenAI)'}")
    if provider:
        print(f"Base URL: {provider.get('base_url')}")
        print(f"Wire API: {provider.get('wire_api')}")
    print(f"Model:    {scope.get('model') or '(default)'}")
    print(f"Catalog:  {scope.get('model_catalog_json') or '(built-in)'}")
    print(f"WebSearch:{scope.get('web_search') or '(default)'}")

    if provider.get("base_url"):
        ep = discover_engine.inspect_endpoint(
            provider["base_url"], "configured", skip_probe=True, timeout=2.0
        )
        if ep:
            ids = [m["id"] for m in ep["models"]]
            print(f"Server:   ONLINE ({ep['engine']}, {len(ids)} model(s): {', '.join(ids[:5])})")
        else:
            print("Server:   OFFLINE / UNREACHABLE")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Manage local LLM configuration for Codex CLI and ChatGPT Desktop."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_en = sub.add_parser("enable", help="Enable a local LLM provider and generate model catalog")
    p_en.add_argument("--base-url", help="Local OpenAI-compatible base URL (auto-discovered if omitted)")
    p_en.add_argument("--model", help="Model ID to select as default (defaults to first /v1/models entry)")
    p_en.add_argument("--provider-name", default="localhost", help="Provider key name (default: localhost)")
    p_en.add_argument("--context-window", type=int, help="Override context window tokens")
    p_en.add_argument("--api-key", help="Optional bearer token stored as experimental_bearer_token")
    p_en.add_argument("--env-key", help="Optional environment variable name holding the API key")
    p_en.add_argument("--vision", action="store_true", help="Force-enable image input modality")
    p_en.add_argument("--no-vision", action="store_true", help="Force text-only input modality")
    p_en.add_argument("--profile", help="Write under [profiles.<name>] instead of top-level (Codex CLI only)")
    p_en.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.toml")
    p_en.add_argument("--catalog", default=str(DEFAULT_CATALOG_PATH), help="Path to local-models.json")

    p_dis = sub.add_parser("disable", help="Switch top-level config back to OpenAI cloud default")
    p_dis.add_argument("--force", action="store_true", help="Remove managed keys even if provider is unknown")
    p_dis.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.toml")

    p_st = sub.add_parser("status", help="Show active Codex local/cloud configuration status")
    p_st.add_argument("--profile", help="Inspect a named profile")
    p_st.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.toml")

    args = parser.parse_args(argv)
    if args.command == "enable":
        return cmd_enable(args)
    if args.command == "disable":
        return cmd_disable(args)
    return cmd_status(args)


if __name__ == "__main__":
    sys.exit(main())
