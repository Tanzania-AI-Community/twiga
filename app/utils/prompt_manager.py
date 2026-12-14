import hashlib
import logging

import yaml

from app.utils.paths import paths

logger = logging.getLogger(__name__)


class PromptTemplate:
    def __init__(self, template: str):
        self.template = template
        # Identifies the exact text in traces, so no version needs to be bumped
        self.fingerprint = hashlib.sha256(template.encode("utf-8")).hexdigest()[:8]

    def format(self, **kwargs) -> str:
        try:
            return self.template.format(**kwargs)
        except KeyError as e:
            raise ValueError(f"Missing required parameter: {e}")
        except Exception as e:
            raise ValueError(f"Error formatting prompt: {e}")


class PromptManager:
    def __init__(self):
        self._prompts: dict[str, PromptTemplate] = {}
        self._load_prompts_from_registry()

    def _load_prompts_from_registry(self) -> None:
        """Load prompt templates from the registry (prompts.yml) and the prompts directory."""
        if not paths.PROMPT_REGISTRY.exists():
            raise FileNotFoundError(
                f"Prompt registry not found at {paths.PROMPT_REGISTRY}"
            )

        with open(paths.PROMPT_REGISTRY, encoding="utf-8") as f:
            data = yaml.safe_load(f)

        registry: dict[str, str] = data.get("prompts") or {}

        if not registry:
            raise ValueError("No prompts found in registry.")

        for name, relative_path in registry.items():
            prompt_path = paths.PROMPTS / relative_path
            if not prompt_path.is_file():
                raise FileNotFoundError(
                    f"Prompt file missing for '{name}': {prompt_path}"
                )
            self._prompts[name] = PromptTemplate(
                prompt_path.read_text(encoding="utf-8")
            )
            logger.debug(f"Loaded prompt '{name}'")

    def _get(self, name: str) -> PromptTemplate:
        if name not in self._prompts:
            raise KeyError(f"Prompt '{name}' not found in registry.")
        return self._prompts[name]

    def get_prompt(self, name: str) -> str:
        """Get the raw template text of a prompt."""
        return self._get(name).template

    def format_prompt(self, name: str, **kwargs) -> str:
        return self._get(name).format(**kwargs)

    def build_trace_metadata(
        self,
        *,
        system_prompt_name: str,
        user_prompt_name: str | None = None,
    ) -> dict[str, str]:
        metadata = {
            "system_prompt_name": system_prompt_name,
            "system_prompt_version": self._get(system_prompt_name).fingerprint,
        }

        if user_prompt_name is not None:
            metadata.update(
                {
                    "user_prompt_name": user_prompt_name,
                    "user_prompt_version": self._get(user_prompt_name).fingerprint,
                }
            )

        return metadata


# Initialize the global instance
prompt_manager = PromptManager()
