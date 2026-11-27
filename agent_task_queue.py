#!/usr/bin/env python3
"""A task queue for several coding agents that run in tmux panes ("seats").

Tasks are Markdown files. A dispatcher, plain code without any model, hands each queued task to a free seat that is
under its usage limit, prefers the seat or project the task names, types the task into the seat's tmux pane, nudges
a seat that went quiet on its task, and frees the seat once the task is done. All state lives in files, so agents,
hooks and people can read and change it with the same commands.

    taskq new "Add a dark mode" --project web --body "The toggle goes into the settings page."
    taskq dispatch                 one round; run it from a timer or `watch`
    taskq note T-0001 "..."        progress, from the agent
    taskq ask T-0001 "..."         a question for a person; the task waits
    taskq answer T-0001 "..."      the answer; the task is handed out again
    taskq done T-0001 "..."        the result
    taskq seat alpha idle          from an agent's hooks: the seat is busy or idle"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

__version__ = "0.1.0"
SECTIONS = ("Task", "Goal and acceptance", "Log", "Questions", "Result")
OPEN = ("queued", "assigned", "working", "waiting")
STATUSES = (*OPEN, "done", "dropped")
ID = re.compile(r"T-\d{4,}")
NUMBER = re.compile(r"(\d+(?:\.\d+)?)")


class QueueError(Exception):
    """A command that cannot be carried out, with a sentence for the person or agent."""


# ---------------------------------------------------------------- configuration

@dataclass
class Seat:
    name: str
    tmux: str  # target pane, e.g. "agents:1.0"
    projects: tuple[str, ...] = ()
    limit_command: str = ""  # prints the seat's usage in percent; empty: no limit
    allow_shell: bool = False  # deliver even when the pane shows a plain shell (for scripted stand-in agents)


@dataclass
class Config:
    data: Path
    seats: dict[str, Seat]
    limit: float = 90.0  # seats at or above this usage get no new task
    quiet_seconds: float = 20.0  # after a delivery a seat counts as busy until it reports
    nudge_minutes: float = 15.0
    command: str = "taskq"  # how agents call this tool, used in the messages they receive
    tmux_socket: str = ""  # another tmux server than the default one (tmux -S)


def load_config(path: Path) -> Config:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise QueueError(f"no configuration at {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise QueueError(f"{path}: {exc}") from None
    seats = {}
    for name, s in (raw.get("seats") or {}).items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", name) or not s.get("tmux"):
            raise QueueError(f"seat {name!r}: names are lower case letters, digits, - and _; tmux is required")
        seats[name] = Seat(name, str(s["tmux"]), tuple(s.get("projects", ())), str(s.get("limit_command", "")),
                           bool(s.get("allow_shell", False)))
    settings = raw.get("settings") or {}
    data = Path(os.path.expanduser(str(raw.get("data_dir", "~/.local/share/agent-task-queue"))))
    socket = str(settings.get("tmux_socket", ""))
    return Config(data, seats, float(settings.get("limit", 90)), float(settings.get("quiet_seconds", 20)),
                  float(settings.get("nudge_minutes", 15)), str(settings.get("command", "taskq")),
                  os.path.expanduser(socket) if socket else "")


# ---------------------------------------------------------------- tasks as Markdown files

@dataclass
class Task:
    head: dict[str, str]
    parts: dict[str, str] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.head["id"]

    @property
    def status(self) -> str:
        return self.head.get("status", "queued")

    def render(self, command: str = "taskq") -> str:
        head = "\n".join(f"{k}: {one_line(v)}" for k, v in self.head.items())
        body = "\n\n".join(f"## {name}\n{escape(self.parts.get(name, '').strip())}".rstrip() for name in SECTIONS)
        how = (f"## How to report\nProgress: {command} note {self.id} \"...\"\nA question for a person: {command} ask "
               f"{self.id} \"...\"\nDone: {command} done {self.id} \"result and where it is\"")
        return f"---\n{head}\n---\n\n{body}\n\n{how}\n"

    @classmethod
    def parse(cls, text: str) -> Task:
        found = re.match(r"\A---\n(.*?)\n---\n", text, re.DOTALL)
        if not found:
            raise QueueError("task file without its header")
        head = dict(line.split(": ", 1) for line in found.group(1).splitlines() if ": " in line)
        parts, current = {}, None
        for line in text[found.end():].splitlines():
            if line.startswith("## "):
                current = line[3:] if line[3:] in SECTIONS else None  # "How to report" is written fresh each time
                if current:
                    parts[current] = ""
            elif current:
                parts[current] += (line[1:] if line.startswith("\\## ") else line) + "\n"
        return cls(head, {k: v.strip() for k, v in parts.items()})

    def log(self, who: str, text: str, part: str = "Log") -> None:
        line = f"- {now()} {one_line(who)}: {one_line(text)}"
        self.parts[part] = (self.parts.get(part, "") + "\n" + line).strip()


def one_line(value) -> str:
    return " ".join(str(value).split())


def escape(text: str) -> str:
    """A line in a section that looks like a section heading gets a backslash, so it stays text."""
    return "\n".join("\\" + line if line.startswith("## ") else line for line in text.splitlines())


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M")


class Store:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.tasks = cfg.data / "tasks"
        self.seats = cfg.data / "seats"
        self.tasks.mkdir(parents=True, exist_ok=True)
        self.seats.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def locked(self):
        """Every change runs under one lock, so dispatcher, agents and people never write over each other."""
        with open(self.cfg.data / ".lock", "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def path(self, task_id: str) -> Path:
        if not ID.fullmatch(task_id or ""):
            raise QueueError(f"{task_id!r} is not a task id like T-0001")
        return self.tasks / f"{task_id}.md"

    def get(self, task_id: str) -> Task:
        try:
            return Task.parse(self.path(task_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise QueueError(f"no task {task_id}") from None

    def put(self, task: Task) -> None:
        task.head["updated"] = now()
        tmp = self.path(task.id).with_suffix(".tmp")
        tmp.write_text(task.render(self.cfg.command), encoding="utf-8")
        os.replace(tmp, self.path(task.id))

    def all(self) -> list[Task]:
        tasks = []
        for path in sorted(self.tasks.glob("T-*.md")):
            try:
                tasks.append(Task.parse(path.read_text(encoding="utf-8")))
            except (OSError, QueueError, ValueError) as exc:  # one broken file must not stop the queue
                print(f"taskq: skipped {path.name}: {exc}", file=sys.stderr)
        return tasks

    def new_id(self) -> str:
        numbers = [int(p.stem[2:]) for p in self.tasks.glob("T-*.md") if p.stem[2:].isdigit()]
        return f"T-{max(numbers, default=0) + 1:04d}"

    def seat_state(self, name: str) -> dict:
        try:
            return json.loads((self.seats / f"{name}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def set_seat(self, name: str, **changes) -> None:
        state = self.seat_state(name) | changes
        tmp = self.seats / f"{name}.tmp"
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, self.seats / f"{name}.json")


# ---------------------------------------------------------------- choosing and delivering

def usage(seat: Seat, runner=subprocess.run) -> float | None:
    """The seat's usage in percent from its limit command (run without a shell, ~ expanded); 0 without a limit
    command, None if the command fails, so the seat gets nothing new."""
    if not seat.limit_command:
        return 0.0
    try:
        args = [os.path.expanduser(a) for a in shlex.split(seat.limit_command)]
        out = runner(args, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    found = NUMBER.search(out.stdout or "")
    return float(found.group(1)) if out.returncode == 0 and found else None


def free(store: Store, seat: Seat, at: float) -> bool:
    st = store.seat_state(seat.name)
    if st.get("state") == "busy" or st.get("task"):
        return False
    return at - float(st.get("delivered", 0)) >= store.cfg.quiet_seconds


def choose(task: Task, store: Store, usages: dict[str, float | None], at: float) -> Seat | None:
    """The requested seat if it can take the task, else a seat for the task's project, else any seat; among
    several, the one with the lowest usage. Seats over the limit, busy or with unknown usage are skipped."""
    able = [s for s in store.cfg.seats.values()
            if usages.get(s.name) is not None and usages[s.name] < store.cfg.limit and free(store, s, at)]
    wanted = task.head.get("seat", "")
    if wanted:
        return next((s for s in able if s.name == wanted), None)  # a named seat waits for exactly that seat
    project = task.head.get("project", "")
    for group in ([s for s in able if project and project in s.projects], able):
        if group:
            return min(group, key=lambda s: (usages[s.name], s.name))
    return None


def tmux_sender(socket: str = "") -> Callable[[str, str], None]:
    base = ["tmux"] + (["-S", socket] if socket else [])

    def send(target: str, text: str) -> None:
        """Type the text into the pane and press Enter, in one tmux call."""
        args = [*base, "send-keys", "-t", target, "-l", text, ";", "send-keys", "-t", target, "Enter"]
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise QueueError(f"tmux could not reach {target}: {type(exc).__name__}") from None
        if result.returncode != 0:
            raise QueueError(f"tmux could not reach {target}: {result.stderr.strip()[:200]}")

    return send


SHELLS = {"bash", "zsh", "sh", "dash", "fish", "ksh", "tcsh"}


def pane_command(target: str, socket: str = "") -> str:
    """What runs in the pane now, according to tmux; empty if tmux cannot tell."""
    args = ["tmux"] + (["-S", socket] if socket else []) + ["display-message", "-p", "-t", target,
                                                            "#{pane_current_command}"]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


tmux_send = tmux_sender()


def message(task: Task, store: Store) -> str:
    """What is typed into the agent's terminal. Only the id and the file: no title, quotes or backticks, so even a
    pane that fell back to a plain shell would only see an unknown command."""
    return f"Task {task.id} is yours: read {store.path(task.id)} and follow How to report at its end."


def dispatch(store: Store, send: Callable[[str, str], None] = tmux_send, at: float | None = None,
             runner=subprocess.run, probe: Callable[[Seat], str] | None = None) -> list[str]:
    """One round: release seats of finished tasks, hand out queued tasks, nudge quiet ones. Returns what it did."""
    at = time.time() if at is None else at
    done: list[str] = []
    usages = {s.name: usage(s, runner) for s in store.cfg.seats.values()}  # before the lock: may take a while
    probe = probe or (lambda seat: pane_command(seat.tmux, store.cfg.tmux_socket))
    with store.locked():
        tasks = {t.id: t for t in store.all()}
        for seat in store.cfg.seats.values():  # a finished, dropped or waiting task frees its seat
            held = store.seat_state(seat.name).get("task")
            if held and (held not in tasks or tasks[held].status not in ("assigned", "working")):
                store.set_seat(seat.name, task="")
                done.append(f"{seat.name} free again ({held})")
        for task in sorted((t for t in tasks.values() if t.status == "queued"), key=lambda t: t.id):
            seat = choose(task, store, usages, at)
            while seat is not None and not seat.allow_shell and probe(seat) in SHELLS:
                done.append(f"{task.id}: {seat.name} shows a plain shell, not an agent; not delivered")
                usages[seat.name] = None  # not again this round; the next seat may take the task
                seat = choose(task, store, usages, at)
            if seat is None:
                continue
            try:
                send(seat.tmux, message(task, store))
            except QueueError as exc:
                done.append(f"{task.id}: {exc}")
                continue
            task.head.update(status="assigned", seat=seat.name, nudged="")
            task.log("dispatcher", f"handed to {seat.name}")
            store.put(task)
            store.set_seat(seat.name, task=task.id, delivered=at, state="")
            done.append(f"{task.id} -> {seat.name}")
        for task in tasks.values():  # quiet too long on an open task: ask once per interval
            seat = store.cfg.seats.get(task.head.get("seat", ""))
            if task.status not in ("assigned", "working") or seat is None:
                continue
            st = store.seat_state(seat.name)
            last = max(float(st.get("delivered", 0)), float(st.get("changed", 0)), float(task.head.get("nudged") or 0))
            if st.get("state") != "busy" and at - last >= store.cfg.nudge_minutes * 60:
                try:
                    send(seat.tmux, f"Task {task.id} is still open. Continue, or write what blocks you with "
                                    f"`{store.cfg.command} ask {task.id} \"...\"`.")
                except QueueError:
                    continue
                task.head["nudged"] = str(at)
                store.put(task)
                done.append(f"{task.id}: nudged {seat.name}")
    return done


# ---------------------------------------------------------------- commands

ALLOWED = {  # which commands may change a task in which status
    "note": ("assigned", "working"), "ask": ("assigned", "working"), "done": ("queued", "assigned", "working"),
    "answer": ("waiting",), "drop": OPEN,
}


def change(store: Store, task_id: str, who: str, action: str, *, status: str | None = None, part: str = "Log",
           text: str = "", release: bool = False) -> Task:
    """Apply one command to a task under the lock; refused if the task's status does not allow it."""
    with store.locked():
        task = store.get(task_id)
        if task.status not in ALLOWED[action]:
            raise QueueError(f"{task.id} is {task.status}; {action} is not possible now")
        if text:
            task.log(who, text, part)
        if action == "note" and task.status == "assigned":
            task.head["status"] = "working"
        if status:
            task.head["status"] = status
        store.put(task)
        seat = task.head.get("seat", "")
        if seat in store.cfg.seats:
            holds = store.seat_state(seat).get("task") == task.id
            store.set_seat(seat, changed=time.time(), **({"task": ""} if release and holds else {}))
    return task


def main(argv: list[str] | None = None, send: Callable[[str, str], None] | None = None) -> int:
    default = os.environ.get("TASKQ_CONFIG") or os.path.expanduser("~/.config/agent-task-queue/seats.toml")
    parser = argparse.ArgumentParser(prog="taskq", description="A task queue for coding agents in tmux.")
    parser.add_argument("--config", type=Path, default=Path(default))
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("new", help="queue a task")
    p.add_argument("title")
    p.add_argument("--body", default="", help="the task in full; '-' reads it from stdin")
    p.add_argument("--project", default="")
    p.add_argument("--seat", default="", help="only this seat may take it")
    p.add_argument("--goal", default="", help="what counts as done")
    p = sub.add_parser("list", help="open tasks (--all: every task)")
    p.add_argument("--all", action="store_true")
    for name, helptext in (("show", "print a task"), ("drop", "give up a task")):
        sub.add_parser(name, help=helptext).add_argument("id")
    for name, helptext in (("note", "add progress"), ("ask", "ask a person; the task waits"),
                           ("answer", "answer the question; the task is handed out again"),
                           ("done", "record the result")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("id")
        p.add_argument("text")
        p.add_argument("--as", dest="who", default=os.environ.get("TASKQ_SEAT", "agent"))
    p = sub.add_parser("dispatch", help="one round of handing out, nudging and releasing")
    p = sub.add_parser("seat", help="report a seat as busy or idle (for hooks)")
    p.add_argument("name")
    p.add_argument("state", choices=("busy", "idle"))
    sub.add_parser("seats", help="the seats and what they hold")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
        store = Store(cfg)
        if args.command == "new":
            body = sys.stdin.read() if args.body == "-" else args.body
            if args.seat and args.seat not in cfg.seats:
                raise QueueError(f"no seat {args.seat!r} in {args.config}")
            with store.locked():
                task = Task({"id": store.new_id(), "title": one_line(args.title), "project": one_line(args.project),
                             "seat": one_line(args.seat), "status": "queued", "created": now()},
                            {"Task": body, "Goal and acceptance": args.goal})
                store.put(task)
            print(task.id)
        elif args.command == "list":
            for t in store.all():
                if args.all or t.status in OPEN:
                    print(f"{t.id}  {t.status:9s} {t.head.get('seat') or '-':10s} {t.head.get('project') or '-':10s} "
                          f"{t.head.get('title', '')}")
        elif args.command == "show":
            print(store.get(args.id).render(cfg.command), end="")
        elif args.command == "drop":
            change(store, args.id, "person", "drop", status="dropped", text="dropped", release=True)
        elif args.command == "note":
            change(store, args.id, args.who, "note", text=args.text)
        elif args.command == "ask":
            change(store, args.id, args.who, "ask", status="waiting", part="Questions", text=args.text, release=True)
        elif args.command == "answer":
            task = change(store, args.id, "person", "answer", status="queued", part="Questions",
                          text="answer: " + args.text)
            print(f"{task.id} goes back into the queue")
        elif args.command == "done":
            change(store, args.id, args.who, "done", status="done", part="Result", text=args.text, release=True)
        elif args.command == "dispatch":
            for line in dispatch(store, send or tmux_sender(cfg.tmux_socket)):
                print(line)
        elif args.command == "seat":
            if args.name not in cfg.seats:
                raise QueueError(f"no seat {args.name!r} in {args.config}")
            with store.locked():
                store.set_seat(args.name, state=args.state, changed=time.time())
        elif args.command == "seats":
            for seat in cfg.seats.values():
                st = store.seat_state(seat.name)
                print(f"{seat.name:10s} {st.get('state') or '-':5s} {st.get('task') or '-':8s} usage "
                      f"{usage(seat)} {seat.tmux}")
    except QueueError as exc:
        print(f"taskq: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
