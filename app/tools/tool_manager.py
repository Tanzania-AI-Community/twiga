import inspect
import json
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from langchain_core.messages import AIMessage

from app.database.enums import MessageRole
from app.database.models import Message, User
from app.services.profile import Catalog
from app.tools.internal_args import get_internal_tool_args
from app.tools.registry import (
    TOOL_FUNCTION_MAP,
    TOOL_PREFLIGHT_MAP,
    ToolName,
    get_tools_metadata,
)


# Simple Types replacements for OpenAI types
@dataclass
class Function:
    name: str
    arguments: str


@dataclass
class ToolExecutionResult:
    content: str
    source_chunk_ids: Optional[list[int]] = None


@dataclass
class ChatCompletionMessageToolCall:
    id: str
    function: Function
    type: str = "function"

    def model_dump(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "function": {
                "name": self.function.name,
                "arguments": self.function.arguments,
            },
            "type": self.type,
        }


class ToolManager:
    def __init__(self):
        self.logger = logging.getLogger(__name__)

    def get_tools_metadata_from_registry(
        self,
        available_classes: str,
        allowed: frozenset[ToolName] | None = None,
        catalog: Catalog | None = None,
    ) -> list:
        """
        Get tools metadata for the allowed tools from the tool registry.

        Args:
            available_classes: JSON string mapping class names to their IDs
            e.g. '{"Geography Form 2": 1}'
            allowed: The tools the current agent mode may use (default: all)
            catalog: Subjects and forms offered to the profile tools
        """
        return get_tools_metadata(
            available_classes=available_classes, allowed=allowed, catalog=catalog
        )

    def extract_tool_calls(self, llm_response: AIMessage) -> list[dict[str, Any]]:
        """
        This method extracts valid tool calls from the LLM response. If no valid tool calls are found,
        it attempts to recover malformed tool calls from the response content.

        Args:
            llm_response (AIMessage): The response from the LLM.

        Returns:
            list[dict[str, Any]]: A list of tool call dictionaries. If no tool calls are found, an empty list is returned.
        """
        tool_calls = []

        if hasattr(llm_response, "tool_calls") and llm_response.tool_calls:
            tool_calls = [
                {
                    "id": tool_call.get("id", f"call_{str(uuid.uuid4())}"),
                    "function": {
                        "name": tool_call["name"],
                        "arguments": json.dumps(tool_call.get("args", {})),
                    },
                    "type": "function",
                }
                for tool_call in llm_response.tool_calls
            ]
        else:
            self.logger.debug(
                "No valid tool calls found, attempting to recover malformed tool calls."
            )
            tool_call_data = self._catch_malformed_tool(str(llm_response.content))
            self.logger.debug(f"Recovered tool call data: {tool_call_data}")

            if tool_call_data:
                tool_calls = [tool_call_data.model_dump()]

        return tool_calls

    def _catch_malformed_tool(
        self, content_str: str
    ) -> Optional[ChatCompletionMessageToolCall]:
        """
        Parse response text to extract a tool call if present.
        """

        # Try XML format first
        xml_match = re.search(
            r"<function=([A-Za-z_]\w*)>(.*?)</function>", content_str, flags=re.DOTALL
        )
        if xml_match:
            self.logger.warning(
                "Malformed XML tool call detected, attempting recovery."
            )
            return ChatCompletionMessageToolCall(
                id=f"call_{str(uuid.uuid4())}",
                function=Function(
                    name=xml_match.group(1),
                    arguments=json.dumps(json.loads(xml_match.group(2).strip())),
                ),
                type="function",
            )

        # Try JSON format
        try:
            json_data = json.loads(content_str)
            if (
                isinstance(json_data, dict)
                and "name" in json_data
                and "parameters" in json_data
            ):
                self.logger.warning(
                    "Malformed JSON tool call detected, attempting recovery."
                )
                # Handle case where parameters is already a string
                params = json_data["parameters"]
                if isinstance(params, str):
                    try:
                        # Try parsing it in case it's a string-encoded JSON
                        params = json.loads(params)
                    except json.JSONDecodeError as e:
                        # If it fails to parse, use it as is
                        self.logger.warning(
                            "Failed to decode tool call parameters: %s", e
                        )
                return ChatCompletionMessageToolCall(
                    id=f"call_{str(uuid.uuid4())}",
                    function=Function(
                        name=json_data["name"],
                        arguments=(
                            json.dumps(params) if isinstance(params, dict) else params
                        ),
                    ),
                    type="function",
                )
        except json.JSONDecodeError as e:
            self.logger.warning("Failed to decode tool call JSON content: %s", e)

        return None

    async def process_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
        user: User,
        allowed: frozenset[ToolName] | None = None,
    ) -> list[Message]:
        """
        Process tool calls and return their responses as Message objects.

        `allowed` limits which tools may run. It is enforced here and not only in
        the schema sent to the model, because `_catch_malformed_tool` can recover
        any tool name from free text.
        """
        allowed_names = None if allowed is None else {tool.value for tool in allowed}
        tool_calls = [
            ChatCompletionMessageToolCall(
                id=call.get("id", f"call_{str(uuid.uuid4())}"),
                function=Function(
                    name=call["function"]["name"],
                    arguments=call["function"]["arguments"],
                ),
                type="function",
            )
            for call in tool_calls
        ]

        tool_responses = []
        for tool_call in tool_calls:
            function_name = tool_call.function.name
            try:
                if allowed_names is not None and function_name not in allowed_names:
                    self.logger.warning(
                        "Refused tool %s: not available in this mode", function_name
                    )
                    raise ValueError("tool_not_available")

                tool_function, tool_function_args = self._prepare_tool_call(
                    function_name, tool_call.function.arguments, user
                )
                result = await tool_function(**tool_function_args)
                tool_responses.append(
                    self._tool_response(user, tool_call.id, function_name, result)
                )
            except Exception as e:
                self.logger.error(f"Error in {function_name}: {str(e)}")
                tool_responses.append(
                    Message(
                        user_id=user.id,
                        role=MessageRole.tool,
                        content=json.dumps({"error": str(e)}),
                        tool_call_id=tool_call.id,
                        tool_name=tool_call.function.name,
                    )
                )
        return tool_responses

    async def run_preflights(
        self,
        tool_calls: list[dict[str, Any]],
        user: User,
        allowed: frozenset[ToolName] | None = None,
    ) -> list[Message]:
        """
        Answer the tool calls that a preflight check settles without running the tool.

        The caller runs (and announces) only the other calls. A preflight that
        fails is logged, and its tool then runs as usual. A tool outside `allowed`
        gets no preflight, so `process_tool_calls` refuses it.
        """
        allowed_names = None if allowed is None else {tool.value for tool in allowed}
        responses = []
        for call in tool_calls:
            function_name = call["function"]["name"]
            preflight = TOOL_PREFLIGHT_MAP.get(function_name)
            if preflight is None or (
                allowed_names is not None and function_name not in allowed_names
            ):
                continue
            try:
                _, args = self._prepare_tool_call(
                    function_name, call["function"]["arguments"], user
                )
                result = await preflight(**args)
            except Exception as e:
                self.logger.warning(
                    f"Preflight for {function_name} failed; running the tool: {e}"
                )
                continue
            if result is not None:
                responses.append(
                    self._tool_response(user, call["id"], function_name, result)
                )
        return responses

    def _prepare_tool_call(
        self, function_name: str, arguments: str, user: User
    ) -> tuple[Callable[..., Awaitable[Any]], dict[str, Any]]:
        """Return the tool function and its validated arguments, internal ones included."""
        function_args = json.loads(arguments)

        # Convert class_id to int (Gemini returns it as string due to enum constraints)
        if "class_id" in function_args:
            function_args["class_id"] = int(function_args["class_id"])

        tool_function = TOOL_FUNCTION_MAP.get(function_name)
        if tool_function is None:
            raise ValueError(
                f"Unknown tool: {function_name}, cannot process tool call."
            )

        tool_function_args = self._build_tool_args(
            function_name=function_name,
            user=user,
            function_args=function_args,
        )
        # validate the final tool function args against the tool function signature to avoid runtime errors
        self._validate_tool_args(
            function_name=function_name,
            tool_function=tool_function,
            tool_function_args=tool_function_args,
        )
        return tool_function, tool_function_args

    def _tool_response(
        self, user: User, tool_call_id: str, function_name: str, result: Any
    ) -> Message:
        split_result: ToolExecutionResult = self._to_tool_execution_result(
            result=result, function_name=function_name
        )
        return Message(
            user_id=user.id,
            role=MessageRole.tool,
            content=split_result.content,
            tool_call_id=tool_call_id,
            tool_name=function_name,
            source_chunk_ids=split_result.source_chunk_ids,
        )

    def _build_tool_args(
        self, user: User, function_name: str, function_args: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            internal_args = get_internal_tool_args(
                function_name=function_name, user=user
            )

            if not isinstance(internal_args, dict):
                self.logger.error(
                    f"Internal args for tool {function_name} must be a dictionary got {type(internal_args)}."
                )
                internal_args = {}

        except Exception as e:
            self.logger.error(
                f"Failed to build internal args for tool {function_name}: {str(e)}",
                exc_info=True,
            )
            internal_args = {}

        return {**function_args, **internal_args}

    def _validate_tool_args(
        self,
        function_name: str,
        tool_function: Any,
        tool_function_args: dict[str, Any],
    ) -> None:
        try:
            inspect.signature(tool_function).bind(**tool_function_args)
        except TypeError as e:
            self.logger.error(
                f"Tool arg validation failed for function '{function_name}'. "
                f"Error: {str(e)}. provided tool_function_args: {tool_function_args}",
            )
            raise ValueError(
                f"Invalid args for tool '{function_name}': {str(e)}"
            ) from e

    def _to_tool_execution_result(
        self,
        result: Any,
        function_name: str,
    ) -> ToolExecutionResult:

        if function_name == ToolName.search_knowledge.value:
            return ToolExecutionResult(
                content=result.get("content", ""),
                source_chunk_ids=result.get("source_chunk_ids"),
            )

        # all other tools return string content only
        return ToolExecutionResult(content=str(result))
