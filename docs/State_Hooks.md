---
maintainer: AI
author: DawsonLin
workspace: .
ProjectFolder: .
ProjectRootFolder: .
ProjectCode: TOPSAILAI_WEIXIN
programming_language: python
---

# State-change reaction scripts

A reaction script is what happens after the resident cluster state watcher
reports a transition. The watcher decides *when*; a script decides *what*. The
binding is a directory name, so adding a reaction is a new file and never a code
change.

## Layout

```text
<hooks_dir>/<previous>_to_<state>/<script>
```

`<hooks_dir>` is `TOPSAILAI_WEIXIN_WATCHER_HOOKS_DIR`, defaulting to
`<state>/state_hooks`. The default sits beside the other listener state rather
than inside the installed package, because a deb install replaces the package
tree and a reaction must survive that.

A transition name is `<previous>_to_<state>` with the same spelling the
`TOPSAILAI_WEIXIN_WATCHER_TRANSITIONS` value uses, for example
`running_to_waiting_input`. The separator is `_to_` rather than `->` because the
same name is also a directory name.

## Adding a reaction

1. Create the transition directory under the hooks root.
2. Put a script in it. An executable file runs directly, so the script may be
   written in any language. A `.py` file without the executable bit runs through
   the listener's interpreter.
3. Read the transition from the environment variables below.
4. Restart nothing: the next reported transition discovers the directory.

A file whose name starts with `.` or `_` is skipped, so one script can be
disabled without deleting it. Scripts run in name order, at most eight per
transition.

## Environment

The child environment is a whitelist, not a copy of the listener's environment.
It carries the process basics (`PATH`, `HOME`, `LANG`, `LC_ALL`, `TZ`, `TMPDIR`)
and the listener paths a reaction needs to reach the bridge socket or the state
directory. The bot credential path is deliberately absent: a reaction has no
reason to read it.

| Variable | Meaning |
| --- | --- |
| `TOPSAILAI_WEIXIN_HOOK_PREVIOUS_STATE` | State observed before, or empty when the session was first observed in the target state |
| `TOPSAILAI_WEIXIN_HOOK_STATE` | State observed now |
| `TOPSAILAI_WEIXIN_HOOK_SESSION_ID` | Provider session id of the session that changed |
| `TOPSAILAI_WEIXIN_HOOK_SESSION_NAME` | Display name of that session |
| `TOPSAILAI_WEIXIN_HOOK_ENDPOINT` | Endpoint id the session belongs to |
| `TOPSAILAI_WEIXIN_HOOK_WORKSPACE` | Workspace path of that session |
| `TOPSAILAI_WEIXIN_HOOK_OBSERVED_AT_MS` | Observation time of the listing row, epoch milliseconds |
| `TOPSAILAI_WEIXIN_HOOK_REPORT` | The report text the manager receives |

## Bounds and failure isolation

- Each script runs in its own process group with a timeout
  (`TOPSAILAI_WEIXIN_WATCHER_HOOK_TIMEOUT_S`, default 10 s, clamped to 1–300).
  On timeout the whole group is killed, so a helper the script spawned cannot
  outlive the bound.
- One dispatch draws from one budget
  (`TOPSAILAI_WEIXIN_WATCHER_HOOK_BUDGET_S`, default 30 s). A script that spends
  the budget leaves nothing for the next one.
- A script that exits non-zero, times out, or cannot start is logged and never
  stops the next script.
- A reaction failure never changes the report outcome: the manager report is
  delivered whether or not a script succeeded.
- A script's output is a diagnostic, not a channel. It is captured up to 2000
  characters and written to the listener log.

## The switch

`TOPSAILAI_WEIXIN_WATCHER_HOOKS_ENABLED` (default `1`) turns the reactions off
without stopping the watcher: the manager report still arrives and no script
runs. `TOPSAILAI_WEIXIN_WATCHER_ENABLED` (default `1`) turns the watcher itself
off, so no poll happens and no report is delivered.

## Example

```sh
#!/bin/sh
# <hooks_dir>/running_to_waiting_input/notify-operator.sh
printf 'session %s is %s\n' \
  "$TOPSAILAI_WEIXIN_HOOK_SESSION_ID" \
  "$TOPSAILAI_WEIXIN_HOOK_STATE"
```
