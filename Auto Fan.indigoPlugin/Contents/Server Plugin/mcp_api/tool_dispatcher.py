"""
Dispatcher for the hidden `mcp_tool_invoke` action.

MCP Advanced Tools calls
executeAction("mcp_tool_invoke", props={"tool": <name>, "arguments": <JSON string>})
and receives a JSON string back. Arguments cross the boundary as a JSON string
because indigo.Dict cannot carry None values or $-prefixed keys.

Reply envelope (always a JSON string, never an exception):
  {"status": "ok", "result": <any JSON>}
  {"status": "error", "error": {"type": "validation|not_found|conflict|internal",
                                "message": str, "details": <optional JSON>}}
"""

import inspect
import json
import logging
from typing import Any, Dict

from .tool_service import ToolError, ToolService

logger = logging.getLogger("Plugin")

READ_TOOLS = {
    "get_config", "list_zones", "get_zone", "list_backups", "get_zone_status",
    "list_recommendations", "get_override_summary",
}
WRITE_TOOLS = {
    "create_zone", "update_zone", "delete_zone", "update_zone_season", "update_plugin_config",
    "create_backup", "restore_backup", "set_comfort_offset", "clear_comfort_offset",
    "clear_lock", "decide_recommendation",
}


class ToolDispatcher:
    def __init__(self, service: ToolService):
        self._tools = {name: getattr(service, name) for name in READ_TOOLS | WRITE_TOOLS}

    def tool_names(self):
        return sorted(self._tools)

    def dispatch(self, tool_name: str, arguments_json: str) -> str:
        try:
            handler = self._tools.get(tool_name)
            if handler is None:
                return self._error("not_found",
                                   f"Unknown tool {tool_name!r}; available: {', '.join(self.tool_names())}")
            try:
                arguments = json.loads(arguments_json or "{}")
            except json.JSONDecodeError as e:
                return self._error("validation", f"arguments is not valid JSON: {e}")
            if not isinstance(arguments, dict):
                return self._error("validation", "arguments must be a JSON object")
            try:
                inspect.signature(handler).bind(**arguments)
            except TypeError as e:
                return self._error("validation", f"bad arguments for {tool_name}: {e}")

            # Reads can be frequent (status questions); keep them out of the Indigo log
            log = logger.info if tool_name in WRITE_TOOLS else logger.debug
            log(f"🔧 MCP tool invoked: {tool_name}")
            result = handler(**arguments)
            return json.dumps({"status": "ok", "result": result}, default=str)
        except ToolError as e:
            return self._error(e.error_type, e.message, e.details)
        except Exception as e:
            logger.exception(f"MCP tool {tool_name!r} failed")
            return self._error("internal", f"{type(e).__name__}: {e}")

    @staticmethod
    def _error(error_type: str, message: str, details: Any = None) -> str:
        error: Dict[str, Any] = {"type": error_type, "message": message}
        if details is not None:
            error["details"] = details
        logger.warning(f"MCP tool error ({error_type}): {message}")
        return json.dumps({"status": "error", "error": error}, default=str)
