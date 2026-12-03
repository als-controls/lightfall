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
- `toast`;
- `dialog_opened` and `dialog_closed`.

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
