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
