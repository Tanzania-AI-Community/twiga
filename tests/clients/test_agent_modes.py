import pytest

from app.clients.agent_modes import AgentMode, get_mode_config, resolve_agent_mode
from app.clients.client_base import ClientBase
from app.config import Prompt
from app.database.enums import UserState
from app.database.models import User
from app.tools.registry import CURRICULUM_TOOLS, PROFILE_TOOLS


@pytest.mark.parametrize(
    ("state", "mode"),
    [
        (UserState.onboarding, AgentMode.onboarding),
        (UserState.active, AgentMode.active),
        (UserState.inactive, AgentMode.active),
    ],
)
def test_resolve_agent_mode(state: UserState, mode: AgentMode) -> None:
    assert resolve_agent_mode(User(wa_id="1", name="Ali", state=state)) is mode


def test_onboarding_mode_only_allows_profile_tools() -> None:
    config = get_mode_config(AgentMode.onboarding)

    assert config.tools == PROFILE_TOOLS
    assert config.prompt is Prompt.TWIGA_ONBOARDING_SYSTEM


def test_active_mode_allows_curriculum_and_profile_tools() -> None:
    config = get_mode_config(AgentMode.active)

    assert config.tools == CURRICULUM_TOOLS | PROFILE_TOOLS
    assert config.prompt is Prompt.TWIGA_AGENT_SYSTEM


@pytest.mark.parametrize("mode", list(AgentMode))
def test_every_mode_prompt_renders_the_name_as_data_and_the_classes(
    mode: AgentMode,
) -> None:
    config = get_mode_config(mode)
    user = User(wa_id="1", name="Luke Nuru", class_info={"geography": ["os2"]})

    rendered = ClientBase._render_system_prompt(user, config.prompt)

    assert "<teacher_name>Luke Nuru</teacher_name>" in rendered
    assert "Geography 🌎 (Form 2)" in rendered
    assert "Tell me what you would like to change in your profile" in rendered
