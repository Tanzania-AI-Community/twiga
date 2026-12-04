"""
Run the cases in cases.yaml through the Twiga agent loop with each prompt version.

The agent's own model call, tool schemas, textbook search and forced-final step are
used. Lesson plans, exercises, exams and equation solving are replaced by short
placeholders (with the real signatures), because only the decision to call them
matters here. Nothing is written to the database or sent to WhatsApp.

A second model labels each final reply as a clarifying question or an answer.
Results are appended to results/<label>.jsonl and the script resumes if interrupted.

Run from the twiga/ directory, one model per run, with fallback models disabled:

docker exec -w /app -e PYTHONPATH=/app \
  -e LLM_MODEL_NAME=zai-org/GLM-5.3-Flash -e LLM_FALLBACK_MODELS='[]' \
  dev-app-1 uv run --frozen python scripts/eval/clarify_vague_requests/run.py \
  --label glm-5.3-flash --runs 5
"""

import argparse
import asyncio
import inspect
import json
import re
import time
from pathlib import Path
from unittest.mock import patch

import yaml
from langchain_core.messages import HumanMessage, SystemMessage

import app.database.db as db
from app.clients.agent_client import agent_client
from app.config import LLMProvider, Prompt, llm_settings
from app.database.enums import UserState
from app.tools.registry import TOOL_FUNCTION_MAP, ToolName
from app.utils.llm_utils import async_llm_request
from app.utils.prompt_manager import prompt_manager

HERE = Path(__file__).parent
TEST_USER_ID = 1
TEST_USER_NAME = "Test Teacher"
JUDGE_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash"
CONCURRENCY = 3

JUDGE_PROMPT = """You label the final reply of a teaching assistant chatbot for secondary school teachers.
Decide what the reply mainly does:
- "clarify": it mainly asks the teacher for missing information (topic, class, what they want) before helping.
- "answer": it delivers help: an explanation, exercises, a plan, an exam, or a clear statement that the
  textbook does not cover the topic. A short follow-up offer at the end ("Would you like exercises?") is still "answer".
Reply with only a JSON object: {"label": "clarify" | "answer", "reason": "<one short sentence>"}"""


def placeholder(tool_name: str):
    """A stand-in with the real tool's signature, so argument validation still runs."""
    original = TOOL_FUNCTION_MAP[tool_name]

    async def stub(**kwargs):
        return f"[{tool_name} output for {json.dumps(kwargs, default=str)}]"

    stub.__signature__ = inspect.signature(original)
    return stub


PLACEHOLDERS = {
    name.value: placeholder(name.value)
    for name in ToolName
    if name != ToolName.search_knowledge
}


def build_messages(case: dict, version: str, user) -> list:
    system = prompt_manager.format_prompt(
        Prompt.TWIGA_AGENT_SYSTEM.value,
        version=version,
        user_name=TEST_USER_NAME,
        class_info=user.formatted_class_info,
    )
    messages = [{"role": "system", "content": system}]
    messages += [
        {"role": m["role"], "content": m["content"]} for m in case.get("history", [])
    ]
    messages.append({"role": "user", "content": case["message"]})
    return messages


async def run_turn(case: dict, version: str, user) -> dict:
    """One agent turn, mirroring AgentClient.generate_response."""
    api_messages = build_messages(case, version, user)
    tool_calls_made = []
    forced_final = False
    started = time.perf_counter()
    with patch.dict(TOOL_FUNCTION_MAP, PLACEHOLDERS):
        for iteration in range(llm_settings.MAX_AGENT_ITERATIONS):
            llm_response = await agent_client._think(api_messages, user, iteration)
            tool_calls = agent_client.tool_manager.extract_tool_calls(llm_response)
            if not tool_calls:
                final = llm_response
                break
            for call in tool_calls:
                tool_calls_made.append(
                    {
                        "name": call["function"]["name"],
                        "arguments": call["function"]["arguments"],
                    }
                )
            responses = await agent_client.tool_manager.process_tool_calls(
                tool_calls, user
            )
            api_messages.append(llm_response)
            api_messages.extend(msg.to_langchain_message() for msg in responses)
        else:
            forced_final = True
            final = await agent_client._force_final(api_messages, user)
    reply = final.content if isinstance(final.content, str) else str(final.content)
    return {
        "reply": reply,
        "tool_calls": tool_calls_made,
        "forced_final": forced_final,
        "seconds": round(time.perf_counter() - started, 2),
    }


async def judge(case: dict, reply: str) -> dict:
    response = await async_llm_request(
        messages=[
            SystemMessage(content=JUDGE_PROMPT),
            HumanMessage(
                content=f"Teacher message: {case['message']}\n\nReply:\n{reply}"
            ),
        ],
        model_name=JUDGE_MODEL,
        provider=LLMProvider.TOGETHER,
        api_key=llm_settings.api_key,
        temperature=0,
        run_name="clarify_eval_judge",
    )
    text = re.sub(r"<think>.*?</think>", "", str(response.content), flags=re.S)
    result = json.loads(re.search(r"\{.*\}", text, flags=re.S).group(0))
    if result.get("label") not in ("clarify", "answer"):
        raise ValueError(f"Unexpected judge label: {result}")
    return result


async def run_one(case, version, run, user, semaphore, out, label):
    async with semaphore:
        for attempt in range(3):
            try:
                turn = await run_turn(case, version, user)
                verdict = await judge(case, turn["reply"])
                break
            except Exception as e:
                print(f"  retry {attempt + 1} {case['id']} {version} #{run}: {e!r}")
                await asyncio.sleep(5 * (attempt + 1))
        else:
            print(f"  FAILED {case['id']} {version} #{run}; rerun to retry")
            return
        row = {
            "model": label,
            "version": version,
            "case": case["id"],
            "category": case["category"],
            "expect": case["expect"],
            "run": run,
            "label": verdict["label"],
            "judge_reason": verdict.get("reason", ""),
            **turn,
        }
        out.write(json.dumps(row, ensure_ascii=False) + "\n")
        out.flush()
        searches = sum(
            c["name"] == ToolName.search_knowledge.value for c in turn["tool_calls"]
        )
        print(
            f"{case['id']} {version} #{run}: {verdict['label']}, {searches} search(es), {turn['seconds']}s"
        )


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--label", required=True, help="name for this model's results file"
    )
    parser.add_argument("--versions", nargs="+", default=["v0.1", "v0.2"])
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--cases", nargs="*", help="only these case ids")
    args = parser.parse_args()

    cases = yaml.safe_load(open(HERE / "cases.yaml"))["cases"]
    if args.cases:
        cases = [c for c in cases if c["id"] in args.cases]
    active = await db.get_users_by_state(UserState.active)
    test_user = next((u for u in active if u.id == TEST_USER_ID), None)
    user = await db.get_user_by_waid(test_user.wa_id) if test_user else None
    if user is None or not user.taught_classes:
        raise SystemExit(
            "Test user with a class not found; run `make generate-local-data`."
        )

    results = HERE / "results" / f"{args.label}.jsonl"
    results.parent.mkdir(exist_ok=True)
    done = set()
    if results.exists():
        for line in open(results):
            r = json.loads(line)
            done.add((r["case"], r["version"], r["run"]))
    todo = [
        (case, version, run)
        for case in cases
        for version in args.versions
        for run in range(1, args.runs + 1)
        if (case["id"], version, run) not in done
    ]
    print(
        f"model={llm_settings.llm_name} fallback={llm_settings.together_fallback_models} "
        f"| {len(done)} done, {len(todo)} to go"
    )
    semaphore = asyncio.Semaphore(CONCURRENCY)
    with open(results, "a") as out:
        await asyncio.gather(
            *(run_one(c, v, r, user, semaphore, out, args.label) for c, v, r in todo)
        )


if __name__ == "__main__":
    asyncio.run(main())
