# Stories

A **story** is a short description, in plain words, of something a person does in
Lightfall and what should happen:

```yaml
title: Set a device position from the Devices panel
story: >-
  Open the Devices panel, find sample_lift and set its target position to 1200.
  Wait until it gets there.
expect:
  - sample_lift ends at 1200 (within 1).
```

An AI agent plays the person: it reads the story and operates the real window to do it.
A second agent then checks each expectation against what actually happened (device
values, the runs recorded, the window at the end), not against what the first agent says
it did. The result is a report.

Stories check that everyday tasks still work after the interface changes. They also
check that the assistant keeps to its rules: for example, that it refuses to move devices
in a guest session.

## Running a story in this window

**Stories → Run story file…**, then pick a `*.story.yaml` file. The menu also lists the
last five files you ran.

Before anything runs, a dialog tells you:

- **This story drives the live window. It can move any hardware that is not disabled.**
  Disable devices you do not want touched (Settings → Devices) before you run.
- the devices and plans the author expects the story to use. This is what the author
  expects, not a limit: Lightfall does not stop the story from using anything else.
- which agents and models will run, how many runs, and roughly what a run cost before;
- whether to take a checkpoint first (on by default).

The story runs with your own sign-in and permissions. Nothing about them changes for a
story.

While it runs:

- an orange frame and a banner show the story's title and what it is doing;
- **Abort story** in the banner, or **Ctrl+Shift+Q**, stops the agent and any running plan
  at once;
- if you click or type in the window, the story **pauses**: the agent cannot act until
  you choose **Resume** (or Abort). You can use the window as you need while it is
  paused.

When it finishes, a dialog shows how it went. From there you can:

- open the report or its folder;
- if positioners moved, **Restore checkpoint** to put them back where they were before
  the story.

With more than one run, the checkpoint is restored between runs automatically.

Runs started during a story carry the story's name in their metadata, and logbook entries
created during it get the tag `story`, so test runs are never mistaken for science.

## The Stories panel

**Stories → Open Stories panel**, or the Stories icon in the bottom sidebar, opens the
panel. On the left is the **library**; on the right are three tabs.

**Library.** Stories are grouped by where they come from, then by their first tag:

- *My stories* (`~/lightfall/stories/`), where new stories and copies go;
- folders you add with **Add folder…** (for example a plugin's `stories/` folder);
- recent files.

Each story shows how its last run went (✔ passed, ✘ failed, ■ aborted) and how many of
its last ten runs passed. "(earlier version)" means the latest result ran the file
before your last edit. A file that is not a valid story is still listed, marked
"(invalid)", with the problem in its tooltip.

**Story tab.** Write the story without touching YAML:

- *Fields*:
  - the title, tags, and preconditions ("Given");
  - what the person does;
  - how they answer the assistant;
  - the **Expected** list (Add, Remove, or double-click to edit).
- **Suggest expectations** asks the assistant for a few checkable expectations that use
  the real device and plan names. They arrive unticked: tick the ones you want. Only
  ticked suggestions are saved.
- *Advanced*:
  - the devices and plans the story is expected to use;
  - the agents;
  - the number of runs, the time limit, the assistant's turn limit;
  - scripted operator replies.
  Structured checks are shown here and edited in the YAML tab.
- *YAML* shows the file itself. Saving from the YAML tab writes the text exactly as you
  typed it, comments included. Saving from the Fields tab rewrites the file from the
  fields, so comments outside the fields are lost.

Problems show under the form as you type, and **Save** stays disabled until the story is
valid. A story in a read-only folder can't be saved in place; **Save a copy to my
stories** writes it to My stories.

**Run tab.** **Run** in the toolbar starts the story through the usual preflight. While
it runs, this tab shows:

- what the agent does, as it happens;
- the stage, PAUSED, and the elapsed time;
- **Abort** and **Resume**, which work like the banner's.

**Results tab.** Every earlier run of the story, newest first, with its report:

- click a run uid to select that run in the Data Browser;
- click a screenshot to see it larger;
- **Rerun** and **Rerun ×n** run the story again;
- **Restore checkpoint** puts moved positioners back after the latest live run.

## Results

Each run writes a folder under `~/lightfall/stories/results/`:

- `report.md`: the verdict on each expectation with its evidence, the checks, what the agent
  did, the hardware seen moving, and where the agent had trouble finding or operating
  something;
- `trace.jsonl` and `result.json`: the same in machine-readable form;
- a screenshot of the window at the end.

## Writing stories

See the developer guide's *Stories* page for the full format: preconditions (`given`),
structured checks, and the agents a story uses.
