"""Coding agents available in Cairn."""

from typing import Literal

AgentProvider = Literal["claude", "codex", "ollama"]
AGENTS = {"claude": "Claude Code", "codex": "Codex", "ollama": "Ollama"}
