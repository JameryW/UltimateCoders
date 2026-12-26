"""
UltimateAgents — Distributed AI Coding System

A multi-agent coding system with shared memory and multi-repo code retrieval.
"""

from ultimate_agents.agent import Worker
from ultimate_agents.engine import Engine, create_engine
from ultimate_agents.memory import LongTermMemory, MemoryEntry, MemoryKey, ShortTermMemory

__version__ = "0.1.0"
__all__ = [
    "Engine",
    "create_engine",
    "Worker",
    "MemoryKey",
    "MemoryEntry",
    "ShortTermMemory",
    "LongTermMemory",
]
