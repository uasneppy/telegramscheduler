"""docker_entrypoint.py: fix DATA_DIR's owner, drop root, exec the bot.

No test needs root: chown and the uid/gid switches are recorded, and "root" is a
patched geteuid(). The files walked are real.
"""

import os
import pwd
from types import SimpleNamespace

import pytest

import docker_entrypoint as entry

APP = SimpleNamespace(pw_uid=1000, pw_gid=1000, pw_dir="/home/app", pw_name="app")


class Exec(Exception):
    """Raised by the patched execvp so a test sees what would have run."""


@pytest.fixture
def chowns(monkeypatch):
    calls = []
    monkeypatch.setattr(entry.os, "lchown", lambda path, uid, gid: calls.append((path, uid, gid)))
    return calls


@pytest.fixture
def tree(tmp_path):
    """DATA_DIR as an old deployment left it: database, WAL files, uploads, thumbs."""
    data = tmp_path / "data"
    (data / "uploads" / "2026-12" / "16" / "42" / "photo").mkdir(parents=True)
    (data / "thumbs").mkdir()
    for name in ("bot_data.db", "bot_data.db-wal", "bot_data.db-shm"):
        (data / name).write_bytes(b"x")
    (data / "uploads" / "2026-12" / "16" / "42" / "photo" / "a.jpg").write_bytes(b"x")
    return data


def _all_entries(root):
    found = {str(root)}
    for dirpath, dirs, files in os.walk(root):
        found.update(os.path.join(dirpath, n) for n in dirs + files)
    return found


# --- fix_ownership ---------------------------------------------------------------------------


def test_everything_another_user_owns_is_given_to_the_bot_user(tree, chowns):
    other_uid = os.getuid() + 1  # every entry is owned by someone else
    changed = entry.fix_ownership(str(tree), other_uid, 4321)
    assert {c[0] for c in chowns} == _all_entries(tree)
    assert all(c[1:] == (other_uid, 4321) for c in chowns)
    assert changed == len(chowns) == 11  # data, 3 db files, thumbs, 5 upload dirs, a.jpg


def test_nothing_is_changed_when_the_owner_is_already_right(tree, chowns):
    assert entry.fix_ownership(str(tree), os.getuid(), os.getgid()) == 0
    assert chowns == []


def test_only_the_entries_with_another_owner_are_changed(tree, chowns, monkeypatch):
    real_lstat = os.lstat
    root_owned = {str(tree), str(tree / "bot_data.db-wal")}

    def lstat(path):
        st = real_lstat(path)
        uid = 0 if str(path) in root_owned else 1000
        return SimpleNamespace(st_uid=uid, st_gid=st.st_gid, st_mode=st.st_mode)

    monkeypatch.setattr(entry.os, "lstat", lstat)
    assert entry.fix_ownership(str(tree), 1000, 1000) == 2
    assert {c[0] for c in chowns} == root_owned


def test_symlinks_are_changed_themselves_and_never_followed(tmp_path, chowns):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_bytes(b"x")
    data = tmp_path / "data"
    data.mkdir()
    os.symlink(outside, data / "link_to_dir")
    os.symlink(outside / "secret", data / "link_to_file")

    entry.fix_ownership(str(data), os.getuid() + 1, 1)

    changed = {c[0] for c in chowns}
    assert changed == {str(data), str(data / "link_to_dir"), str(data / "link_to_file")}


def test_a_chown_the_file_system_refuses_is_raised(tree, monkeypatch):
    def refuse(*args):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(entry.os, "lchown", refuse)
    with pytest.raises(PermissionError):
        entry.fix_ownership(str(tree), os.getuid() + 1, 1)


# --- drop_privileges -------------------------------------------------------------------------


class FakeIds:
    """Process ids as root sees them; setuid(0) fails once root is dropped."""

    def __init__(self, monkeypatch, regain_root=False, stuck=False):
        self.calls = []
        self.uid = self.gid = 0
        self.regain_root = regain_root
        self.stuck = stuck
        for name in ("setgroups", "setgid", "setuid", "getuid", "geteuid", "getgid", "getegid"):
            monkeypatch.setattr(entry.os, name, getattr(self, name))

    def setgroups(self, groups):
        self.calls.append(("setgroups", list(groups)))

    def setgid(self, gid):
        self.calls.append(("setgid", gid))
        if not self.stuck:
            self.gid = gid

    def setuid(self, uid):
        self.calls.append(("setuid", uid))
        if uid == 0 and self.uid != 0 and not self.regain_root:
            raise PermissionError(1, "Operation not permitted")
        if not self.stuck:
            self.uid = uid

    def getuid(self):
        return self.uid

    geteuid = getuid

    def getgid(self):
        return self.gid

    getegid = getgid


def test_drop_switches_groups_then_group_then_user(monkeypatch):
    ids = FakeIds(monkeypatch)
    monkeypatch.setenv("HOME", "/root")
    entry.drop_privileges(1000, 1000, "/home/app")
    assert ids.calls == [("setgroups", [1000]), ("setgid", 1000), ("setuid", 1000), ("setuid", 0)]
    assert (ids.uid, ids.gid) == (1000, 1000)
    assert os.environ["HOME"] == "/home/app"
    assert os.environ["USER"] == "app"


def test_drop_refuses_to_start_when_root_can_be_regained(monkeypatch):
    FakeIds(monkeypatch, regain_root=True)
    with pytest.raises(SystemExit) as raised:
        entry.drop_privileges(1000, 1000)
    assert raised.value.code == 1


def test_drop_refuses_to_start_when_the_switch_did_not_happen(monkeypatch):
    FakeIds(monkeypatch, stuck=True)
    with pytest.raises(SystemExit):
        entry.drop_privileges(1000, 1000)


# --- main: the whole start-up ---------------------------------------------------------------


@pytest.fixture
def execs(monkeypatch):
    ran = []

    def execvp(file, args):
        ran.append(list(args))
        raise Exec()
    monkeypatch.setattr(entry.os, "execvp", execvp)
    return ran


def _start(argv=()):
    with pytest.raises(Exec):
        entry.main(list(argv))


def test_as_root_it_fixes_data_drops_root_and_runs_the_bot(tree, chowns, execs, monkeypatch):
    ids = FakeIds(monkeypatch)
    monkeypatch.setattr(entry.pwd, "getpwnam", lambda name: APP)
    monkeypatch.setenv("DATA_DIR", str(tree))
    monkeypatch.setattr(entry, "fix_ownership", lambda path, uid, gid: chowns.append((path, uid, gid)) or 3)

    _start()

    assert chowns == [(os.path.realpath(str(tree)), 1000, 1000)]
    assert ("setuid", 1000) in ids.calls
    assert ids.uid == 1000  # dropped before the bot runs
    assert execs == [["python", "main.py"]]


def test_the_command_given_is_run(tree, execs, monkeypatch):
    FakeIds(monkeypatch)
    monkeypatch.setattr(entry.pwd, "getpwnam", lambda name: APP)
    monkeypatch.setattr(entry, "fix_ownership", lambda *a: 0)
    monkeypatch.setenv("DATA_DIR", str(tree))
    _start(["python", "-c", "print(1)"])
    assert execs == [["python", "-c", "print(1)"]]


def test_a_missing_data_dir_is_created_as_root(tmp_path, execs, monkeypatch, chowns):
    FakeIds(monkeypatch)
    monkeypatch.setattr(entry.pwd, "getpwnam", lambda name: APP)
    data = tmp_path / "fresh"
    monkeypatch.setenv("DATA_DIR", str(data))
    _start()
    assert data.is_dir()
    assert chowns == [(str(data), 1000, 1000)]


def test_when_the_owner_cannot_be_changed_the_bot_runs_as_root(tree, execs, monkeypatch, capsys):
    ids = FakeIds(monkeypatch)
    monkeypatch.setattr(entry.pwd, "getpwnam", lambda name: APP)
    monkeypatch.setenv("DATA_DIR", str(tree))

    def refuse(*args):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(entry, "fix_ownership", refuse)

    _start()

    assert ids.uid == 0
    assert not any(c[0] == "setuid" for c in ids.calls)
    assert execs == [["python", "main.py"]]
    assert "running as root" in capsys.readouterr().err


def test_without_the_app_user_the_bot_runs_as_root(tree, execs, monkeypatch, chowns):
    ids = FakeIds(monkeypatch)

    def no_user(name):
        raise KeyError(name)
    monkeypatch.setattr(entry.pwd, "getpwnam", no_user)
    monkeypatch.setenv("DATA_DIR", str(tree))
    _start()
    assert chowns == [] and ids.calls == []
    assert execs == [["python", "main.py"]]


def test_started_as_the_bot_user_it_changes_nothing(tree, execs, monkeypatch, chowns, capsys):
    monkeypatch.setattr(entry.os, "geteuid", lambda: 1000)
    for name in ("setgroups", "setgid", "setuid"):
        monkeypatch.setattr(entry.os, name, lambda *a, _n=name: pytest.fail(f"{_n} called"))
    monkeypatch.setattr(entry.os, "access", lambda path, mode: True)
    monkeypatch.setenv("DATA_DIR", str(tree))
    _start()
    assert chowns == []
    assert execs == [["python", "main.py"]]
    assert capsys.readouterr().err == ""


def test_started_as_a_user_who_cannot_write_data_it_says_how_to_fix_it(tree, execs, monkeypatch, capsys):
    monkeypatch.setattr(entry.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(entry.os, "access", lambda path, mode: False)
    monkeypatch.setenv("DATA_DIR", str(tree))
    _start()
    err = capsys.readouterr().err
    assert "not writable" in err and "chown" in err
    assert execs == [["python", "main.py"]]


def test_a_command_that_cannot_run_exits_127(monkeypatch, tmp_path):
    monkeypatch.setattr(entry.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(entry.os, "access", lambda path, mode: True)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))

    def missing(file, args):
        raise FileNotFoundError(2, "No such file or directory")
    monkeypatch.setattr(entry.os, "execvp", missing)
    assert entry.main(["no-such-program"]) == 127


def test_the_real_app_user_lookup_is_by_name(monkeypatch):
    seen = []
    monkeypatch.setattr(entry.pwd, "getpwnam", lambda name: seen.append(name) or APP)
    monkeypatch.setattr(entry.os, "geteuid", lambda: 0)
    monkeypatch.setattr(entry, "fix_ownership", lambda *a: 0)
    monkeypatch.setattr(entry, "drop_privileges", lambda *a: None)
    monkeypatch.setattr(entry.os, "makedirs", lambda *a, **k: None)
    assert entry.prepare("/data") == "app"
    assert seen == ["app"]
    assert pwd is entry.pwd
