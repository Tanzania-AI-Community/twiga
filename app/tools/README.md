# Tools Documentation

This package contains all the tool calls available to Twiga. Each tool is isolated in its own folder under `app/tools/tool_code/`.

## Current Tools

- **search_knowledge** - Retrieves relevant information from the knowledge base (TIE textbooks)
- **create_lesson_plan** - Creates a lesson plan scaffold based on class context and topic
- **generate_exercise** - Generates practice questions based on course literature
- **solve_equation** - Solves mathematical equations with step-by-step solutions
- **generate_necta_style_exam** - Generates exams based on course literature using the NECTA style
- **update_my_name** - Saves the name the teacher wants to be called
- **update_my_classes** - Saves the complete list of subjects and forms the teacher teaches (it replaces the saved list)

The two `update_my_*` tools are *profile tools*: thin adapters over
`app/services/profile/`, which owns all validation and writes.

## Adding a New Tool

Follow these steps to add a new tool to Twiga:

### 1. Create Tool Structure

Create a new folder under `app/tools/tool_code/` with your tool name:

```
app/tools/tool_code/
  └── <TOOL_NAME>/
      ├── __init__.py
      └── main.py
```

The `main.py` file should contain your tool's main function.

### 2. Register Tool in Registry

Update `app/tools/registry.py`:

a) Add tool name to `ToolName` enum

b) Add function to `TOOL_FUNCTION_MAP` dictionary

c) Add tool metadata to `TOOLS_METADATA` list

d) (Optional) Add hidden internal arguments in `app/tools/internal_args.py`

Use this when a tool needs backend context (for example `user_id`) that the agent should not see or generate.

Example:
```python
from app.tools.registry import ToolName

def _build_<tool_name>_internal_args(user):
    if user.id is None:
        raise ValueError("Cannot inject internal args: user.id is None.")
    return {"user_id": user.id}

INTERNAL_TOOL_ARGS_MAPPING = {
    ToolName.<TOOL_NAME>.value: _build_<tool_name>_internal_args,
}
```

Notes:
- `ToolManager` loads these args via `get_internal_tool_args(...)`, merges them with LLM args, and validates the final signature before invoking the tool.
- Do not add internal-only args to `TOOLS_METADATA` (so they stay hidden from the agent).
- Ensure the tool function signature accepts the internal args.
- Internal args override any argument of the same name sent by the model. The profile
  tools use this to receive the sender as `user`, so the model can never choose whose
  profile changes.

e) Add the tool to a tool group in `registry.py`: `CURRICULUM_TOOLS` (the default for
new tools) or `PROFILE_TOOLS`. Agent modes (`app/clients/agent_modes.py`) decide which
groups the model may use: onboarding teachers only get `PROFILE_TOOLS`. The allowlist is
enforced in `ToolManager.process_tool_calls`, not only in the schema sent to the model.


### 3. Update System Prompts

Add tool usage guidance to the agent's system prompts:

- `app/assets/prompts/twiga/system.txt` - For the main agent

Add appropriate instructions in the tool usage section describing when and how to use your tool.

#### Prompt files

Prompts live under `app/assets/prompts/`, grouped by tool, then by variant or step
where needed. Each file is named after its role, `system.txt` or `user.txt`:

```text
equation_solver/standard/system.txt
equation_solver/concise/user.txt
lesson_plan/objectives/system.txt
exercise_generator/user.txt
```

Register each prompt in `app/assets/config/prompts.yml`, as a name and a path
relative to `app/assets/prompts/`:

```yaml
prompts:
  equation_solver_system: equation_solver/standard/system.txt
```

Python callers use the registry name, for example
`prompt_manager.format_prompt("equation_solver_system")`. Moving a prompt file
requires updating its path, but callers can stay unchanged when the registry
name stays the same.

To change a prompt, edit its file. Git holds the earlier versions, so reverting
the commit restores them, and each LLM trace records a short fingerprint of the
prompt text in `system_prompt_version` (and `user_prompt_version`).

### 4. Add User-Facing Message

Update `app/assets/strings/english.yml` to add a loading message for your tool
(profile tools have none: the reply itself confirms the change):

```yaml
tools:
  <TOOL_NAME>: "⏳ Processing your request, please hold..."
```

## Testing Tools

### Manual Testing
Test by chatting with the agent in the mock WhatsApp interface.

### Integration Testing

**Important:** Integration tests should NOT call external LLMs since they run on GitHub Actions.

1. Create a test file in `tests/` directory (e.g., `test_<TOOL_NAME>.py`)
2. Write tests that verify the tool's logic without LLM calls
3. Mock any LLM dependencies

### End-to-End Testing with LLM

For testing that requires LLM calls, create a script in the `scripts/tools/` directory. It can be run with:

**Start Docker services:**
```bash
docker-compose -f docker/dev/docker-compose.yml up -d
```

**Run test script:**
```bash
docker-compose -f docker/dev/docker-compose.yml --env-file .env run --rm app bash -c "PYTHONPATH=/app uv run python scripts/tools/test_<TOOL_NAME>.py"
```

This allows you to verify tool calls work correctly without needing to interact with the full system.
