# Assistant

Lightfall embeds a Claude-based agent that understands the application and
the beamline it is running on. It answers questions, but it can also *act*:
open panels, read and move devices, run plans, inspect data — and build new
panels and plans on request (covered separately in
[Customizing Lightfall with the Agent](agent-customization.md)). Every action
goes through an approval prompt unless you have allowed it.

## Setup

With the Claude Code backend (the default), the assistant needs Claude
credentials. In **File → Settings → Assistant**:

- **API key** — paste an Anthropic API key, or set the `ANTHROPIC_API_KEY`
  environment variable before launching.
- **OAuth** — if you have authenticated the Claude Code CLI on this machine
  (`claude auth login`), the settings page shows your OAuth status and the
  assistant can use that instead of an API key.

The same page selects the **model**, the **maximum turns** per request, and
the **permission mode** (see below).

## Using the assistant

Open the **Assistant** panel from the sidebar (lower section). Type
in the input field and press Enter to send (Shift+Enter inserts a newline).
The broom button clears the conversation and starts fresh.

You can keep typing while the assistant works. **Enter** sends the message into
the turn that is running: the assistant reads it at its next step (after the
tool call in progress) and adjusts, and the chat shows it as *You · steering*.
**Ctrl+Enter** holds the message in the queue strip above the input and sends
it when the turn ends. **Cancel** stops the turn. With the agy backend a
message cannot join a running turn, so Enter queues it as well.

A prompt spoken through the voice plugin follows the same rule as Enter: while
the assistant works it joins the running turn. It waits in the queue strip
instead when the backend cannot take it, when a permission or work approval
card is waiting, while a cancel settles, or when other prompts are already
queued (so it does not overtake them). A spoken answer to a question card
still goes to the card.

### Stopping

While the assistant works there are three ways to stop it:

- **Cancel** stops the assistant's turn. A plan already running in the
  RunEngine keeps running.
- **Stop after this step** (the step-over button left of Cancel) lets the
  action in progress finish and starts nothing new. Every further tool call in
  the turn is refused, and the assistant reports what it did and what remains.
  A running plan is asked to pause at its next checkpoint (Bluesky's deferred
  pause), so the current move or scan point completes. When the turn ends, a
  *Plan paused* card offers **Resume plan** and **Abort plan**; if the plan is
  still finishing its last point then, the card appears once it has paused.
- **Stop now and abort the plan** (same menu) aborts the plan in the RunEngine
  and cancels the turn. With no plan running it reads **Stop now** and only
  cancels.

Both buttons act only on a plan the assistant started. The RunEngine records
who submitted each plan, so a plan you started yourself (from a plan panel or
the console) is left running: *Stop after this step* does not pause it, the
hard stop reads **Stop now**, and a third entry, **Stop now and abort the
running plan**, is there if you do want it aborted too.

With the agy backend, answer a work proposal or a question card within about
two and a half minutes: agy abandons a tool call after three, so the card is
withdrawn first and the assistant is told there was no answer in time.

With the agy backend the stop is enforced the same way (every further tool
call is refused), but agy cannot be sent a message mid-turn, so it learns of
the stop from the refusal of its next tool call.

Sending the assistant a new message lifts *Stop after this step*.

The history button in the panel's title bar lists recent sessions; pick one to
resume it. **Browse all sessions…** opens a dialog where you can search past
sessions by title or first prompt, read a session's transcript, and resume it.

> 🖼️ **Image placeholder** — *Screenshot: Assistant panel with a short conversation and the input field at the bottom*

Things you can ask, with the simulated devices as examples:

**Questions and help**

- "How do I run a 2D grid scan?"
- "What's the difference between an absolute and a relative scan?"
- "Why did my last scan fail?"

**Application control**

- "Open the Devices panel"
- "What panels are available?"

**Device operations**

- "What motors are available?"
- "Read the temperature sensor"
- "Move motor to 2.5"

**Acquisition and data**

- "Run a 1D scan of motor from -5 to 5 with det, 21 points"
- "What's the RunEngine doing right now?"
- "Show me the last run in the visualization panel"

The assistant sees the same application state you do — the panel registry,
the device catalog, the plan registry, run history — so its answers are about
*your* session, not generic Bluesky advice.

### Adding things to a message

The **+** button left of the input adds context to the message you are writing:

- **Screenshot of the window**, or **of a panel** (any panel that is showing), taken
  at the moment you pick it.
- **Image or file…** from disk. Images are sent as pictures. Text files (logs, scripts,
  CSV; up to 200 kB) are sent as their text. Other files, such as HDF5 data, cannot be
  attached; attach the run instead.
- **Device…** from the catalog: its name, type, class and PV prefix, so the assistant
  knows exactly which one you mean. It still reads the current value itself.
- **Run…** from the data catalog: pick one of the twenty most recent runs. The assistant
  gets its uid, plan, time, status, motors and detectors, and fetches the data itself
  when it needs it. The list loads in the background, so the window stays responsive on
  a slow catalog.

You can also drop files onto the input, paste an image from the clipboard, and type
**@** to pick a device by name; a device you mention this way is attached for you.

Each attachment shows as a chip above the input until you send; the × on a chip removes
it. A message takes at most eight. In the chat, your message lists what was attached by
name. With the Claude backend the assistant sees pictures directly; with Gemini
Enterprise (agy) it is given the picture's file path and opens it itself.

### Copy, quote and send again

Point at one of your messages or one of the assistant's replies and small buttons appear
at its top right:

- **Copy** puts the message on the clipboard. For a reply this is the text as the
  assistant wrote it, including Markdown tables and code. If you have selected part of
  the message, only that part is copied.
- **Quote** adds the message (or the part you selected) to the input as a quotation, so
  you can ask about it.
- **Send again**, on your own messages, sends the same message once more, attachments
  included. It adds a new turn; it does not undo what happened after the first time.

### Context meter and Compact

The assistant can only hold so much of a conversation at once. After its first reply
a thin meter appears under the input box: **Context 62% · 124k of 200k**. It turns
amber at 70% and red at 85%, and the chat shows a one-line notice the first time it
goes red.

When the context fills up, the assistant summarizes the earlier conversation on its own
and carries on from the summary. That can happen in the middle of a long job, and the
summary keeps the gist but not every detail (exact positions it read, the wording of
what you asked). To choose the moment yourself, press **Compact** next to the meter
while the assistant is idle, for example before you start a long scan or alignment.
The chat then shows how far the context dropped. In a short conversation there is
little to gain: most of the context is the assistant's fixed instructions and tools,
which compacting does not shrink.

If the assistant compacts on its own, the chat says so. **Reset conversation** (the
broom) starts again from nothing instead. Compact is available with the Claude backend;
the meter and button do not appear with Gemini Enterprise (agy).

## Approval prompts

The assistant's tools follow a whitelist design: **read-only tools run
without asking** (listing panels and devices, reading values, checking run
status), and **everything that changes state requires your approval** —
moving a motor, running a plan, opening or closing panels, writing files.

When the assistant wants to use a tool that is not auto-approved, a prompt
appears in the chat showing the tool name and its exact input, with three
choices:

- **✓ Allow** — permit this one call
- **✗ Deny** — refuse it (the assistant is told, and can try something else)
- **∞ Always** — permit this tool for the rest of the session without asking
  again

> 🖼️ **Image placeholder** — *Screenshot: an approval prompt in the chat for `lightfall_move_motor` showing the motor name and target position, with Allow / Deny / Always buttons*

```{note}
Plans the assistant submits go through the same path as plans you run
yourself — including the Sample Metadata dialog and the RunEngine queue. You
keep the toolbar pause/stop/abort controls regardless of who started the run.
```

### Approving multi-step work once

Some jobs need many hardware actions: stepping a motor across the beam while
reading a signal, a scan followed by a move to the peak, several scans in a row.
Instead of asking for each one, the assistant can propose the whole job. One card
appears with:

- the steps, in plain words;
- a table of the motors that may move: where each is now, the range it may move
  within, its limits, the largest travel that range allows, and how many moves;
- any settings that may change and the values allowed;
- any registered plans that may run, and how many times;
- a time limit, and warnings (a range close to a limit, a long travel).

**✓ Approve** lets calls inside that envelope run without further prompts.
**✗ Decline** asks for an optional reason, which is sent to the assistant so it
can adjust and propose again. The ranges on the card cannot be edited; decline and
say what you want instead.

While the approval is in force the card stays above the input, showing how much
has been used, the time left and a **Revoke** button. Lightfall checks every
hardware call against the envelope before it runs:

- A move, setting change or plan run inside the envelope runs without a prompt.
  A plan is simulated first and is covered only if every motor it moves is listed
  and stays inside its range.
- Anything outside the envelope shows the normal approval prompt, with a line
  saying why it is outside. Allowing it does not widen the approval.
- Plans written as code (`lightfall_run_plan_code`), checkpoint restores, and
  shutters, valves and high-voltage devices are never covered. They always ask.
- All other tools behave as before.

The approval ends, and the card moves into the chat as a record saying why, when:

- the assistant's turn ends;
- the time limit passes;
- you press **Revoke**, **Cancel**, **Stop after this step** or **Stop now**;
- a hardware step fails, or a run is aborted or fails.

After that, hardware calls ask one at a time again until you approve a new
proposal. Each approval writes two logbook entries, tagged `approved-work`: one
when you approve (steps and envelope) and one when it ends (what was used and why
it ended).

Proposals are not offered under the `bypassPermissions` mode, where nothing asks.

### Permission modes

**File → Settings → Assistant → Permission Mode** adjusts the gate:

| Mode | Behavior |
|------|----------|
| `default` | Confirmation required for all non-read-only actions |
| `acceptEdits` | File-edit tools are also auto-approved |
| `bypassPermissions` | No confirmations (for unattended automation — use deliberately) |

## Skills and tools

The assistant's capabilities come from **agent plugins** — bundles of domain
prompts and tools. Built-in ones cover device operations, plan management,
engine control, panel building, beamline alignment, scan planning, and
adaptive (gpCAM/Tsuchinoko) experiment design; beamline deployments and user
plugins can add more.

**File → Settings → Assistant Tools** lists every agent plugin with a
checkbox to enable or disable it. Disabling a plugin removes its prompts and
tools from the assistant entirely.

## Tips

- **Be specific.** "Run a 1D scan of motor1 from -2 to 2 with det1, 41
  points" beats "run a scan".
- **Use it to learn.** "What plans are available?" or "explain what the
  adaptive scan parameters mean" are fast ways into the system.
- **Watch the prompts.** The approval dialog shows exactly what the assistant
  is about to do, with real parameter values — read them before allowing,
  especially for motor moves on real hardware.
- **Reset when switching topics.** Long conversations slow responses; the
  broom button starts a clean one.

## Using Gemini Enterprise (agy)

Instead of the Anthropic API, the assistant can run on Gemini Enterprise through
the Antigravity CLI (`agy`). Lightfall's tools, permission prompts, skills and
session history work the same way; only the model backend changes.

### Choosing a backend

The assistant runs on **Claude Code** (default) or **Gemini Enterprise** through the
Antigravity CLI (`agy`).

1. Open **File → Settings → Assistant**.
2. Under **Backend**, pick **Gemini (agy)**. The status line checks your sign-in.
3. If it says *Not signed in*, click **Sign in…**. A console window opens with agy's
   Google sign-in; finish it in the browser, then close the console. The status turns
   to *Signed in* within a few seconds.
4. Pick a **Model** (or leave *Default (agy)*) and an **Effort**, check the GCP
   project and location, and press **OK**.

Open assistant tabs switch to the new backend straight away; a tab that is mid-reply
switches when the reply ends. Each backend keeps its own session history.

Notes for Gemini:
- Costs are not shown (the cockpit shows tokens and context only).
- A model change applies from the next message.
- Reasoning effort is per model: the **Effort** list (in Settings and in the input
  row's tune menu) shows only the levels the selected model offers. A change in the
  tune menu applies from the next message and keeps the conversation (on Claude it
  starts a fresh one). A change in Settings restarts the assistant, as a model change
  in Settings does.
- Background subagents ("Agent tool") are not available yet.

### Preference keys

| Preference | Default | Meaning |
| --- | --- | --- |
| `agent_backend` | `claude-code` | Set to `agy` to use Gemini Enterprise. |
| `agy_path` | empty | Path to the agy executable. Empty means PATH, then the default install location. |
| `agy_gcp_project` | `lbl-gemini-enterprise-access` | GCP project that Gemini Enterprise usage is billed to. |
| `agy_gcp_location` | `global` | GCP location for agy. |
| `agy_model` | empty | agy base model id (for example `gemini-4-argon`). Empty means agy's default. |
| `agy_effort` | empty | Reasoning effort for that model (`low`, `medium`, `high`, ...). Empty means the model's default. |

### Signing in

Sign in once with the agy CLI or the Antigravity app (your Gemini Enterprise
licence is used); Lightfall reuses that sign-in and never changes it. Lightfall
keeps its own agy configuration separate from your personal agy settings, so
your own agy setup is not touched.

The agy home lives under `%APPDATA%\ncs\agy-home` (the roaming profile).
Profiles redirected to a UNC path are not supported, because the per-session
homes need directory junctions, which cannot point across network shares.

### Known limitations

- agy streams no thinking text, so there are no thinking bubbles.

## Letting an external agent operate the window

An external agent (such as Claude Code connected through `lightfall-mcp-bridge`) can read and
operate Lightfall's windows over IPC when you allow it.

In **File → Settings → Assistant → Behavior**, toggle **Let external agents operate the
window** (`remote.allow_ui_control`). This setting is **Off** by default and is stored per
user.

While the setting is On, Lightfall registers four trusted IPC actions:

| Action | Parameters | What it does |
| --- | --- | --- |
| `ui.snapshot` | `scope` (optional), `max_lines` (optional, default `400`) | Returns a text outline of Lightfall's windows: roles, names, values, states, and `[refs]`. |
| `ui.act` | `action`, `ref` or `role`/`name`/`within`, `value` (optional) | Operates a widget with real mouse and keyboard input (`click`, `double_click`, `right_click`, `check`, `uncheck`, `fill`, `select`, `press`, `scroll_to`, `open_panel`, `close`). |
| `ui.wait` | `condition` (`idle`, `element`, `toast`, `run_finished`), `timeout_s` (optional, default `30`), `role`, `name`, `within`, `gone`, `text`, `kind` | Waits until the condition holds on screen (or returns `met: false` on timeout). |
| `ui.screenshot` | `scope` (optional) | Captures a base64 PNG (`png_b64`) of the main window or a single panel or dialog. |

How control is gated while the setting is On:

- **Trusted sessions only.** All four actions require a trusted session capability channel, so
  the caller must first pass Lightfall's trust handshake.
- **Banner and Abort.** While an external agent acts (and for 10 seconds after), the main
  window shows the banner **External agent operating this window** with an **Abort** button.
  Clicking **Abort** hides the banner and refuses further `ui.act` calls for 60 seconds, or
  until you toggle the setting in Settings.
- **Your own input pauses it.** Real mouse, keyboard, or scroll-wheel input from you at the
  window refuses `ui.act` calls for 5 seconds after your input.
- **Story pause applies.** When a live story run is paused in the window, `ui.act` is also
  refused until the story is resumed.
- **Logged caller identity.** Every `ui.act` call (and every refusal) is logged with the
  caller's identity (`app_name`) from the session handshake.

```{warning}
`ui.act` sends real mouse and keyboard input to the real Lightfall window under your session
and permissions, so an external agent can do anything you can do in the window, including
moving hardware and submitting plans. Turn this setting On only while you are using it.
```

## Troubleshooting

### The assistant doesn't respond

- Check credentials in **File → Settings → Assistant** (the page has a
  connection test).
- Check network access to the Anthropic API (or your configured custom
  endpoint), and the **Logging** panel for errors.

### The assistant can't perform an action

- Device- and engine-control tools check *your* permissions — in a guest
  session the assistant cannot move motors or control the RunEngine.
- The tool's plugin may be disabled under **Assistant Tools**.

### Responses are slow

- Reset the conversation to clear accumulated history.
- Large tool results (long device lists, big scans) take time to process;
  narrower questions help.
