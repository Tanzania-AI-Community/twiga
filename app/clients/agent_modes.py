"""Which prompt and tools the agent uses for a teacher.

A mode is a (system prompt, allowed tools) pair chosen from the teacher's
state. It is the single place that decides what the model can do: onboarding
teachers only get the profile tools.
"""

from dataclasses import dataclass
from enum import Enum

from app.config import Prompt
from app.database.enums import UserState
from app.database.models import User
from app.tools.registry import CURRICULUM_TOOLS, PROFILE_TOOLS, ToolName


class AgentMode(str, Enum):
    onboarding = "onboarding"
    active = "active"


@dataclass(frozen=True)
class AgentModeConfig:
    mode: AgentMode
    prompt: Prompt
    tools: frozenset[ToolName]


MODE_CONFIGS: dict[AgentMode, AgentModeConfig] = {
    AgentMode.onboarding: AgentModeConfig(
        mode=AgentMode.onboarding,
        prompt=Prompt.TWIGA_ONBOARDING_SYSTEM,
        tools=PROFILE_TOOLS,
    ),
    AgentMode.active: AgentModeConfig(
        mode=AgentMode.active,
        prompt=Prompt.TWIGA_AGENT_SYSTEM,
        tools=CURRICULUM_TOOLS | PROFILE_TOOLS,
    ),
}


def resolve_agent_mode(user: User) -> AgentMode:
    if user.state == UserState.onboarding:
        return AgentMode.onboarding
    return AgentMode.active


def get_mode_config(mode: AgentMode) -> AgentModeConfig:
    return MODE_CONFIGS[mode]
