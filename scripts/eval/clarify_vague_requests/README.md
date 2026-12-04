# Clarifying vague requests: agent prompt eval

Reproducible comparison of the Twiga agent system prompts `v0.1` and `v0.2`
for issue #271. It checks whether the agent asks one clarifying question for vague
requests, still acts on clear ones, and avoids search loops.

## Files

- `cases.yaml`: 28 test messages. 14 are vague (`expect: clarify`) and 14 are clear (`expect: answer`). The clear ones include tool requests, follow-ups that earlier turns make clear, and a photo as the agent receives it.
- `run.py`: runs every case several times per prompt version through the agent loop and labels each final reply with a second model. Results go to `results/<label>.jsonl`, and the script resumes if interrupted.
- `report.py`: prints one comparison table per model from `results/`.

## What is real and what is not

- **Real:** the agent's model call (`AgentClient._think`), the tool schemas, `ToolManager` argument handling, the forced-final step and the textbook search on the local database.
- **Placeholders:** lesson plans, exercises, exams and equation solving return a short placeholder with the real signature, because only the agent's decision to call them is measured.
- **Not touched:** nothing is written to the database or sent to WhatsApp.
- **Labelling:** `deepseek-ai/DeepSeek-V4.1-Flash` labels each final reply as `clarify` or `answer`. A vague case counts as correct only if the reply asks a question *and* no tool was called.

## Run

Needs the local stack with seed data (`make generate-local-data`), and `LLM_API_KEY` and Google ADC for the embeddings.
Run one model at a time, with fallback models disabled so the named model answers every turn:

```bash
docker exec -w /app -e PYTHONPATH=/app \
  -e LLM_MODEL_NAME=zai-org/GLM-5.3-Flash -e LLM_FALLBACK_MODELS='[]' \
  dev-app-1 uv run --frozen python scripts/eval/clarify_vague_requests/run.py \
  --label glm-5.3-flash --runs 5

python3 scripts/eval/clarify_vague_requests/report.py
```

`--versions` and `--cases` restrict a run, for example `--cases v01 c04 --runs 1` for a quick check.

## Results (2026-12-05, 5 runs per case, local Geography Form 2 data)

| | GLM-5.3-Flash v0.1 | GLM-5.3-Flash v0.2 | DeepSeek-V4.1-Flash v0.1 | DeepSeek-V4.1-Flash v0.2 |
|---|---|---|---|---|
| Vague: asked one question, no tool | 61/70 (87%) | **70/70 (100%)** | 70/70 (100%) | 70/70 (100%) |
| Clear: answered, not asked back | 70/70 | 70/70 | 68/70 | 69/70¹ |
| Clear content: searched the textbook | 55/55 | 54/55² | 53/55 | 55/55 |
| Clear: searches per turn (mean / max) | 1.66 / 6 | **1.27 / 2** | 2.06 / 8 | **1.31 / 3**³ |
| Clear: more than 2 searches in a turn | 12/70 (17%) | **0/70** | 15/70 (21%) | **2/70 (3%)**³ |
| Hit the iteration limit (forced final) | 0/140 | 0/140 | 1/140 | 0/140 |
| Citation markers with no search in the turn | 0/140 | 1/140² | 0/140 | 0/140 |
| Clear: median seconds per turn | 4.6 | 4.2 | 2.7 | 2.5 |

- With v0.1, "other name of longitude" (the #271 incident) took 3–4 searches in every GLM run, and the photo case took 4–6. One DeepSeek photo run made 8 searches and was forced to a final answer.
- With v0.1 on GLM, "explain everything in the textbook" (5/5), "explain geography" (2/5) and "create an exam" (2/5) searched instead of asking. With v0.1 on DeepSeek, "Rufiji river basin" was asked back 2/5 times.

¹ The exam placeholder was read as a failed exam, and the reply offered alternatives. This is an artefact of the placeholder.
² One `h01` run ("explain it again in simpler words") answered from the earlier turn without searching, and its citation markers pointed to an unrelated chunk.
³ Both are the photo case with two questions (two topics). The prompt allows one lookup plus one retry per topic.

## Limits

- The local seed data has one class, so the rule for teachers with several classes is not tested.
- Production also has Wikipedia resources for some classes. They are not in the local database, so search behaviour on that content is not covered.
- Results vary between runs. Small differences (one or two out of 70) are within normal variation.
