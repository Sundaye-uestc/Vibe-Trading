"""Remember tool: LLM-initiated persistent memory operations (save / recall / forget / reinforce)."""

from __future__ import annotations

import json
from typing import Any

from src.agent.tools import BaseTool
from src.memory.lifecycle import MemoryLifecycle
from src.memory.store import MemoryStore
from src.memory.actions import ResearchMemoryActions
from src.memory.persistent import PersistentMemory


class RememberTool(BaseTool):
    """Save, recall, or forget cross-session memories.

    Memories persist to ~/.vibe-trading/memory/ and survive across sessions.
    """

    name = "remember"
    description = (
        "Persistent cross-session memory. "
        "save: store user preferences, strategy insights, or project context. "
        "recall: search past memories by keyword. "
        "forget: remove a memory by title. "
        "reinforce: provide quality feedback on a memory. "
        "Use title for classic memories and name for typed research notes. "
        "thesis: record the user’s investment thesis with its symbol, reason and invalidation, "
        "fetching the observed entry close. review: check due horizons. Never treat a saved note as current market evidence."
    )
    is_readonly = False
    invalidates_readonly_cache = False
    parameters = {
        "type": "object",
        "properties": {
            **ResearchMemoryActions.parameters["properties"],
            "action": {
                "type": "string",
                "enum": ["save", "recall", "forget", "reinforce", "thesis", "review"],
                "description": "save | recall | forget | reinforce | thesis | review",
            },
            "title": {
                "type": "string",
                "description": "Memory title (for save/forget)",
            },
            "content": {
                "type": "string",
                "description": "Memory content (for save)",
            },
            "memory_type": {
                "type": "string",
                "enum": ["user", "feedback", "project", "reference"],
                "description": "Memory category (default: project)",
            },
            "query": {
                "type": "string",
                "description": "Search query (for recall)",
            },
            "event": {
                "type": "string",
                "enum": ["task_success", "task_failure", "user_confirm", "user_reject"],
                "description": "Feedback event type (for reinforce)",
            },
            "source": {
                "type": "string",
                "enum": ["user", "system"],
                "description": "Feedback source: user (full confidence) or system (discounted). Default: system",
            },
        },
        "required": ["action"],
    }
    repeatable = True

    def __init__(self, memory: PersistentMemory | MemoryStore | None = None) -> None:
        """Initialize RememberTool.

        Args:
            memory: PersistentMemory instance (auto-created if omitted).
        """
        self._typed = isinstance(memory, MemoryStore)
        self._research = ResearchMemoryActions(memory if self._typed else None)
        if not self._typed:
            self._memory = memory or PersistentMemory()
            self._lifecycle = MemoryLifecycle(self._memory)

    def execute(self, **kwargs: Any) -> str:
        """Execute a memory action.

        Args:
            **kwargs: Must include action; other params depend on action.

        Returns:
            JSON result string.
        """
        action = kwargs.get("action", "save")

        if self._typed or action in ("thesis", "review") or (
            action in ("save", "forget") and kwargs.get("name") and not kwargs.get("title")
        ):
            return self._research.execute(**kwargs)
        if action == "save":
            return self._save(kwargs)
        if action == "recall":
            return self._recall(kwargs)
        if action == "forget":
            return self._forget(kwargs)
        if action == "reinforce":
            return self._reinforce(kwargs)
        return json.dumps({"status": "error", "error": f"Unknown action: {action}"})

    def _save(self, kwargs: dict) -> str:
        title = kwargs.get("title", "")
        content = kwargs.get("content", "")
        if not title or not content:
            return json.dumps(
                {"status": "error", "error": "title and content required"}
            )
        memory_type = kwargs.get("memory_type", "project")
        try:
            path = self._memory.add(title, content, memory_type, description=title)
        except ValueError as exc:
            return json.dumps({"status": "error", "error": str(exc)})
        if path is None:
            return json.dumps(
                {
                    "status": "skipped",
                    "message": f"Duplicate write blocked for: {title}",
                }
            )
        return json.dumps(
            {"status": "ok", "message": f"Saved: {title}", "path": str(path)}
        )

    def _recall(self, kwargs: dict) -> str:
        query = kwargs.get("query", "")
        if not query:
            return json.dumps({"status": "error", "error": "query required"})
        entries = self._memory.find_relevant(query)
        # Track access for each recalled entry so importance decay
        # reflects actual usage patterns.
        for e in entries:
            self._lifecycle.track_access(e)
        results = [
            {"title": e.title, "type": e.memory_type, "content": e.body[:2000]}
            for e in entries
        ]

        from src.config.accessor import get_env_config
        if get_env_config().memory.links_enabled:
            try:
                from src.memory.semantic_links import SemanticLinker
                linker = SemanticLinker(self._memory._dir)
                for i, e in enumerate(entries):
                    relations = linker.load_relations(e.path)
                    if relations:
                        results[i]["related"] = [
                            {"target": t, "score": round(s, 2)} for t, s in relations[:3]
                        ]
            except Exception:
                pass

        reply = {"status": "ok", "count": len(results), "memories": results}
        from src.memory.store import research_memory_root

        if research_memory_root().is_dir():
            try:
                typed = json.loads(self._research.execute(action="recall", query=query))
                for name in ("theses", "notes", "journal", "reminder"):
                    if typed.get(name):
                        reply[name] = typed[name]
            except (OSError, ValueError):
                reply["research_unavailable"] = True
        return json.dumps(reply, ensure_ascii=False)

    def _forget(self, kwargs: dict) -> str:
        title = kwargs.get("title", "")
        if not title:
            return json.dumps({"status": "error", "error": "title required"})
        removed = self._memory.remove(title)
        msg = f"Removed: {title}" if removed else f"Not found: {title}"
        return json.dumps({"status": "ok" if removed else "not_found", "message": msg})

    def _reinforce(self, kwargs: dict) -> str:
        title = kwargs.get("title", "")
        event = kwargs.get("event", "")
        if not title or not event:
            return json.dumps({"status": "error", "error": "title and event required"})
        source = kwargs.get("source", "system")
        if source not in ("user", "system"):
            source = "system"
        success = self._lifecycle.reinforce(title, event, source)
        if success:
            return json.dumps(
                {"status": "ok", "message": f"Reinforced: {title} ({event})"}
            )
        return json.dumps(
            {"status": "skipped", "message": f"Reinforce skipped for: {title}"}
        )
