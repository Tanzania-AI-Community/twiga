from types import SimpleNamespace

import pytest
import yaml

from app.utils import prompt_manager as module
from app.utils.paths import paths
from app.utils.prompt_manager import PromptManager


def _registry() -> dict[str, str]:
    return yaml.safe_load(paths.PROMPT_REGISTRY.read_text(encoding="utf-8"))["prompts"]


def test_every_registered_prompt_is_loaded_from_its_file() -> None:
    manager = PromptManager()

    for name, relative_path in _registry().items():
        text = (paths.PROMPTS / relative_path).read_text(encoding="utf-8")
        assert manager.get_prompt(name) == text


def test_every_prompt_file_is_registered() -> None:
    files = {
        str(path.relative_to(paths.PROMPTS)) for path in paths.PROMPTS.rglob("*.txt")
    }

    assert files == set(_registry().values())


@pytest.fixture
def registry_dir(tmp_path, monkeypatch: pytest.MonkeyPatch):
    registry = tmp_path / "prompts.yml"
    registry.write_text("prompts:\n  greeting: greeting.txt\n", encoding="utf-8")
    monkeypatch.setattr(
        module, "paths", SimpleNamespace(PROMPTS=tmp_path, PROMPT_REGISTRY=registry)
    )
    return tmp_path


def test_missing_prompt_file_fails_at_startup(registry_dir) -> None:
    with pytest.raises(FileNotFoundError, match="greeting"):
        PromptManager()


def test_trace_version_changes_with_the_text(registry_dir) -> None:
    def version() -> str:
        metadata = PromptManager().build_trace_metadata(system_prompt_name="greeting")
        return metadata["system_prompt_version"]

    prompt = registry_dir / "greeting.txt"
    prompt.write_text("Hello {name}", encoding="utf-8")
    first = version()
    assert version() == first

    prompt.write_text("Habari {name}", encoding="utf-8")
    assert version() != first


def test_unknown_prompt_name() -> None:
    with pytest.raises(KeyError, match="not found"):
        PromptManager().format_prompt("nope")
