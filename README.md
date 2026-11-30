# agent-task-queue

A task queue for several coding agents that run side by side in tmux. You write tasks; a dispatcher hands each one
to a free agent that is under its usage limit, types the task into that agent's terminal, reminds an agent that
went quiet, and frees the agent when the task is done. The dispatcher is plain code, no model involved, and all
state lives in Markdown and JSON files that people and agents read and change with the same commands.

Python 3.11 or newer, no dependencies besides tmux.

```sh
pipx install git+https://github.com/ulliiiiiiiii/agent-task-queue
# first copy seats.example.toml to ~/.config/agent-task-queue/seats.toml and set your tmux panes in it
taskq new "Add a dark mode" --project web --body "The toggle goes into the settings page." --goal "tests pass"
taskq dispatch        # one round; run it every few seconds from a timer or `watch -n 5 taskq dispatch`
taskq list            # open tasks with their status and seat
```

The agent in seat `alpha` then gets this typed into its terminal:

```text
Task T-0001 is yours: read ~/.local/share/agent-task-queue/tasks/T-0001.md and follow How to report at its end.
```

The typed line holds only the id and the file: no title, quotes or backticks. If an agent has exited and its pane
shows a plain shell, the dispatcher notices (tmux reports what runs in the pane) and does not type anything there.
The task file ends with the commands for reporting back:

```text
## How to report
Progress: taskq note T-0001 "..."
A question for a person: taskq ask T-0001 "..."
Done: taskq done T-0001 "result and where it is"
```

## Tasks

A task is a Markdown file with a header and five sections: Task, Goal and acceptance, Log, Questions, Result.

| Status | Meaning |
|---|---|
| `queued` | waiting for a seat |
| `assigned` | typed into a seat's terminal |
| `working` | the agent wrote its first note |
| `waiting` | the agent asked a question (`taskq ask`); the seat is free for other work |
| `done`, `dropped` | finished; the seat is free |

`taskq answer T-0001 "..."` puts the answer under Questions and queues the task again for the seat that asked.
Commands only apply where they make sense: a done or dropped task stays that way, and only a waiting task takes an
answer. A line in a task that looks like a section heading is kept as text.

## Seats and how a task finds one

Seats are configured in `seats.toml` ([example](seats.example.toml)). A seat can take a task when it is not
holding one, has not reported itself busy, and its usage is below the limit. Then:

1. a task that names a seat (`--seat`) waits for exactly that seat;
2. otherwise a seat that lists the task's project gets it;
3. otherwise any seat that can take a task;
4. among several, the one with the lowest usage.

**Usage limits.** Each seat can have a `limit_command` that prints its current usage in percent, for example from
the agent's status line or a counter you keep. It runs without a shell, with `~` expanded. A seat at or above
`limit` (default 90) gets nothing new. If the command fails, the seat is skipped for that round rather than
overloaded.

**Busy and idle.** Agents usually have hooks that run when they start and finish working. Let them call
`taskq seat alpha busy` and `taskq seat alpha idle`. Right after a delivery a seat counts as busy for
`quiet_seconds` either way.

**Nudges.** A seat that is idle while holding an open task, and has not been heard from for `nudge_minutes`, gets
a reminder once per interval: continue, or write what blocks you.

## Tried with

A real tmux server with four seats running stand-in agents (small shell loops that read what is typed and answer
with the commands above; `allow_shell = true` lets the dispatcher type into them): both project tasks went to their project seats and came back done with their notes; the seat at
95 % usage got nothing and the task bound to it waited; a task with no free project seat went to the idle seat, as
rule 3 says; and the seat that never answered got its reminder every interval.

## Development

```sh
pip install -e ".[dev]"
pytest
ruff check .
```

## License

MIT
