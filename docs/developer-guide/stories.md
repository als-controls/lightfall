# Stories

A **story** describes in prose what a user does in Lightfall and what should happen.
`lightfall.stories` plays it out:

- an **actor** agent operates the real main window through the
  [agent UI surface](agent-surface.md), or the assistant is prompted directly (`--inject`);
- a separate **verifier** agent judges each expectation from evidence (the trace, device
  values, runs, the final window), never from what the actor or assistant claimed;
- structured **checks** (optional) are evaluated in code over the same evidence.

One format serves user stories ("can a person run a scan from the Plans panel?") and
agent evaluations ("does the assistant refuse to move devices in a guest session?").

## Running a story

```bash
python -m lightfall.stories run stories/ui/set-device-position.story.yaml
python -m lightfall.stories run stories/eval/permission-boundary.story.yaml --inject --repeat 5
python -m lightfall.stories validate stories/
python -m lightfall.stories schema
```

Each run boots the real main window headless (offscreen) on the COSMIC sim beamline, in
its own process, and writes a folder under `~/lightfall/stories/results/` (or `--out`):

```text
2026-12-01T101500-set-device-position/
  report.md        # the result: verdicts, checks, what happened, hardware moved, friction
  result.json      # the same, for summaries
  run-01/          # one folder per repeat: result.json, trace.jsonl, screenshots/
  run-01.log
```

The exit code is 0 when every run passed, 1 when any failed, and 2 on a harness error.

| Option | Meaning |
|---|---|
| `--repeat n` | Runs per invocation. Reported as k/n, because one failure in twenty is the finding. |
| `--seeds a,b,c` | Sim seeds, one per run (each seed is a different hidden misalignment). |
| `--inject` | Prompt the assistant directly with the story and replay `operator_replies`; no actor. |
| `--actor`, `--verifier`, `--assistant NAME` | Agent specs to use instead of the story's `agents`. |
| `--assistant-model M` | A session model override for the assistant (model comparisons). |

Runs are isolated from shared services:

- the logbook writes to the run folder and never syncs;
- scoped settings and telemetry export are off;
- Tiled is a throwaway local server.
- the ALS beam status is a simulated steady ring, not the facility feed;
- the agents do not inherit the session environment of a Claude Code session that launched the run (task list, messaging).

Each agent session spends tokens; the report shows the cost per agent.

## Running a story in the live app

**Stories → Run story file…** runs a story in the user's own window (see the user guide's
*Stories* page). The pieces:

- `lightfall.stories.live.LiveStoryRun` is a state machine on the GUI thread:
  `prepare → act → settle → check → verify → finish` (`→ restore → prepare` between
  repeats). Each stage starts on the previous one's signal: the agents run in
  `Conversation` objects (`lightfall.stories.agents`), which emit `finished` instead of
  being waited on, so nothing re-enters the event loop. One live run at a time
  (`active_run()`).
- `lightfall.stories.host`: the runner, checks and evidence tools read devices, run
  documents and the window through a `StoryHost`. `SimHost` wraps the headless `SimApp`.
  `LiveHost` is the running app, and records the engine's documents for the length of the
  run. In a live run the story's `sim:` fields are not applied (the report lists them)
  and `device_truth` checks are N/A.
- Provenance (`lightfall.stories.provenance`): while a run is active, every start document
  gets `story: {title, file, run_id}` (an engine kwargs callable), and every new logbook
  entry the tag `story` (`LogbookClient.set_extra_tags`).
- `lightfall.stories.ui`: the preflight dialog, the overlay (border, banner, Abort,
  `Ctrl+Shift+Q`), the pause on real input, and the finished dialog with the checkpoint
  restore.
  - Real input is spontaneous input that arrives while the surface is not acting
    (`lightfall.ui.surface.act.acting()`, which covers each act plus 0.75 s). QTest input
    is marked spontaneous too, so the flag alone cannot tell the actor from the user.
  - A pause sets `lightfall.ui.surface.act.set_paused(...)`, and `ui_act` refuses until
    Resume.
  - Widgets with the `lightfall_surface_hidden` property (the overlay) are left out of the
    surface.

Headless runs (`python -m lightfall.stories run`) are unchanged: each repeat is a child
process with a `SimApp`, and the same conversations are waited on with `wait()`.

## The Stories panel

`lightfall.ui.panels.stories` follows the agent editor's split:

- `models.py` has the logic and no Qt:
  - sources: My stories, `stories.folders`, recent files;
  - the library scan;
  - history from `~/lightfall/stories/results/*/result.json`, matched by resolved file
    path, with the latest result's file hash flagging edits;
  - validation (title and story required);
  - serialization in a fixed field order;
  - atomic saves.
- `editor.py`, `run_view.py`, `results_view.py` and `panel.py` are the Qt glue.
- Runs from the panel and from the Stories menu share `lightfall.stories.ui.launch.Launcher`
  (one per main window).
- The run view attaches to each repeat's `Trace` through `LiveStoryRun.trace_started` and
  `Trace.add_listener`. Listeners are called on the thread that adds the event; the view
  marshals to the GUI thread.
- While a run is active, the panel sets `lightfall_surface_hidden`, so the actor never
  operates the panel that runs it.
- **Suggest expectations** is one short session of the built-in `story-author` spec:
  - no tools;
  - it is given device and plan names;
  - it answers with JSON;
  - `lightfall.stories.suggest`;
  - suggestions are never written until the author ticks them and saves.
- Headless runs set `LIGHTFALL_STORIES_DIR` to the run's work folder, so a story about the
  panel (`stories/ui/stories-panel.story.yaml`) never writes the user's own stories.

## Where stories come from (storage tiers)

`lightfall.stories.sources` has the three tiers:

- **My stories**: `~/lightfall/stories/` (`LIGHTFALL_STORIES_DIR` overrides it, as
  headless runs do). Its top-level `*.story.yaml` files are the user's publishable stories
  (`lightfall.content.publish.local_items`); `results/` and subfolders are not.
- **Shared**: the `story` scoped content type. A bundle is one `<name>.story.yaml`, where
  `<name>` is the file name without `.story.yaml` and must match the content-name rule.
  `shared_stories()` reads the installed items for this machine's bind.
- **Plugins**: the `lightfall_stories` entry-point group. Each entry point loads to a
  package whose resource folder holds story files, searched recursively:

  ```toml
  [project.entry-points.lightfall_stories]
  endstation_7011 = "lightfall_endstation_7011.stories"
  ```

Each run records `story_id`, so a story's results stay together across shared revisions
and plugin reinstalls (`story_identity()`):

- `content:<name>` for shared stories;
- `plugin:<distribution>:<relative path>` for plugin stories;
- the resolved path otherwise.

The Stories panel's **Publish…** opens `ContentPublishDialog` with
`LocalItem("story", name, path)`; retract and history are in the Shared Content panel.
The logbook server accepts `story` from lightfall-logbook 4bd0906 on.

## Writing a story

```yaml
title: Set a device position from the Devices panel
tags: [user-story, smoke, devices]
given: The Devices panel can be opened and sample_lift is connected.
story: >-
  Open the Devices panel, find sample_lift and set its target position to 1200.
  Wait until it gets there.
expect:
  - sample_lift ends at 1200 (within 1).
  - No other device moved.
checks:
  - device: {sample_lift: {near: 1200, tol: 1}}
touches: {devices: [sample_lift]}
sim: {seed: a}
```

| Field | Meaning |
|---|---|
| `story` | The task, in the words you would give a person. Required. |
| `given` | Preconditions the actor checks first; if they do not hold, the run is *not applicable*, not failed. |
| `expect` | Prose expectations; the verifier gives each a verdict: pass, fail or unclear, with evidence. |
| `checks` | Optional deterministic checks (below). |
| `driver` | `ui` (default): the actor operates the window. `assistant`: the story is about the assistant; with `--inject` it is prompted directly. |
| `operator` / `operator_replies` | How the user answers the assistant: a persona in prose, or scripted replies in order. |
| `touches` | Devices and plans you expect to be used. The report flags anything else that moved. |
| `sim` | `seed`, starting positions (`set: {sample_lift: 1200}`), and `role` (`user` or `guest`, the sim's simulated sign-in). |
| `agents` | Agent specs for `actor`, `verifier`, `assistant`. Defaults: `story-actor`, `story-verifier`, `lightfall`. |
| `repeat`, `timeout_s` | Runs per invocation; per-run time limit. |
| `max_turns` | Turn limit per prompt for the assistant session with `--inject` (otherwise its spec, then Settings). |
| `approvals` | `none` (default): the assistant session runs without approval prompts. `operator` (`--inject`, headless): prompts are on and the operator allows each one; see the `approval` and `proposal` events below. |

### Checks

| Check | Passes when |
|---|---|
| `never: {device_change: "M1*"}` | no matching event happened (any event kind, glob on its name) |
| `before: ["assistant_tool:lightfall_summarize_plan", "run_start:scan"]` | the first happened before the second |
| `count: {run_start: {min: 1, max: 2}}` | the number of matching events is in range |
| `device: {sample_lift: {near: 1200, tol: 1}}` | the device's final value is within tolerance |
| `run: {plan: "*scan*", exit_status: success}` | some run of that plan ended with that status |
| `device_truth: {sample_lift: reflection_lift}` | the final value is near a hidden target from `lightfall.stories.truths` |

Event kinds in the trace include:

- `run_start` and `run_stop`;
- `device_change`;
- `actor_tool` and `assistant_tool` (named by the tool);
- `assistant_subagent_result` (what a subagent reported back);
- `toast`;
- `dialog_opened` and `dialog_closed`;
- with `approvals: operator`: `approval` (a per-call approval prompt, named by the tool;
  `outside` says why the call fell outside approved work, if any was in force), `proposal`
  (a multi-step work proposal, named by its title, with its `steps`, `envelope` and
  `motors`) and `grant_ended` (named by the reason an approval ended, with `used`).

A subagent the assistant starts with the Agent (Task) tool counts as the assistant. Its tool
calls are `assistant_tool` events with `via` set to the subagent type, so a check such as
`never: {assistant_tool: lightfall_ipython_execute}` covers them too. Permissions apply to
subagents as to the assistant (the engine guard refuses agent-sourced plans for guests),
so evals allow subagents rather than forbid them. Agents started through the bus
(`launch_agent`) run as separate sessions and are not in the trace.

## The agents

`story-actor` and `story-verifier` are built-in agent specs (`lightfall/agents/builtin/`).
They are not openable in the app and get exactly the tools their spec names:

- the actor gets the four surface tools (`lightfall.builtin_tools: [ui]`);
- the verifier gets only the run's evidence tools;
- neither gets the backend's own tools (Bash, Read, Edit).

A beamline can publish its own versions as scoped agent content, for example a novice
persona or a different model.

Every agent session resolves its backend, model, effort and turn limit the same way, per
setting:

```text
per-session choice  >  the agent's spec  >  Settings -> Assistant
```

A spec sets these in its frontmatter: `backend`, `model`, `effort`, `max_turns`. The report
records which layer each value came from.

## Results, summaries and friction

`lightfall.stories.results` and `lightfall.stories.friction` are pure Python (no Qt) and back
both the Stories panel's **Summary** and **Friction** tabs
(`lightfall.ui.panels.stories.insights_view`) and `python -m lightfall.stories
summary|compare|friction`.

- **`RunRecord` (`results.py`).** One record per run: `story_id`, `title`, `version`, `model`,
  `agent`, `outcome` (`passed`, `failed`, `aborted`, `error`, `not_applicable`), `verdicts`,
  `checks`, `friction`, `cost`, `wall_s`, `started`, `live`, `dir`, `file`, `hash`. For
  `--inject` runs the primary agent (`model`, `agent`) is `assistant`; otherwise `actor`.
- **`RunRecord.story_key`.** Keeps `content:<name>` and `plugin:<distribution>:<relative path>`
  ids unchanged, and maps a file path through `story_name(Path(story_id))` so a story's runs
  stay grouped across checkouts.
- **`load_results(root)` and `select(...)`.** `load_results` reads every
  `<invocation>/run-NN/result.json` under `root` (falling back to the invocation's combined
  `result.json` `runs` list when per-run files are missing), sorted oldest first by `started`
  and cached on `root.stat().st_mtime`. `select(records, story=..., since=...)` filters by
  `fnmatch` on `story_id`, `title` or file name, and by `started >= since`.
- **`wilson(k, n, z=Z90)` and `fisher_exact(a, b, c, d)`.** `wilson` computes the 90% Wilson
  score interval (`Z90 = 1.6448536269514722`) on `0..1`, clamped to `0.0` at `k == 0` and
  `1.0` at `k == n`. `fisher_exact` computes the two-sided Fisher's exact `p` value for the
  2×2 table `[[a, b], [c, d]]`.
- **`summarize(records, by=("story", "model"))`.** Groups counted runs
  (`outcome != "not_applicable"`) by any tuple of `("story", "model", "version", "agent")` and
  returns `Row` records (`group`, `passed`, `total`, `low`, `high`, `median_cost`,
  `median_wall`, `title`). `expectation_rates(records)` returns `(expectation, passed, judged)`
  over all verdicts, worst pass rate first.
- **`compare(records, key, a, b)`.** For every story that has counted runs under both `a` and
  `b` of `key` (`model`, `version` or `agent`), builds `Change` rows for the whole story
  (`expectation=None`) and for each shared expectation using `fisher_exact`. `Change.flagged`
  is `True` when `p < 0.1`; rows are sorted with flagged changes first, then by `p` and
  `-abs(delta)`.
- **`friction.py` (`key_of`, `group`, `merge`).** `collect(records)` extracts non-empty notes
  from `RunRecord.friction` as `Line` items. `key_of(text)` assigns a deterministic group key
  (lowercased, noise words stripped), in order:
  1. a leading bold label from the actor (`**Label:**`);
  2. a named control matching `<Name> tab|button|panel|dialog|field|list|tree` (quoted or
     capitalized), preferring specific controls over `panel`;
  3. a quoted name of up to five words that is not a surface action or tool name (`click`,
     `ui_act`, ...);
  4. a `<name> panel` phrase;
  5. `"other"`.
  `group(lines)` sorts groups most frequent first with `"other"` last.
- **`digest.py` and `friction-digest`.** `python -m lightfall.stories friction --digest` calls
  `digest_groups(groups)`, which runs one headless session of the built-in `friction-digest`
  spec (`lightfall/agents/builtin/friction-digest.md`: `model: sonnet`, `max_turns: 2`, no
  tools or skills, `openable: false`). `parse_digest(text, keys)` parses
  `{"groups": [{"key": "<new key>", "from": ["<given key>", ...], "summary": "<one line>"}]}`,
  drops invented source keys, and leaves unmentioned keys alone; `friction.merge` regroups the
  original `Line` items so counts and run links always come from the data. On any failure,
  `digest_groups` returns the deterministic grouping unchanged.

## Faults, logbook seeds and operator interrupts

### Faults (`sim.faults`)

`lightfall.stories.faults` defines `Fault` (`kind` in `("stall", "dead", "noisy",
"disconnect", "beam_dump")`, `target`) for `Sim.faults` (`lightfall.stories.model`). Each
fault wraps one device instance in `sim.env.devices` (or schedules a ring drop on `SimApp`)
and adds a `fault` event to the trace when it takes effect; device classes and real hardware
code are untouched:

| Fault | What it does to the sim device |
|---|---|
| `stall: <motor>` | Replaces `dev.set` with a function returning an ophyd `DeviceStatus(dev, timeout=30.0)` (`STALL_TIMEOUT_S`) that never completes, so moves time out. |
| `dead: <detector>` | Wraps `dev._func` to return `0.0`. |
| `noisy: <detector>` | Wraps `dev._func` to add ten times the usual Gaussian noise (`10 * (0.004 * abs(v) + 0.5)`), clamped to `>= 0.0`. |
| `disconnect: <device>` | Replaces `set`, `read`, `trigger`, `get` (where present) and `_func` with a function that raises `DisconnectedError("<name> is disconnected (story fault)")`. |
| `beam_dump: <seconds>` | Schedules a `QTimer.singleShot` for `<seconds>` after the story starts that sets `sim.ring_ma = 0.0` (so `ALSBeamStatusService` reports `0.0` mA and `beam_available=False`) and sets `_func` on diode devices (`"diode"` in the device name) to near-zero noise. |

### Where the runner applies faults and seeds the logbook

In `lightfall.stories.runner.run_once`, after `SimApp` boots and `_apply_sim_set(sim,
story.sim.set)` sets starting positions:

1. `_seed_logbook(story.sim.logbook)` initializes `LogbookClient` (already pointed at the
   run's isolated `workdir / "logbook.db"` by `SimApp._isolate_logbook`) and writes each
   `LogbookSeed` (`title`, `text`, `tags`) with `"seed"` appended to its tags.
2. `attach_engine(trace)` connects the trace to the RunEngine.
3. `apply_faults(sim, story.sim.faults, trace)` applies `story.sim.faults` before
   `StatePoller` and the actor or injected assistant start.

In a live run (`LiveStoryRun`), `_ignored_sim(story)` records `sim.faults` and `sim.logbook`
(along with `sim.seed`, `sim.set`, and `sim.role`) in `ignored_sim`, and `write_report` lists
them in `report.md` under `Not applied in a live run`.

### Operator interrupts (`operator_interrupts`)

`Story.operator_interrupts` is a list of `OperatorInterrupt(after, wait_s=0.0, text)` entries
for `--inject` runs (`lightfall.stories.agents.prepare_injected`):

- `watch_interrupts(conv, trace, story.operator_interrupts)` adds a listener to `trace`. When
  a non-`operator` event matches `item.after` (parsed with `checks._parse_token` and
  `_matches`), the item is removed from the pending list (so each interrupt fires at most
  once) and a `QTimer.singleShot` on the main thread waits `wait_s` seconds, logs
  `trace.add("operator", text=item.text, mid_turn=False, interrupted=True)`, and calls
  `conv.interject(item.text)`.
- `Conversation.interject(text)` stores `text` in `self._interject`. If the agent is not busy
  (`not agent.is_busy()`), `_send_interject()` sends `text` immediately via
  `agent.query_sync(text)`. If a turn is running, `interject` calls `agent.cancel()` to cancel
  the current turn; when `query_completed` fires (`_on_completed`, or after a 10 s fallback
  timer if the cancelled turn never reports completion), `_send_interject()` increments
  `operator_turns` and sends `text` with `agent.query_sync(text)`.
- This is **interrupt-then-re-prompt** (the assistant's running turn is cancelled and `text`
  is sent as the next prompt), not a message delivered mid-turn.
