import subprocess
from pathlib import Path

import pytest

import agent_task_queue as aq


@pytest.fixture
def cfg_path(tmp_path):
    path = tmp_path / "seats.toml"
    path.write_text(f'''data_dir = "{tmp_path / "data"}"
[settings]
limit = 90
quiet_seconds = 20
nudge_minutes = 15
[seats.alpha]
tmux = "agents:1"
projects = ["web"]
[seats.beta]
tmux = "agents:2"
projects = ["api"]
limit_command = "echo 40%"
[seats.gamma]
tmux = "agents:3"
limit_command = "echo 95"
''')
    return path


@pytest.fixture
def store(cfg_path):
    return aq.Store(aq.load_config(cfg_path))


class Sent(list):
    def __call__(self, target, text):
        self.append((target, text))


def no_shell(seat):
    return "agent"


def run_cli(cfg_path, *args, send=None):
    return aq.main(["--config", str(cfg_path), *args], send=send or Sent())


def test_task_files_round_trip(store):
    task = aq.Task({"id": "T-0001", "title": "Dark mode", "status": "queued"}, {"Task": "Toggle in settings."})
    task.log("alpha", "started")
    again = aq.Task.parse(task.render())
    assert again.head == task.head and again.parts["Task"] == "Toggle in settings."
    assert again.parts["Log"].endswith("alpha: started")
    with pytest.raises(aq.QueueError):
        store.get("../../etc/passwd")


def test_dispatch_prefers_project_and_respects_limits(store, cfg_path, capsys):
    run_cli(cfg_path, "new", "Fix the login page", "--project", "web")
    run_cli(cfg_path, "new", "Add an endpoint", "--project", "api")
    run_cli(cfg_path, "new", "Write docs")
    sent = Sent()
    done = aq.dispatch(store, sent, probe=no_shell, at=1000.0)
    assert done == ["T-0001 -> alpha", "T-0002 -> beta"]  # gamma is at 95 %, over the limit of 90
    assert [t for t, _ in sent] == ["agents:1", "agents:2"]
    assert sent[0][1] == f"Task T-0001 is yours: read {store.path('T-0001')} and follow How to report at its end."
    assert not set("`$\"'") & set(sent[0][1])  # nothing a shell would act on
    assert "Done: taskq done T-0001" in store.path("T-0001").read_text()
    assert store.get("T-0003").status == "queued"
    run_cli(cfg_path, "done", "T-0001", "Fixed in login.html", "--as", "alpha")
    assert aq.dispatch(store, sent, probe=no_shell, at=1030.0) == ["T-0003 -> alpha"]  # done freed the seat at once
    assert "Fixed in login.html" in store.get("T-0001").parts["Result"]


def test_a_named_seat_waits_for_that_seat(store, cfg_path):
    run_cli(cfg_path, "new", "Only beta", "--seat", "beta")
    store.set_seat("beta", state="busy")
    assert aq.dispatch(store, Sent(), probe=no_shell, at=1000.0) == []
    store.set_seat("beta", state="idle")
    assert aq.dispatch(store, Sent(), probe=no_shell, at=1000.0) == ["T-0001 -> beta"]


def test_questions_free_the_seat_and_answers_requeue(store, cfg_path):
    run_cli(cfg_path, "new", "Pick a color", "--project", "web")
    aq.dispatch(store, Sent(), probe=no_shell, at=1000.0)
    run_cli(cfg_path, "ask", "T-0001", "Blue or green?", "--as", "alpha")
    assert store.get("T-0001").status == "waiting" and store.seat_state("alpha")["task"] == ""
    run_cli(cfg_path, "answer", "T-0001", "Green")
    assert store.get("T-0001").status == "queued"
    assert aq.dispatch(store, Sent(), probe=no_shell, at=1100.0) == ["T-0001 -> alpha"]  # back to the seat that asked
    assert "answer: Green" in store.get("T-0001").parts["Questions"]


def test_quiet_seats_are_nudged_once_per_interval(store, cfg_path):
    run_cli(cfg_path, "new", "Long job", "--project", "web")
    sent = Sent()
    aq.dispatch(store, sent, probe=no_shell, at=1000.0)
    assert aq.dispatch(store, sent, probe=no_shell, at=1000.0 + 10 * 60) == []
    assert aq.dispatch(store, sent, probe=no_shell, at=1000.0 + 16 * 60) == ["T-0001: nudged alpha"]
    assert aq.dispatch(store, sent, probe=no_shell, at=1000.0 + 20 * 60) == []
    store.set_seat("alpha", state="busy")
    assert aq.dispatch(store, sent, probe=no_shell, at=1000.0 + 40 * 60) == []  # working: no nudge


def test_usage_from_the_limit_command():
    seat = aq.Seat("x", "t", limit_command="echo usage 73.5% of five hours")
    assert aq.usage(seat) == 73.5
    assert aq.usage(aq.Seat("x", "t")) == 0.0
    assert aq.usage(aq.Seat("x", "t", limit_command="false")) is None  # unknown usage: no new task

    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired("x", 20)
    assert aq.usage(aq.Seat("x", "t", limit_command="anything"), slow) is None


def test_cli_list_show_and_seat_reports(store, cfg_path, capsys):
    assert run_cli(cfg_path, "new", "Something", "--goal", "tests pass") == 0
    assert run_cli(cfg_path, "seat", "alpha", "busy") == 0
    assert run_cli(cfg_path, "seat", "nobody", "busy") == 1
    run_cli(cfg_path, "list")
    run_cli(cfg_path, "show", "T-0001")
    out = capsys.readouterr().out
    assert "T-0001  queued" in out and "## Goal and acceptance\ntests pass" in out
    assert run_cli(cfg_path, "new", "x", "--seat", "nobody") == 1


def test_config_is_checked(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text('[seats."Bad Name"]\ntmux = "x"\n')
    with pytest.raises(aq.QueueError):
        aq.load_config(bad)
    with pytest.raises(aq.QueueError):
        aq.load_config(Path(tmp_path / "missing.toml"))


def test_a_plain_shell_gets_nothing_typed_in(store, cfg_path):
    run_cli(cfg_path, "new", "x", "--project", "web")
    sent = Sent()
    assert aq.dispatch(store, sent, probe=lambda seat: "bash", at=1000.0) == [
        "T-0001: alpha shows a plain shell, not an agent; not delivered",
        "T-0001: beta shows a plain shell, not an agent; not delivered"] and sent == []


def test_status_rules_and_seat_release(store, cfg_path):
    run_cli(cfg_path, "new", "First", "--project", "web")
    aq.dispatch(store, Sent(), probe=no_shell, at=1000.0)
    assert run_cli(cfg_path, "answer", "T-0001", "too early") == 1  # only a waiting task takes an answer
    run_cli(cfg_path, "ask", "T-0001", "which file?", "--as", "alpha")
    run_cli(cfg_path, "new", "Second", "--project", "web")
    aq.dispatch(store, Sent(), probe=no_shell, at=1100.0)
    assert store.seat_state("alpha")["task"] == "T-0002"
    run_cli(cfg_path, "drop", "T-0001")
    assert store.seat_state("alpha")["task"] == "T-0002"  # dropping T-0001 leaves alpha's new task alone
    assert run_cli(cfg_path, "done", "T-0001", "late") == 1  # a dropped task stays dropped


def test_bodies_and_header_values_cannot_break_the_file(store, cfg_path):
    run_cli(cfg_path, "new", "Tricky", "--project", "web\nstatus: done", "--body", "Steps:\n## Log\nnot a section")
    task = store.get("T-0001")
    assert task.status == "queued" and task.head["project"] == "web status: done"
    assert task.parts["Task"] == "Steps:\n## Log\nnot a section" and task.parts.get("Log", "") == ""
