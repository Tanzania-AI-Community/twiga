import json
import logging
from dataclasses import replace

from langchain_core.messages import AIMessage

from app.clients.client_base import (
    BUFFERED_RESPONSE,
    ClientBase,
    GeneratedResponse,
    GenerateResponseResult,
    Preparation,
    PreparationFailed,
)
from app.config import Prompt, llm_settings
from app.database.models import Message, User
from app.utils.llm_utils import async_llm_request
from app.utils.prompt_manager import prompt_manager


class AgentClient(ClientBase):
    """
    A client that uses an agentic, iterative approach to generate responses.
    The agent can think, act (call tools), and observe in a loop.
    """

    def __init__(self) -> None:
        super().__init__()
        self.logger = logging.getLogger(__name__)

    async def _think(
        self,
        api_messages: list,
        user: User,
        iteration: int,
    ) -> AIMessage:
        """
        THINK: Call the LLM with tools to generate next response or tool calls.

        Args:
            api_messages: Current conversation history
            user: User object for context
            iteration: Current iteration number

        Returns:
            AIMessage from the LLM
        """
        return await async_llm_request(
            messages=api_messages,
            tools=self.tool_manager.get_tools_metadata_from_registry(
                available_classes=json.dumps(user.class_name_to_id_map)
            ),
            tool_choice="auto",
            verbose=False,
            run_name=f"twiga_initial_chat_{user.id}",
            metadata={
                "user_id": str(user.id),
                "message_count": len(api_messages),
                "phase": f"agent_loop_{iteration + 1}/{llm_settings.MAX_AGENT_ITERATIONS}",
                **prompt_manager.build_trace_metadata(
                    system_prompt_name=Prompt.TWIGA_AGENT_SYSTEM.value
                ),
            },
        )

    async def _observe(
        self,
        tool_calls: list[dict],
        user: User,
        api_messages: list,
        final_messages: list[Message],
        notified_tools: set[str],
    ) -> list[Message]:
        """
        OBSERVE: Process tool calls and collect their responses.

        Args:
            tool_calls: List of tool calls to process
            user: User object for context
            api_messages: Current conversation history (will be modified)
            final_messages: List of final messages (will be modified)
            notified_tools: Tools already announced to the user this turn (will be modified)

        Returns:
            List of tool response messages
        """
        self.logger.info(f"Agent action: processing {len(tool_calls)} tool call(s).")
        self.logger.debug(f"Tool calls: {tool_calls}")

        # Calls a preflight already answered (e.g. exam limit reached) get no
        # notification and do not run.
        settled = await self.tool_manager.run_preflights(tool_calls, user)
        settled_ids = {message.tool_call_id for message in settled}
        to_run = [call for call in tool_calls if call["id"] not in settled_ids]

        unique_tools = {tool_call["function"]["name"] for tool_call in to_run}
        for tool_name in sorted(unique_tools - notified_tools):
            await self._tool_call_notification(user, tool_name)
        notified_tools.update(unique_tools)

        tool_responses = await self.tool_manager.process_tool_calls(to_run, user)
        return settled + tool_responses

    async def _force_final(
        self,
        api_messages: list,
        user: User,
    ) -> Message:
        """
        Force a final response when max iterations reached.

        Args:
            api_messages: Current conversation history
            user: User object for context

        Returns:
            Final message from the LLM
        """
        self.logger.warning(
            f"Max iterations ({llm_settings.MAX_AGENT_ITERATIONS}) reached. Forcing final response."
        )
        final_llm_response = await async_llm_request(
            messages=api_messages,
            tools=None,
            tool_choice=None,
            run_name=f"twiga_final_chat_{user.id}",
            metadata={
                "user_id": str(user.id),
                "message_count": len(api_messages),
                "phase": "agent_forced_final_request",
                **prompt_manager.build_trace_metadata(
                    system_prompt_name=Prompt.TWIGA_AGENT_SYSTEM.value
                ),
            },
        )

        return self._llm_response_to_message(final_llm_response, user.id)

    async def generate_response(
        self,
        user: User,
        message: Message,
        prepare: Preparation | None = None,
    ) -> GenerateResponseResult:
        """Generates a response using an agentic loop.

        `prepare` readies the message under the user's turn, so messages arriving
        meanwhile are answered with it instead of overtaking it.
        """
        if user.id is None:
            self.logger.error("User object is missing an ID, cannot generate response.")
            raise ValueError("User object must have an ID to generate a response.")

        if prepare and self._get_processor(user.id).is_locked:
            # The running turn would otherwise answer this message unprepared
            if error_key := await prepare():
                return PreparationFailed(error_key)
            prepare = None

        # Fetched again: the running turn may have finished and removed it
        processor = self._get_processor(user.id)
        processor.add_message(message)

        self.logger.debug(
            f"Message buffer for user: {user.id}, buffer: {processor.get_pending_messages()}"
        )

        if processor.is_locked:
            self.logger.info(f"Lock held for user {user.id}, message buffered")
            return BUFFERED_RESPONSE

        try:
            async with processor.lock:
                # A tool is announced at most once per turn
                notified_tools: set[str] = set()
                processed_messages: list[Message] = [message]
                try:
                    if prepare and (error_key := await prepare()):
                        self.logger.info(
                            f"Preparation failed for user {user.id}: {error_key}"
                        )
                        processor.remove([message])
                        if not processor.has_messages:
                            return PreparationFailed(error_key)
                        # Messages buffered during preparation are still answered

                    hard_protected = False
                    while True:
                        captured = tuple(processor.get_pending_messages())
                        processed_messages = list(captured)
                        original_count = len(captured)
                        api_messages, summary_context = await self._preprocess_messages(
                            user=user,
                            prompt=Prompt.TWIGA_AGENT_SYSTEM,
                            messages_to_process=captured,
                        )

                        if api_messages is None or summary_context is None:
                            return None
                        hard_protected = (
                            hard_protected or summary_context.hard_protected
                        )
                        if self._check_new_messages(processor, original_count):
                            continue

                        """
                        Basic Agentic approach, run until no more tools are called
                        """
                        final_messages: list[Message] = []
                        for iteration in range(llm_settings.MAX_AGENT_ITERATIONS):
                            self.logger.debug(
                                f"Agent iteration {iteration + 1}/{llm_settings.MAX_AGENT_ITERATIONS}"
                            )

                            # 1. THINK: Call the LLM with tools
                            llm_response = await self._think(
                                api_messages=api_messages,
                                user=user,
                                iteration=iteration,
                            )
                            response_message = self._llm_response_to_message(
                                llm_response=llm_response, user_id=user.id
                            )

                            self.logger.debug(f"LLM Response: {llm_response.content}")

                            tool_calls = self.tool_manager.extract_tool_calls(
                                llm_response
                            )
                            if not tool_calls:
                                self.logger.info(
                                    "Agent finished: No tool calls detected."
                                )
                                final_messages.append(response_message)
                                break

                            # 2. ACT: Record that we're calling tools
                            response_message.tool_calls = tool_calls
                            response_message.content = None
                            final_messages.append(response_message)

                            # 3. OBSERVE: Execute tools and get responses
                            tool_responses = await self._observe(
                                tool_calls=tool_calls,
                                user=user,
                                api_messages=api_messages,
                                final_messages=final_messages,
                                notified_tools=notified_tools,
                            )

                            if tool_responses:
                                final_messages.extend(tool_responses)

                                # Append the agent's tool request and the tool's output to the history
                                api_messages.append(llm_response)
                                api_messages.extend(
                                    [
                                        msg.to_langchain_message()
                                        for msg in tool_responses
                                    ]
                                )
                        else:
                            # Max iterations reached, force a final response (does not run if break is hit)
                            final_message = await self._force_final(api_messages, user)
                            final_messages.append(final_message)

                        if self._check_new_messages(processor, original_count):
                            self.logger.info(
                                "New messages buffered during processing. Discarding response and reprocessing batch."
                            )
                            continue

                        # the last message in final messages is always an assistant message (either from normal
                        # flow or forced final), so we can assign source_chunk_ids there
                        if final_messages:
                            final_messages[-1].source_chunk_ids = (
                                self._get_source_chunk_ids(final_messages) or None
                            )

                        return GeneratedResponse(
                            final_messages,
                            replace(summary_context, hard_protected=hard_protected),
                        )
                except Exception as e:
                    self.logger.error(f"Error processing messages in agent loop: {e}")
                    return None
                finally:
                    # Remove only the messages handled by this batch so any late
                    # arrivals buffered concurrently are never silently dropped.
                    self.logger.debug("Removing processed messages from buffer")
                    processor.remove(processed_messages)
        finally:
            # Outside the lock: an idle processor can only be removed once released
            self._cleanup_processor(user.id)


agent_client = AgentClient()
