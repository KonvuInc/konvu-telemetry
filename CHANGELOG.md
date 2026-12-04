# Changelog

## 1.1.0 - 2026-12-04

- Keep counting out-of-plan spend through a failed limits check when the used-up window could
  not have reset during it; the total used to drop that spend and stay hidden until the plan reset.
- Refresh model prices from LiteLLM's latest snapshot (adds Claude Fable 5.2, Haiku 5.5,
  Mythos 5.2, GPT-6.1 Sol and Terra, among others), price Haiku 5.5 prompts over 100k tokens at
  their higher rates, and let the weekly pricing job move to LiteLLM's newest commit by itself.
- Price Codex Fast at Codex's own multipliers (2.5x for GPT-6 and 6.1, 2x for 6.2), bill Codex
  cache writes as plain input, add GPT-6.1 and 6.2 credit rates, and never price Codex's free
  auto-review worker.
- Retry a failed limits check after about 10 seconds instead of 30 when it never reached the
  provider, and for Codex.
- Keep the test suite out of the real `~/.konvu/telemetry`: running it on a Mac used to mark a
  live out-of-plan total as uncertain.

## 1.0.7 - 2026-12-04

- Retry a failed limits check sooner: in about 30 seconds when the check never reached
  Anthropic (no network, keychain not readable yet) and for Codex, doubling from there, with
  jitter. Checks that Anthropic answered keep the two-minute floor.
- Keep the last Claude and Codex limits through two missed credential reads, as for sign-in
  failures, instead of clearing them on the first one.
- Keep limits marked as last known after a restart when the last check had failed, instead of
  showing them as current until the next check.

## 1.0.6 - 2026-12-03

- Keep a running local estimate of what Claude and Codex cost since each one ran past its
  plan, in `out-of-plan-spend.json`, so Agent Lanes can show it while you are paying. The
  total survives ended sessions and resets when your included usage comes back.
- Correct those estimates: count Codex reasoning tokens once, include paid context-analysis
  runs, add GPT-6.2 Sol and Astra rates, and hide a total that cannot be worked out reliably
  instead of showing a wrong one.

## 1.0.5 - 2026-10-27

- Show the colored Codex CLI usage box when the Codex TUI runs its sessions through the
  shared local app-server daemon. The daemon has no terminal, so the box fell back to
  plain text; it now checks the Codex TUIs open on the machine and stays plain if any
  of them predates 0.162.0.

## 1.0.4 - 2026-10-27

- Start the Codex app-server and the Codex context rater with plugins off, so the
  two-minute limit poll no longer clones every plugin marketplace into `~/.codex/.tmp`.
  Codex before 0.164 left each clone behind when the poll stopped the server, which filled
  tens of gigabytes. Limits are unchanged; existing leftovers are not removed.
- Shorten every session link in the status line, the Codex box and the desktop boxes to a
  local link like `http://127.0.0.1:7824/s/146mw93`, which the dashboard redirects to
  the session. Nothing leaves your machine.
- Show the Codex CLI usage box as the same colored meters as the Claude Code status line,
  framed by the usage box border, when the Codex TUI running in your terminal is 0.162.0
  or later. Older Codex releases, `codex exec`, the desktop app and editor extensions keep
  the text box unchanged.
- End the Claude Code status line with a "View session in dashboard" link that opens the
  dashboard on that session. The colored Codex CLI box writes the same URL on its own row,
  pointing at the session's /compact steps when compacting is suggested.
- Stop labelling the status line "Last known: included · retrying" while a limit refresh
  is failing; it shows the last limits it has.
- Send each recurring anonymous event at most once per day for each value: dashboard opens no
  longer count every page reload, and the active-day event now means the collector
  produced visible data that day.
- Add a few anonymous events to see what helps: a failed setup and its stage,
  copying a compact prompt, opening the session inspector, allowing notifications
  and saving settings.
- Running setup with `DO_NOT_TRACK` or `CI` set now turns product analytics off,
  and the installer and service tests can no longer reach PostHog.

## 1.0.3 - 2026-10-07

- Turn context drift analysis on by default for sessions within your plan, including
  existing installs that never answered. An earlier explicit no is kept, and
  analysis beyond the plan stays off until you allow it.
- Refresh the README media link.

## 1.0.2 - 2026-10-07

- Keep Codex session context and AI ratings stable while subagents run by reading
  the main thread's context instead of a subagent's.

## 1.0.1 - 2026-10-07

- Review each live session after 10 new prompts, with up to four sessions
  analyzed in parallel. This keeps context analysis current during busy sessions.

## 1.0.0 - 2026-10-07

- Add opt-in context drift analysis: a small model, run through your own Claude or
  Codex login, rates which parts of an active session's context are still needed. The
  session inspector shows the split and the Claude status line suggests a `/compact`
  once enough context is finished or replaced.
- Add `konvu-telemetry context-analysis on|off|status` with `--allow-paid` and
  `--plan-only`, a setup question and `setup --context-analysis on|off`, and matching
  dashboard settings. Analysis is capped per session and overall per hour, keeps a 90%
  plan reserve, and backs off after failures.

## 0.3.9 - 2026-10-05

- Keep Codex CLI usage boxes visible when spawned sessions inherit Claude Desktop
  metadata.
- Make Claude Desktop and Codex Desktop usage boxes obey the selected cadence,
  including explicit suppression when a box should not appear.
- Stabilize usage-jump windows against small provider reset timestamp changes.

## 0.3.8 - 2026-10-02

- Add a local context map for active Claude and Codex sessions, including model
  changes and compaction epochs, without storing raw transcript content.
- Show subagent context share while usage is included and API-equivalent spend
  while the provider is billing.
- Count paid session and subagent spend only after the locally observed plan-exit
  cutoff, so earlier included usage is never presented as paid.
- Show the active reset countdown and context usage while paying, remove exhausted
  plan-limit meters, and keep the Codex credits meter visible.

## 0.3.7 - 2026-09-30

- Make `konvu-telemetry once` work while the collector service is running: it now
  waits for the service's current write to finish instead of exiting.
- Rerunning setup recreates a deleted Claude status line wrapper from its saved
  state, and falls back to the plain Konvu status line when that state is gone,
  so settings never point at a missing script.
- Fail the release workflow, instead of silently skipping the release, when a
  pushed tag is not protected by a ruleset.
- Divide each quota rise between sessions by the tokens they spent rather than by
  what those tokens cost, because a token consumes about the same share of a limit
  whichever model spent it while model prices differ severalfold.
- Credit a rise that no running session recorded work for to the sessions the window
  already credits, instead of discarding it.
- Stop adding an estimate for work done since the provider last reported, which
  inflated a session's share beyond the points actually reported.
- Project the next ten prompts from the quota the session burned over its previous
  ten, replacing a projected spend converted through a learned rate.

## 0.3.6 - 2026-09-29

- Add `konvu-telemetry --version`, and report the installed version plus the running
  collector's version from `konvu-telemetry status`.

## 0.3.5 - 2026-09-28

- Restart the collector automatically after a Homebrew upgrade so the new version
  takes effect without running setup again.
- Use sentence case across CLI and desktop usage displays.

## 0.3.4 - 2026-09-28

- Let people choose the usage-box cadence with an arrow-key picker, and persist the
  default cadence during first-time setup without overwriting an existing choice.

## 0.3.3 - 2026-09-28

- Let people choose how often the usage box appears, from `konvu-telemetry cadence`
  or the dashboard's settings panel: after every prompt, after every tool call (the
  default, matching previous behaviour), only when the binding limit moves, never, or
  a custom rule. The choice lives in `~/.konvu/telemetry/preferences.json` and a
  custom rule in `~/.konvu/telemetry/custom_rule.py`, both outside the package so
  upgrades cannot reset them.

## 0.3.2 - 2026-09-25

- Improve subscription quota forecast display.

## 0.3.1 - 2026-09-24

- Ship the quota-aware usage dashboard and accounting.

## 0.3.0 - 2026-09-24

- Fetch Claude and Codex account limits every two minutes using provider-owned local logins without retaining credentials. Codex executable discovery now accepts only validated standard install locations rather than trusting `PATH`.
- Render the Claude Code CLI status line from the same code as the three boxed surfaces, so a change to what is displayed lands everywhere at once. The Codex CLI box is byte-for-byte unchanged. The status line now says `50% context` rather than `50% session context`, and when Claude has not yet reported a context percentage it shows the session's token count instead of `waiting for first response session context`.
- End every usage summary with a dashboard line. The Claude Code CLI status line, both desktop boxes, and the Codex CLI box link `http://127.0.0.1:7824/` while the collector is healthy, and otherwise tell you to run `konvu-telemetry setup` to start it. Hooks decide this from the collector's existing health record; they never open a connection.
- Show usage in Claude Desktop and Codex Desktop, which collapse hook system messages into a hidden notice. Setup registers a `UserPromptSubmit` hook per provider that injects the usage box as context, and the reply ends with it.
- Each client now reports usage in exactly one place: the Claude Code CLI in its status line, Claude Desktop in the appended box, the Codex CLI in its Stop hook box, and Codex Desktop in the appended box.
- Stop reporting Claude usage from a Stop hook. Setup removes the Claude `Stop` entry earlier versions installed, leaving any hooks you added yourself untouched, and the `claude-hook` command stays accepted but silent for settings written by older versions.
- Suppress the Codex Stop hook on Codex Desktop so a turn is not reported twice. Codex CLI output is unchanged.
- Show a usage box when, and only when, the last prompt used a tool, on every surface. The previous rule — $10 of spend, five prompts, and a meaningful change since the last box — is gone, along with the rate-limit state it needed. `~/.konvu/telemetry/codex-display-state.json` is no longer written or read and can be deleted.
- Keep showing usage from a session file the collector has not refreshed recently, instead of going silent five minutes after the last recorded activity.

## 0.2.4 - 2026-09-22

- Synchronize manual and scheduled dashboard refreshes.
- Keep Codex guardian reviews attached to their parent sessions.
- Add opt-in anonymous product telemetry.

## 0.2.3 - 2026-09-22

- Improve dashboard refresh and alert controls.
- Restore Codex compaction markers.
- Correct dashboard median comparisons.

## 0.2.2 - 2026-09-21

- Keep Codex quota usage visible alongside session context when quota data is available.
- Preserve monotonic dashboard medians across successive snapshots.
- Remove the redundant hook snapshot refresh fallback.

## 0.2.1 - 2026-09-21

- Alert on a session whenever its next-ten-prompt forecast exceeds $4, instead of also requiring cost to reach 3× the provider median. Sessions with no baseline, which could never alert before, now alert.
- Only alert on sessions active within the last twenty minutes, matching the dashboard's live window.
- Repeat a session alert after five minutes instead of ten, and only while the forecast has not come down since the last alert. Quota alerts keep their ten-minute cadence.

## 0.1.0 - 2026-09-20

- Initial local-first Claude Code and Codex usage monitoring release.
