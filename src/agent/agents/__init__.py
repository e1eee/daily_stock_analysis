# -*- coding: utf-8 -*-
"""
Specialised agents for the multi-agent pipeline.

Each agent class inherits from :class:`BaseAgent` and implements
a focused analysis scope (technical, intelligence, decision, risk).
"""

from src.agent.agents.base_agent import BaseAgent

# Slim build: the specialised agents (technical/intel/decision/risk/
# portfolio) were removed with the multi-agent orchestrator. Only the base
# agent is needed by the classic analysis pipeline.
__all__ = [
    "BaseAgent",
]
