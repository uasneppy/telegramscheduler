#!/usr/bin/env python3
"""Container entrypoint: make DATA_DIR the bot user's, drop root, run the bot.

The image runs the bot as the unprivileged user "app". Deployments made before that
have a ./data bind mount whose files root owns, so when the container starts as root
(the default) this script first gives DATA_DIR and everything in it to "app" (only the
entries another user owns are changed; symlinks are changed themselves, never
followed), then drops to "app" and replaces itself with the command (default
`python main.py`), which then runs as PID 1 and gets Docker's stop signal.

Started as any other user (`user:` in compose, `docker run --user`), it changes
nothing and runs the command as that user, with a hint in the log when DATA_DIR is not
writable.

If DATA_DIR's owner cannot be changed (some network file systems forbid it), the bot
runs as root, as images before this one did, and the log says so.

Only the standard library is used; run it with `python -I`.
"""

import os
import pwd
import sys

APP_USER = "app"
DEFAULT_COMMAND = ["python", "main.py"]


def log(message):
    print(f"entrypoint: {message}", file=sys.stderr, flush=True)


def fix_ownership(path, uid, gid):
    """Give `path` and everything under it to uid:gid where another user owns it.

    Symlinks are not followed: a link is changed itself (lchown) and a linked
    directory is not entered. Returns how many entries were changed. Raises OSError
    when an owner cannot be changed.
    """
    changed = 0

    def fix(entry):
        nonlocal changed
        try:
            st = os.lstat(entry)
        except FileNotFoundError:  # removed while we walk
            return
        if st.st_uid != uid:
            os.lchown(entry, uid, gid)
            changed += 1

    def walk_error(error):
        raise error

    fix(path)
    for root, dirs, files in os.walk(path, onerror=walk_error):
        for name in dirs + files:
            fix(os.path.join(root, name))
    return changed


def drop_privileges(uid, gid, home=None, name=APP_USER):
    """Switch this process from root to uid:gid for good, or exit."""
    os.setgroups([gid])
    os.setgid(gid)
    os.setuid(uid)
    if os.getuid() != uid or os.geteuid() != uid or os.getgid() != gid or os.getegid() != gid:
        log("could not switch to the bot user; not starting")
        sys.exit(1)
    try:
        os.setuid(0)
    except PermissionError:
        pass
    else:
        log("root could be regained after dropping it; not starting")
        sys.exit(1)
    os.environ["HOME"] = home or "/"
    os.environ["USER"] = os.environ["LOGNAME"] = name


def prepare(data_dir):
    """Fix DATA_DIR and drop root when running as root. Returns the user the command runs as."""
    if os.geteuid() != 0:
        if not os.access(data_dir, os.W_OK | os.X_OK):
            log(f"{data_dir} is not writable by user {os.getuid()}; the bot will fail to save. "
                f"Start the container as root once so it can fix the owner, or run "
                f"`chown -R {os.getuid()}:{os.getgid()}` on the host folder mounted there.")
        return str(os.getuid())

    try:
        account = pwd.getpwnam(APP_USER)
    except KeyError:
        log(f"no user '{APP_USER}' in this image; running as root")
        return "root"
    uid, gid = account.pw_uid, account.pw_gid

    try:
        os.makedirs(data_dir, exist_ok=True)
        changed = fix_ownership(os.path.realpath(data_dir), uid, gid)
    except OSError as e:
        log(f"could not give {data_dir} to user '{APP_USER}' ({e}); running as root, as before")
        return "root"
    if changed:
        log(f"gave {changed} item(s) in {data_dir} to user '{APP_USER}' ({uid}:{gid})")

    drop_privileges(uid, gid, account.pw_dir, APP_USER)
    return APP_USER


def main(argv=None):
    command = list(sys.argv[1:] if argv is None else argv) or list(DEFAULT_COMMAND)
    prepare(os.environ.get("DATA_DIR", "/data"))
    try:
        os.execvp(command[0], command)
    except OSError as e:
        log(f"cannot run {command[0]!r}: {e}")
        return 127
    return 0  # not reached: execvp replaces this process


if __name__ == "__main__":
    sys.exit(main())
