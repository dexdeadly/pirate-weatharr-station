"""The cross-process start lock must never block in flock() (gevent deadlock)."""
import fcntl
import subprocess
import sys
import threading
import time


def test_start_guard_never_blocks_in_flock(plugin_env, monkeypatch):
    p = plugin_env.make({})
    calls = []
    real_flock = fcntl.flock

    def spy(fd, op):
        calls.append(op)
        return real_flock(fd, op)

    monkeypatch.setattr(plugin_env.module.fcntl, "flock", spy)
    with p._start_guard():
        pass
    acquires = [op for op in calls if op & fcntl.LOCK_EX]
    assert acquires and all(op & fcntl.LOCK_NB for op in acquires)


def test_start_guard_waits_for_another_holder(plugin_env, monkeypatch):
    monkeypatch.setattr(plugin_env.module, "_START_LOCK_POLL_SEC", 0.01)
    p = plugin_env.make({})
    entered = threading.Event()

    with open(p._start_lock_path, "a+b") as other:
        fcntl.flock(other.fileno(), fcntl.LOCK_EX)

        def worker():
            with p._start_guard():
                entered.set()

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        time.sleep(0.1)
        assert not entered.is_set()
        fcntl.flock(other.fileno(), fcntl.LOCK_UN)

    t.join(timeout=5)
    assert entered.is_set()


def test_dispatcharr_stop_gives_up_quickly_on_a_busy_lock(plugin_env, monkeypatch):
    """Dispatcharr holds its own reload lock while calling stop()."""
    monkeypatch.setattr(plugin_env.module, "_HOST_LOCK_TIMEOUT_SEC", 0.3)
    p = plugin_env.make({})
    with open(p._start_lock_path, "a+b") as other:
        fcntl.flock(other.fileno(), fcntl.LOCK_EX)
        t = time.monotonic()
        assert p.stop({"settings": {}, "reason": "reload"})["status"] == "error"
        assert time.monotonic() - t < 2


def test_status_does_not_wait_for_the_lock(plugin_env):
    p = plugin_env.make({})
    with open(p._start_lock_path, "a+b") as other:
        fcntl.flock(other.fileno(), fcntl.LOCK_EX)
        t = time.monotonic()
        assert p.run("status", {}, {"settings": {}})["status"] == "stopped"
        assert time.monotonic() - t < 2


def test_exited_but_unreaped_renderer_is_not_running(plugin_env):
    """A renderer launched by another Dispatcharr process stays a zombie."""
    p = plugin_env.make({})
    parent = subprocess.Popen(
        [sys.executable, "-c",
         "import subprocess,time;print(subprocess.Popen(['sleep','60'],"
         "start_new_session=True).pid,flush=True);time.sleep(60)"],
        stdout=subprocess.PIPE, text=True)
    try:
        pid = int(parent.stdout.readline())
        assert p._is_process_running(pid)
        t = time.monotonic()
        assert p._terminate_process(pid, None)
        assert time.monotonic() - t < 3
        assert p._is_zombie(pid) and not p._is_process_running(pid)
    finally:
        parent.kill()
        parent.wait()


def test_leader_host_starts_nothing_from_the_constructor(plugin_env, monkeypatch):
    m = plugin_env.module
    monkeypatch.setattr(m, "_AUTOSTART_SCHEDULED", False)
    monkeypatch.setattr(m, "_host_has_leader_election", lambda: True)
    before = threading.active_count()
    p = plugin_env.make({})
    assert threading.active_count() == before and not p._start_lock_path.exists()
    started = []
    p.on_leader_acquired({"start_service": lambda fn, name=None: started.append(name)})
    assert started == ["autostart"]
