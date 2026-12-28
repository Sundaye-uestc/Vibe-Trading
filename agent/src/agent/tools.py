"""BaseTool + ToolRegistry: tool infrastructure."""

from __future__ import annotations

import json
from functools import cached_property
import logging
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, TYPE_CHECKING
from collections.abc import Collection
from contextvars import ContextVar

from src.product.tool_policy import ToolPolicy
if TYPE_CHECKING:
    from src.tools.path_utils import FileRoots

durable_context = ContextVar("durable_context", default=None)

logger = logging.getLogger(__name__)


class BaseTool(ABC):
    """Tool base class.

    Attributes:
        name: Unique tool identifier.
        description: Tool description shown to the LLM.
        parameters: Parameter definition in JSON Schema format.
        repeatable: Whether the tool may be called more than once.
    """

    name: str = ""
    description: str = ""
    parameters: Dict[str, Any] = {}
    repeatable: bool = False
    is_readonly: bool = True
    replay_after_compaction = False
    background_safe = False
    # Workspace mutations invalidate earlier reads; a write isolated to a
    # different store may opt out (for example, cross-session memory).
    invalidates_readonly_cache: bool = True
    # Opt in only for read tools whose provider understands a canonical
    # security identifier. Execution/trading tools never infer permission here.
    market_identity_argument: str | None = None
    # Pure, side-effect-free computation: identical args always produce the
    # same result, so the loop may serve repeated identical calls from cache
    # instead of re-executing them (financial_rigor calc/verify, etc.).
    deterministic: bool = False
    # Seconds an identical successful call may be answered from that same cache.
    # ``deterministic`` covers pure computation; a read-only data fetch is not
    # pure -- a quote or a filing list genuinely can change -- but it is stable
    # over one run, so it opts in with a window rather than caching for the
    # whole run. 0 leaves the tool uncached, which is the default.
    #
    # This exists because layer-1 context compression deletes older tool results
    # and tells the model it may re-fetch with the same arguments. Without a
    # window, every re-fetch is a fresh network round trip behind a 1s host
    # throttle: one 600127 run issued tencent_quote 5x, get_stock_news 4x and
    # get_market_data 18x with byte-identical arguments.
    cache_ttl: float = 0.0

    @classmethod
    def check_available(cls) -> bool:
        """Check if this tool's dependencies are met.

        Override in subclasses to check for API keys, packages, etc.
        Tools that return False are excluded from the registry.
        """
        return True

    @abstractmethod
    def execute(self, **kwargs: Any) -> str:
        """Execute the tool and return a JSON string."""

    def to_openai_schema(self) -> Dict[str, Any]:
        """Convert to OpenAI function calling format."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters or {"type": "object", "properties": {}, "required": []},
            },
        }


class FileBoundTool:
    """Tool whose filesystem checks use the host's file-root configuration.

    Args:
        roots: File roots authorized by the host.
    """

    def __init__(self, *, roots: FileRoots | None = None) -> None:
        if roots is not None:
            self.roots = roots

    @cached_property
    def roots(self) -> FileRoots:
        from src.config.accessor import get_env_config
        from src.tools.path_utils import FileRoots

        return FileRoots.from_config(get_env_config().api)


def host_tool_name(tool: BaseTool, registered: Collection[str]) -> str:
    """Validate a trusted host registration before adding it to either catalog.

    Args:
        tool: Read-only, non-trading tool supplied by the host.
        registered: Existing tool names to check for collisions.

    Returns:
        The validated tool name with surrounding whitespace removed.

    Raises:
        TypeError: The supplied tool is not a BaseTool.
        ValueError: The name is empty, already registered, or reserved for trading,
            or the tool is marked as trading or is not read-only.
    """
    if not isinstance(tool, BaseTool):
        raise TypeError("host tools must be BaseTool instances")
    name = str(getattr(tool, "name", "")).strip()
    if not name:
        raise ValueError("host tools require a non-empty name")
    if name in registered:
        raise ValueError(f"host tool name collides with registered tool: {name}")
    if bool(getattr(tool, "is_trading_tool", False)):
        raise ValueError("host tools cannot be marked as trading tools")
    if not bool(getattr(tool, "is_readonly", False)):
        raise ValueError("host tools must be read-only")
    if name.startswith(("trading_", "broker_", "mcp_live_")):
        raise ValueError("host tools cannot use a reserved trading tool name")
    if any(token in name.casefold() for token in ("place_order", "cancel_order")):
        raise ValueError("host tools cannot use an order-entry name")
    return name


class ToolRegistry:
    """Store tools and enforce policy at dispatch.

    Args:
        policy: Explicit tool policy used to validate execution arguments.

    Raises:
        TypeError: The supplied policy is not a ToolPolicy.
    """

    def __init__(
        self, *, policy: ToolPolicy | None = None,
    ) -> None:
        if policy is not None and not isinstance(policy, ToolPolicy):
            raise TypeError("ToolRegistry requires an explicit ToolPolicy")
        if policy is not None:
            self.policy = policy
        self._tools: Dict[str, BaseTool] = {}
        self._import_failures: Dict[str, str] = {}
        self._registration_failures: Dict[str, str] = {}

    @cached_property
    def policy(self) -> ToolPolicy:
        from src.config.accessor import get_env_config
        return ToolPolicy.from_config(get_env_config())

    def register(self, tool: BaseTool) -> None:
        """Register a tool by its declared name, replacing any entry with that name.

        Args:
            tool: Tool instance to store in the registry.
        """
        self._tools[tool.name] = tool

    def register_host_tool(self, tool: BaseTool) -> None:
        """Register one explicitly supplied, non-trading host tool.

        Host tools enter the registry through explicit registration.

        Args:
            tool: Read-only host tool with a unique, non-reserved name.

        Raises:
            TypeError: The supplied tool is not a BaseTool.
            ValueError: The tool is ineligible or its name is empty, reserved, or already registered.
        """
        name = host_tool_name(tool, self._tools)
        self._tools[name] = tool

    def check_policy(self, name: str, params: Dict[str, Any]) -> tuple[bool, str, Dict[str, Any]]:
        """Apply the mandatory registry policy before a hook or a tool can run.

        Args:
            name: Tool name to check against the active policy.
            params: Candidate arguments for the tool call.

        Returns:
            Whether the call is allowed, the decision reason, and the policy-adjusted arguments.
        """
        return self.policy(name, params)

    def get(self, name: str) -> Optional[BaseTool]:
        """Retrieve a tool by name.

        Args:
            name: Registered tool name to look up.

        Returns:
            The corresponding tool, or None when the name is absent.
        """
        return self._tools.get(name)

    def get_definitions(self) -> List[Dict[str, Any]]:
        """List all tools in OpenAI function calling format.

        Returns:
            A function definition for each registered tool in registry order.
        """
        return [t.to_openai_schema() for t in self._tools.values()]

    def record_import_failure(self, module_name: str, reason: str) -> None:
        """Record a tool module that could not be imported during discovery.

        Args:
            module_name: Name of the module that failed to import.
            reason: Diagnostic describing the import failure.
        """
        self._import_failures[module_name] = reason

    def record_registration_failure(self, tool_name: str, reason: str) -> None:
        """Record a discovered tool that could not be instantiated.

        Args:
            tool_name: Name of the tool that could not be registered.
            reason: Diagnostic describing the registration failure.
        """
        self._registration_failures[tool_name] = reason

    def _unavailable_reason(self, name: str) -> tuple[str, str] | None:
        registration_reason = self._registration_failures.get(name)
        if registration_reason is not None:
            return name, registration_reason

        for module_name, reason in self._import_failures.items():
            expected_tool_name = module_name.removesuffix("_tool")
            if name in {module_name, expected_tool_name}:
                return module_name, reason
        return None

    def execute(self, name: str, params: Dict[str, Any]) -> str:
        """Check registry policy and invoke the named tool if allowed.

        Args:
            name: Tool name to look up and authorize.
            params: Arguments to check before invoking the tool.

        Returns:
            The tool's JSON result, or a JSON error for missing tools, policy refusals,
            or execution failures.
        """
        tool = self._tools.get(name)
        if not tool:
            unavailable = self._unavailable_reason(name)
            if unavailable is not None:
                source, reason = unavailable
                return json.dumps(
                    {
                        "status": "error",
                        "error": (
                            f"Tool '{name}' is unavailable because '{source}' failed "
                            f"during registry construction: {reason}"
                        ),
                        "registry_incomplete": True,
                        "failed_source": source,
                    },
                    ensure_ascii=False,
                )

            payload: Dict[str, Any] = {
                "status": "error",
                "error": f"Tool '{name}' not found",
            }
            failure_count = len(self._import_failures) + len(
                self._registration_failures
            )
            if failure_count:
                payload["registry_incomplete"] = True
                payload["registry_failure_count"] = failure_count
                payload["error"] += (
                    f"; the registry is incomplete because {failure_count} tool "
                    "source(s) failed during startup"
                )
            return json.dumps(payload, ensure_ascii=False)
        try:
            # Enforce policy at the shared registry so direct or unoffered calls cannot bypass it.
            allowed, reason, params = self.check_policy(name, params)
            if not allowed:
                return json.dumps({"status": "error", "skipped": True, "error": reason})
            context = durable_context.get()
            if context and context[0] == name:
                from src.scheduling.inbox import delegate

                durable_context.set(None)
                remote = delegate(tool, params, self.policy.file_roots, context[1:])
                if remote is not None:
                    return remote
            return tool.execute(**params)
        except Exception as exc:
            logger.exception("Tool %s failed", name)
            return json.dumps({
                "status": "error", "tool": name,
                "error": str(exc),
            }, ensure_ascii=False)

    @property
    def tool_names(self) -> List[str]:
        """List tool names in registry order.

        Returns:
            A list of the currently registered names.
        """
        return list(self._tools.keys())

    @property
    def import_failures(self) -> Dict[str, str]:
        """Report module import failures captured during discovery.

        Returns:
            A copy of the mapping from failed module names to diagnostic messages.
        """
        return dict(self._import_failures)

    @property
    def registration_failures(self) -> Dict[str, str]:
        """Report tool instantiation failures captured during assembly.

        Returns:
            A copy of the mapping from failed tool names to diagnostic messages.
        """
        return dict(self._registration_failures)

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: str) -> bool:
        return name in self._tools
