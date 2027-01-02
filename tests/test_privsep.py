"""Privilege separation: the user, folder, socket and environment of the gateway."""

from __future__ import annotations

import errno
import logging
import os
import pwd
import re
import stat
from pathlib import Path
from typing import Any

import pytest

from hddfancontrol_webui import privsep
from hddfancontrol_webui.privsep import WebUser, gateway_env, given_tls, prepare_web_dir, secure_socket, socket_dir, web_user


def test_not_root_runs_as_the_same_user() -> None:
    """Without root the gateway runs as the current user, which alone may reach the core."""
    if os.geteuid() == 0:
        pytest.skip("runs as root")
    user = web_user("anyone")
    assert user.uid is None and user.peers == frozenset({os.getuid()})


@pytest.fixture
def as_root(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, int]]:
    """Pretend to be root: chown is recorded instead of done, and never through a link; stat gives the owner it recorded."""
    chowns: list[tuple[str, int, int]] = []
    real_stat, real_lstat = Path.stat, Path.lstat

    def owned(path: Path, info: os.stat_result) -> os.stat_result:
        fields = list(info)
        for name, uid, gid in chowns:
            if name == str(path):
                fields[stat.ST_UID], fields[stat.ST_GID] = uid, fields[stat.ST_GID] if gid == -1 else gid
        return os.stat_result(fields)

    def chown(path: Any, uid: int, gid: int, *, follow_symlinks: bool = True) -> None:
        assert not (follow_symlinks and os.path.islink(path)), f"root would give away what {path} leads to"
        chowns.append((str(path), uid, gid))

    monkeypatch.setattr(privsep.os, "geteuid", lambda: 0)
    monkeypatch.setattr(privsep.os, "chown", chown)
    monkeypatch.setattr(
        Path, "stat", lambda self, *, follow_symlinks=True: owned(self, real_stat(self, follow_symlinks=follow_symlinks))
    )
    monkeypatch.setattr(Path, "lstat", lambda self: owned(self, real_lstat(self)))
    return chowns


def test_web_user_as_root(as_root: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The named user, and root, may reach the core; a missing user, root or root's group give None, never nobody."""
    users = {
        "hddfancontrol-webui": pwd.struct_passwd(("hddfancontrol-webui", "x", 10001, 10001, "", "/", "/sbin/nologin")),
        "nobody": pwd.struct_passwd(("nobody", "x", 65534, 65534, "", "/", "/sbin/nologin")),
        "root": pwd.struct_passwd(("root", "x", 0, 0, "", "/root", "/bin/sh")),
        "wheel": pwd.struct_passwd(("wheel", "x", 1000, 0, "", "/", "/bin/sh")),
    }

    def getpwnam(name: str) -> pwd.struct_passwd:
        return users[name]

    monkeypatch.setattr(privsep.pwd, "getpwnam", getpwnam)
    user = web_user(None)
    assert user == WebUser("hddfancontrol-webui", 10001, 10001) and user.peers == frozenset({0, 10001})
    assert web_user("missing") is None
    assert web_user("root") is None
    assert web_user("wheel") is None  # root's group


def test_prepare_web_dir(tmp_path: Path, as_root: list[tuple[str, int, int]]) -> None:
    """The gateway's folder: older auth.json and tls/ moved in and given to its user, nothing else of /config."""
    config = tmp_path / "config"
    config.mkdir(mode=0o700)
    (config / "auth.json").write_text("{}")
    (config / "tls").mkdir()
    (config / "tls" / "cert.pem").write_text("old")
    (config / "history.db").write_text("")
    user = WebUser("web", 10001, 10001)
    web_dir = prepare_web_dir(config, user)
    assert web_dir == config / "web" and stat.S_IMODE(web_dir.stat().st_mode) == 0o700
    assert (web_dir / "auth.json").exists() and not (config / "auth.json").exists()
    assert (web_dir / "tls" / "cert.pem").read_text() == "old"
    owned = {path for path, uid, gid in as_root if (uid, gid) == (10001, 10001)}
    assert {str(web_dir), str(web_dir / "auth.json"), str(web_dir / "tls" / "cert.pem")} <= owned
    assert str(config / "history.db") not in owned
    assert stat.S_IMODE(config.stat().st_mode) == 0o701  # only the search bit for others
    # The copies of edge builds go, through no link.
    secret = tmp_path / "given-key.pem"
    secret.write_text("elsewhere")
    (web_dir / "tls" / "given-cert.pem").symlink_to(secret)
    (web_dir / "tls" / "given-key.pem").write_text("KEY")
    prepare_web_dir(config, user)
    assert not os.path.lexists(web_dir / "tls" / "given-cert.pem") and not (web_dir / "tls" / "given-key.pem").exists()
    assert secret.read_text() == "elsewhere" and (web_dir / "tls" / "cert.pem").exists()
    # Again: nothing to move, nothing lost, and closed to others if it was not.
    web_dir.chmod(0o755)
    assert prepare_web_dir(config, user) == web_dir and (web_dir / "auth.json").exists()
    assert stat.S_IMODE(web_dir.stat().st_mode) == 0o700


def test_a_linked_folder_of_before_gives_nothing_of_its_place(tmp_path: Path, as_root: list[tuple[str, int, int]]) -> None:
    """A /config/tls that is a link to a folder elsewhere is moved as a link: what is there stays root's."""
    config, elsewhere = tmp_path / "config", tmp_path / "elsewhere"
    config.mkdir()
    elsewhere.mkdir()
    (elsewhere / "privkey.pem").write_text("root's")
    (config / "tls").symlink_to(elsewhere)
    web_dir = prepare_web_dir(config, WebUser("web", 10001, 10001))
    assert web_dir is not None and (web_dir / "tls").is_symlink()
    given = [path for path, uid, _ in as_root if uid == 10001]
    assert str(web_dir / "tls") in given and not any("privkey.pem" in path for path in given)


def test_prepare_web_dir_touches_nothing_the_gateway_put_there(
    tmp_path: Path, as_root: list[tuple[str, int, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link or a hard link the gateway left in its folder is never followed, written or given by root."""
    config = tmp_path / "config"
    web_dir = config / "web"
    web_dir.mkdir(parents=True)
    secret = config / "settings.json"
    secret.write_text("root's")
    (web_dir / "tls").symlink_to(config)
    (web_dir / "hard").hardlink_to(secret)
    (config / "tls").mkdir()  # an older tls/ is not moved over the link
    user = WebUser("web", os.getuid(), os.getgid())
    prepare_web_dir(config, user)
    # Already the gateway's: nothing in it given again. (This /config belongs to the
    # current user, who plays the gateway here: it goes to root.)
    assert as_root == [(str(config), 0, -1)] and (web_dir / "tls").is_symlink()
    # Another owner: everything given, but not the hard link nor through the link.
    other = WebUser("web", os.getuid() + 1, os.getgid())
    prepare_web_dir(config, other)
    given = {Path(path).name for path, _, _ in as_root}
    assert "web" in given and "tls" in given and "hard" not in given and "settings.json" not in given
    # A link in place of the folder itself is refused: the gateway gets a temporary folder.
    web_dir.rename(config / "moved")
    web_dir.symlink_to(config / "moved")
    monkeypatch.setattr(privsep.tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    temporary = prepare_web_dir(config, user)
    assert temporary.is_dir() and temporary.parent == tmp_path / "tmp"
    assert (str(temporary), user.uid, user.gid) in as_root  # or the gateway could keep nothing there
    # The next failed start replaces it: never one more folder per start.
    (temporary / "auth.json").write_text("{}")
    again = prepare_web_dir(config, user)
    assert again != temporary and list((tmp_path / "tmp").iterdir()) == [again]


def test_prepare_web_dir_without_the_search_bit(tmp_path: Path, as_root: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A /config whose mode cannot change (an ACL of the host) is logged, not fatal."""
    config = tmp_path / "config"
    config.mkdir(mode=0o700)
    real_chmod = Path.chmod

    def chmod(self: Path, mode: int) -> None:
        if self == config:
            raise PermissionError("EPERM")
        real_chmod(self, mode)

    monkeypatch.setattr(Path, "chmod", chmod)
    assert prepare_web_dir(config, WebUser("web", 10001, 10001)).is_dir()


def read_only(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """Make a folder answer like one on a file system that is read only: also a change that would change nothing is refused."""

    def refuse(path: Any) -> None:
        if Path(path).is_relative_to(folder):
            raise OSError(errno.EROFS, os.strerror(errno.EROFS), str(path))

    access, chmod, mkdir, unlink = os.access, Path.chmod, Path.mkdir, os.unlink

    def path_mkdir(self: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        if not self.exists():
            refuse(self)
        mkdir(self, mode, parents, exist_ok)

    def path_chmod(self: Path, mode: int) -> None:
        refuse(self)
        chmod(self, mode)

    def os_unlink(path: Any, *, dir_fd: int | None = None) -> None:
        if dir_fd is not None:  # by its name in a folder: here always one of the tests' /config
            raise OSError(errno.EROFS, os.strerror(errno.EROFS), str(path))
        unlink(path)

    monkeypatch.setattr(Path, "mkdir", path_mkdir)
    monkeypatch.setattr(Path, "chmod", path_chmod)
    monkeypatch.setattr(privsep.os, "unlink", os_unlink)
    monkeypatch.setattr(
        privsep.os,
        "access",
        lambda path, mode: access(path, mode) and not (mode & os.W_OK and Path(path).is_relative_to(folder)),
    )


def test_prepare_web_dir_on_a_read_only_config(
    tmp_path: Path, as_root: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The folder of the runs before does, with the credentials of the user; without any a setup needs a folder it can write."""
    config, spare = tmp_path / "config", tmp_path / "tmp"
    spare.mkdir()
    monkeypatch.setattr(privsep.tempfile, "tempdir", str(spare))
    config.mkdir(mode=0o711)
    monkeypatch.setattr(privsep, "_close_config", lambda *_: None)  # the current user, whose the folder is, plays the gateway
    user = WebUser("web", os.getuid(), os.getgid())
    web_dir = prepare_web_dir(config, user)
    assert web_dir == config / "web"
    (web_dir / "tls").mkdir()
    read_only(monkeypatch, config)
    caplog.clear()
    temporary = prepare_web_dir(config, user)
    assert temporary is not None and temporary.parent == spare
    assert "Read-only file system" in caplog.text
    (web_dir / "auth.json").write_text("{}")
    caplog.clear()
    assert prepare_web_dir(config, user) == web_dir
    assert not caplog.records


def test_temporary_folders_go_where_there_is_room(
    tmp_path: Path, as_root: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With /tmp on a full disk they are made in memory; without any place there is no gateway, never no core."""
    make, memory = privsep.tempfile.mkdtemp, tmp_path / "shm"
    memory.mkdir()

    def mkdtemp(prefix: str, dir: str | None = None) -> str:
        if dir is None:
            raise FileNotFoundError(errno.ENOENT, "No usable temporary directory found")
        return str(make(prefix=prefix, dir=dir))

    monkeypatch.setattr(privsep.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(privsep, "MEMORY_PLACES", (str(tmp_path / "gone"), str(memory)))
    user = WebUser("web", 10001, 10001)
    folder = socket_dir(user)
    assert folder.parent == memory and stat.S_IMODE(folder.stat().st_mode) == 0o710
    config = tmp_path / "config"
    config.write_text("no folder")
    web_dir = prepare_web_dir(config, user)
    assert web_dir is not None and web_dir.parent == memory

    monkeypatch.setattr(privsep, "MEMORY_PLACES", (str(tmp_path / "gone"),))
    with pytest.raises(OSError, match="no temporary folder can be made"):
        socket_dir(user)
    caplog.clear()
    assert prepare_web_dir(config, user) is None
    assert "no web UI" in caplog.text


def test_prepare_web_dir_not_root(tmp_path: Path) -> None:
    """Without root nothing changes owner and the config folder keeps its mode."""
    config = tmp_path / "config"
    config.mkdir(mode=0o700)
    user = WebUser("me", None, None)
    web_dir = prepare_web_dir(config, user)
    assert web_dir.is_dir() and stat.S_IMODE(config.stat().st_mode) == 0o700


CERT = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
KEY = "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----\n"


def test_given_tls(tmp_path: Path, as_root: list[tuple[str, int, int]]) -> None:
    """TLS_CERT and TLS_KEY are copied to root's folder for the gateway's group; a half or unreadable pair is passed as given."""
    config = tmp_path / "config"
    config.mkdir()
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    cert.write_text(CERT)
    key.write_text(KEY)
    user = WebUser("web", 10001, 10002)
    copied_cert, copied_key = given_tls(config, user, str(cert), str(key))
    folder = config / "web-tls"
    assert (copied_cert, copied_key) == (str(folder / "cert.pem"), str(folder / "key.pem"))
    assert Path(copied_cert).read_text() == CERT and Path(copied_key).read_text() == KEY
    assert stat.S_IMODE(Path(copied_key).stat().st_mode) == 0o640 and stat.S_IMODE(folder.stat().st_mode) == 0o750
    assert {(copied_key, 0, 10002), (str(folder), 0, 10002)} <= set(as_root)
    assert given_tls(config, user, str(cert), "") == (str(cert), "")
    assert not folder.exists()  # no pair, no copy left
    assert given_tls(config, user, str(cert), str(tmp_path / "missing")) == (str(cert), str(tmp_path / "missing"))
    assert not folder.exists()  # a failed copy leaves nothing
    folder.symlink_to(tmp_path)  # a link in its place is dropped, not followed
    assert given_tls(config, WebUser("me", None, None), str(cert), str(key))[0] == copied_cert
    assert not (tmp_path / "cert.pem").exists() and not folder.is_symlink()


def test_given_tls_never_reads_what_the_gateway_can_change(
    tmp_path: Path, as_root: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pair in a place of the gateway's user, or a FIFO, a huge, binary or not PEM file, is not copied by root."""
    config = tmp_path / "config"
    config.mkdir()
    secret = tmp_path / "secret"
    secret.write_text("root's secret")
    web = config / "web"
    web.mkdir()
    (web / "cert.pem").symlink_to(secret)
    (web / "key.pem").write_text(KEY)
    # The gateway's user owns /config/web (here: the current user plays it).
    gateway = WebUser("web", os.getuid(), os.getgid())
    root_owned = WebUser("web", os.getuid() + 1, os.getgid())
    pair = (str(web / "cert.pem"), str(web / "key.pem"))
    assert given_tls(config, gateway, *pair) == pair
    assert not (config / "web-tls").exists()
    # Not the gateway's: still no link to a file that is not PEM, no FIFO, nothing huge, nothing binary; never a half copy.
    key = tmp_path / "k.pem"
    key.write_text(KEY)
    # A sound pair is no better in its hands: it could be a link to root's by the time that root reads it.
    assert given_tls(config, gateway, str(key), str(key)) == (str(key), str(key))
    assert not (config / "web-tls").exists()
    assert given_tls(config, root_owned, str(key), str(key))[0] == str(config / "web-tls" / "cert.pem")
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    huge = tmp_path / "huge"
    huge.write_bytes(b"x" * (privsep.MAX_TLS_FILE + 1))
    binary = tmp_path / "binary"
    binary.write_bytes(b"\xff\xfe")
    plain = tmp_path / "plain"
    plain.write_text("root:$6$hash:19000::::::")  # a file of root's given by mistake: not PEM, not copied
    for bad in (web / "cert.pem", fifo, huge, binary, plain):
        assert given_tls(config, root_owned, str(key), str(bad)) == (str(key), str(bad))
        assert not (config / "web-tls").exists()


def test_given_tls_follows_the_links_the_gateway_cannot_change(tmp_path: Path, as_root: Any) -> None:
    """The live/ links of certbot are copied; a path that goes anywhere through a place of the gateway is passed as given."""
    config = tmp_path / "config"
    config.mkdir()
    live, archive = tmp_path / "le" / "live" / "nas", tmp_path / "le" / "archive" / "nas"
    live.mkdir(parents=True)
    archive.mkdir(parents=True)
    (archive / "fullchain1.pem").write_text(CERT)
    (archive / "privkey1.pem").write_text(KEY)
    cert, key = live / "fullchain.pem", live / "privkey.pem"
    cert.symlink_to("../../archive/nas/fullchain1.pem")
    key.symlink_to("../../archive/nas/privkey1.pem")
    other = WebUser("web", os.getuid() + 1, os.getgid() + 1)
    copies = (str(config / "web-tls" / "cert.pem"), str(config / "web-tls" / "key.pem"))
    assert given_tls(config, other, str(cert), str(key)) == copies
    assert Path(copies[0]).read_text() == CERT and Path(copies[1]).read_text() == KEY
    # Through a linked folder, where ".." is that of the real folder, and an absolute link.
    (tmp_path / "short").symlink_to(live)
    key.unlink()
    key.symlink_to(archive / "privkey1.pem")
    through = (f"{tmp_path}/short/../nas/fullchain.pem", f"{tmp_path}/short/./privkey.pem")
    assert given_tls(config, other, *through) == copies
    # The first and the last place are root's, the one in between everyone's: the gateway could turn the link.
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "hop.pem").symlink_to(archive / "privkey1.pem")
    key.unlink()
    key.symlink_to(shared / "hop.pem")
    shared.chmod(0o777)
    assert given_tls(config, other, str(cert), str(key)) == (str(cert), str(key))
    assert not (config / "web-tls").exists()
    for mode in (0o755, 0o775):  # writable by a group, but not one of the gateway's
        shared.chmod(mode)
        assert given_tls(config, other, str(cert), str(key)) == copies
    # A link to itself ends.
    key.unlink()
    key.symlink_to(key)
    assert given_tls(config, other, str(cert), str(key)) == (str(cert), str(key))
    assert not (config / "web-tls").exists()


def test_given_tls_leaves_the_right_copies_alone(
    tmp_path: Path, as_root: list[tuple[str, int, int]], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """On a /config that is full at the start HTTPS goes on with the copies of the run before; a new certificate needs room."""
    config = tmp_path / "config"
    config.mkdir()
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.write_text(CERT)
    key.write_text(KEY)
    other = WebUser("web", os.getuid() + 1, os.getgid() + 1)
    pair = (str(cert), str(key))
    copies = given_tls(config, other, *pair)
    assert copies == (str(config / "web-tls" / "cert.pem"), str(config / "web-tls" / "key.pem"))
    owners = {str(config / "web-tls"): 0o750, copies[0]: 0o640, copies[1]: 0o640}
    real_lstat = Path.lstat

    def lstat(self: Path) -> Any:
        info = real_lstat(self)
        if str(self) not in owners:
            return info
        # As root the copies would have these owners (chown is only recorded here).
        return os.stat_result((info.st_mode, info.st_ino, info.st_dev, info.st_nlink, 0, other.gid, *info[6:]))

    def full(path: Path, _: str) -> None:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(privsep, "write_atomic", full)
    as_root.clear()
    assert given_tls(config, other, *pair) == copies and not as_root
    assert not [record for record in caplog.records if record.levelname == "ERROR"]
    Path(copies[1]).chmod(0o644)  # open to everybody: not a copy to keep
    assert given_tls(config, other, *pair) == pair
    assert "No space left" in caplog.text and not (config / "web-tls").exists()


def test_given_tls_refuses_a_folder_the_gateway_can_write(tmp_path: Path, as_root: Any) -> None:
    """A pair in a folder of the gateway's group, or everyone's without the sticky bit, is passed as given."""
    config = tmp_path / "config"
    config.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    cert, key = shared / "c.pem", shared / "k.pem"
    cert.write_text(CERT)
    key.write_text(KEY)
    other = WebUser("web", os.getuid() + 1, os.getgid() + 1)
    pair = (str(cert), str(key))
    for mode in (0o770, 0o707):
        shared.chmod(mode)
        group = WebUser("web", other.uid, os.getgid())
        assert given_tls(config, group if mode == 0o770 else other, *pair) == pair
        assert not (config / "web-tls").exists()
    shared.chmod(0o1777)  # sticky, like /tmp: a file of another owner cannot be swapped
    assert given_tls(config, other, *pair)[0] == str(config / "web-tls" / "cert.pem")
    shared.chmod(0o755)


def test_socket_folder_and_mode(tmp_path: Path, as_root: list[tuple[str, int, int]]) -> None:
    """Root's folder and socket, open to the gateway's group only; without root, to the user only."""
    user = WebUser("web", 10001, 10002)
    folder = socket_dir(user)
    try:
        assert stat.S_IMODE(folder.stat().st_mode) == 0o710 and (str(folder), 0, 10002) in as_root
        sock = folder / "core.sock"
        sock.write_text("")
        secure_socket(sock, user)
        assert stat.S_IMODE(sock.stat().st_mode) == 0o660 and (str(sock), 0, 10002) in as_root
        secure_socket(sock, WebUser("me", None, None))
        assert stat.S_IMODE(sock.stat().st_mode) == 0o600
    finally:
        for item in folder.iterdir():
            item.unlink()
        folder.rmdir()
    plain = socket_dir(WebUser("me", None, None))
    assert stat.S_IMODE(plain.stat().st_mode) == 0o700
    plain.rmdir()


def test_gateway_env(tmp_path: Path) -> None:
    """Only the variables the gateway needs, where the core is, its folder, and the TLS pair."""
    env = {
        "PATH": "/bin",
        "WEBUI_PASSWORD": "p",
        "WEBUI_ALLOW": "all",
        "WEBUI_ACCESS_LOG": "true",
        "NOTIFY_URL": "https://ntfy.sh/secret",
        "DRIVES": "/dev/sda",
        "TLS_CERT": "/given/cert.pem",
    }
    result = gateway_env(env, tmp_path / "core.sock", tmp_path / "web", "/web/tls/c.pem", "/web/tls/k.pem")
    assert result["PATH"] == "/bin" and result["WEBUI_PASSWORD"] == "p" and result["WEBUI_ALLOW"] == "all"
    assert result["WEBUI_ACCESS_LOG"] == "true"
    assert "NOTIFY_URL" not in result and "DRIVES" not in result
    assert result["HFC_CORE_SOCKET"] == str(tmp_path / "core.sock") and result["HOME"] == "/nonexistent"
    assert (result["TLS_CERT"], result["TLS_KEY"]) == ("/web/tls/c.pem", "/web/tls/k.pem")
    assert "TLS_CERT" not in gateway_env(env, tmp_path / "s", tmp_path, "", "")
    # A half pair reaches the gateway, which reports it.
    half = gateway_env(env, tmp_path / "s", tmp_path, "/c.pem", "")
    assert half["TLS_CERT"] == "/c.pem" and "TLS_KEY" not in half


def test_every_variable_that_the_gateway_reads_reaches_it() -> None:
    """One that GATEWAY_ENV lacks would do nothing, and nothing would say so."""
    read: set[str] = set()
    for name in ("gateway.py", "auth.py"):
        source = (Path(privsep.__file__).parent / name).read_text(encoding="utf-8")
        read |= set(re.findall(r'(?:env\.get\(|env_flag\((?:env|os\.environ), )"([A-Z_]+)"', source))
    assert read >= {"WEBUI_PORT", "WEBUI_ALLOW", "WEBUI_TRUSTED_PROXIES", "WEBUI_PASSWORD", "FORCE_HTTPS", "WEBUI_ACCESS_LOG"}
    assert read - set(privsep.GATEWAY_ENV) == {"TLS_CERT", "TLS_KEY"}  # these two come as arguments of gateway_env


@pytest.mark.parametrize(
    ("mode", "owner_is_gateway", "group_is_gateway"),
    [(0o777, False, False), (0o1777, False, False), (0o775, False, True), (0o755, True, False)],
)
def test_a_config_folder_the_gateway_can_write_is_closed(
    tmp_path: Path, as_root: list[tuple[str, int, int]], mode: int, owner_is_gateway: bool, group_is_gateway: bool
) -> None:
    """A /config the gateway could write (everyone's even with the sticky bit, its group's) is closed; its own goes to root.

    The log says which. The sticky bit only keeps others' names from being removed or renamed:
    the gateway could still create pwm-state.json or templog/ before root.
    """
    config = tmp_path / "config"
    config.mkdir()
    config.chmod(mode)
    me, other = os.getuid(), os.getuid() + 1
    user = WebUser("web", me if owner_is_gateway else other, os.getgid() if group_is_gateway else os.getgid() + 1)
    lines: list[str] = []
    log = logging.getLogger("test-config")
    log.addHandler(_ListHandler(lines))
    assert prepare_web_dir(config, user, log) == config / "web"
    assert stat.S_IMODE(config.stat().st_mode) & 0o022 == 0
    said = "): giving it to root and closing it to others" if owner_is_gateway else "): closing it to others"
    assert len(lines) == 1 and "the gateway could write it" in lines[0] and lines[0].endswith(f"{said} (HFC-121)")
    assert ((str(config), 0, -1) in as_root) is owner_is_gateway


def test_a_config_folder_of_another_group_stays_as_it_is(tmp_path: Path, as_root: list[tuple[str, int, int]]) -> None:
    """The group that may write it is one of the host (the apps of a NAS, whoever makes the backups), not the gateway's."""
    config = tmp_path / "config"
    config.mkdir()
    config.chmod(0o770)
    lines: list[str] = []
    log = logging.getLogger("test-config-group")
    log.addHandler(_ListHandler(lines))
    assert prepare_web_dir(config, WebUser("web", os.getuid() + 1, os.getgid() + 1), log) == config / "web"
    assert stat.S_IMODE(config.stat().st_mode) == 0o771 and lines == []  # only the search bit of others
    assert all(path != str(config) for path, _, _ in as_root)


def test_a_file_system_that_ignores_owners_and_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Windows share takes a chown and a chmod without an error, and nothing changes.

    The gateway could not write in its folder, so the credentials of the
    first setup could not be saved: nobody could log in. It gets a temporary
    one now, as on FAT, which refuses the chown; but where the share is open
    to everyone its folder is of use. A /config open like that was said to be
    closed, and was not.
    """
    config = tmp_path / "config"
    config.mkdir()
    config.chmod(0o777)
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(privsep.tempfile, "tempdir", str(tmp_path / "tmp"))
    monkeypatch.setattr(privsep.os, "geteuid", lambda: 0)
    real_chmod, given = Path.chmod, []

    def chown(path: Any, uid: int, gid: int, **options: Any) -> None:
        if Path(path).is_relative_to(tmp_path / "tmp"):  # the temporary folder is of the container
            given.append(Path(path))

    def chmod(self: Path, mode: int) -> None:
        if not self.is_relative_to(config):
            real_chmod(self, mode)

    monkeypatch.setattr(privsep.os, "chown", chown)
    monkeypatch.setattr(Path, "chmod", chmod)
    real_lstat = Path.lstat

    def lstat(self: Path) -> os.stat_result:
        info = list(real_lstat(self))
        info[stat.ST_UID] += self in given
        return os.stat_result(info)

    monkeypatch.setattr(Path, "lstat", lstat)
    lines: list[str] = []
    log = logging.getLogger("test-share")
    log.addHandler(_ListHandler(lines))
    user = WebUser("web", os.getuid() + 1, os.getgid() + 1)
    folder = prepare_web_dir(config, user, log)
    assert folder is not None and folder.parent == tmp_path / "tmp" and given == [folder]
    assert any("its file system ignored that" in line for line in lines)
    assert any("its file system has no owners" in line and "until the next start" in line for line in lines)
    real_chmod(config / "web", 0o777)  # as every folder of a share mounted with dir_mode=0777
    assert prepare_web_dir(config, user, log) == config / "web"


def test_a_config_folder_that_cannot_be_closed_is_not_used(
    tmp_path: Path, as_root: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When /config cannot be closed, there is no gateway at all: root's files there would be the gateway's to plant.

    The core alone drives the fans, as with a missing WEBUI_USER.
    """
    config = tmp_path / "config"
    config.mkdir()
    config.chmod(0o777)
    real_chmod = Path.chmod

    def chmod(self: Path, mode: int) -> None:
        if self == config:
            raise PermissionError("EPERM")
        real_chmod(self, mode)

    monkeypatch.setattr(Path, "chmod", chmod)
    monkeypatch.setattr(privsep.tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    lines: list[str] = []
    log = logging.getLogger("test-config-open")
    log.addHandler(_ListHandler(lines))
    assert prepare_web_dir(config, WebUser("web", os.getuid() + 1, os.getgid() + 1), log) is None
    assert not (config / "web").exists() and not list((tmp_path / "tmp").iterdir())
    assert any("no gateway" in line for line in lines)


class _ListHandler(logging.Handler):
    """Keep the messages logged."""

    def __init__(self, lines: list[str]) -> None:
        """Append to lines."""
        super().__init__()
        self.lines = lines

    def emit(self, record: logging.LogRecord) -> None:
        """Keep one message."""
        self.lines.append(record.getMessage())


def test_the_gateway_runs_isolated_from_its_folder_and_environment(tmp_path: Path) -> None:
    """python -I with the package's own root: a module planted in the working folder or PYTHONPATH is never imported."""
    import subprocess
    import sys

    planted = tmp_path / "hddfancontrol_webui"
    planted.mkdir()
    (planted / "__init__.py").write_text("raise SystemExit('HIJACKED')\n")
    root = Path(privsep.__file__).parent.parent
    command = privsep.gateway_command(root, "hddfancontrol_webui.const")
    assert command[0] == "-I"
    result = subprocess.run(  # noqa: S603  # our own interpreter and arguments
        [sys.executable, *command],
        cwd=tmp_path,
        env={"PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0 and "HIJACKED" not in result.stderr


def test_the_gateway_has_no_writable_home(tmp_path: Path) -> None:
    """HOME is a folder that does not exist, and PYTHONPATH is not passed on."""
    env = gateway_env({"PYTHONPATH": "/x", "PATH": "/bin"}, tmp_path / "s", tmp_path / "web", "", "")
    assert env["HOME"] == "/nonexistent" and "PYTHONPATH" not in env


def test_tighten_config_closes_what_older_versions_left_open(tmp_path: Path) -> None:
    """Files and folders of /config made 0644/0755 by older versions become root's only; web/ and web-tls/ stay as they are."""
    config = tmp_path / "config"
    (config / "templog").mkdir(parents=True)
    (config / "web").mkdir(mode=0o700)
    (config / "web-tls").mkdir(mode=0o750)
    for path in (config / "history.db", config / "history.db-wal", config / "templog" / "temps.jsonl"):
        path.write_text("x")
        path.chmod(0o644)
    (config / "templog").chmod(0o755)
    (config / "web" / "auth.json").write_text("{}")
    (config / "web" / "auth.json").chmod(0o640)
    (config / "web-tls" / "cert.pem").write_text("x")
    (config / "web-tls" / "cert.pem").chmod(0o640)
    outside = tmp_path / "outside"
    outside.write_text("x")
    outside.chmod(0o644)
    (config / "link").symlink_to(outside)
    privsep.tighten_config(config)
    for path in (config / "history.db", config / "history.db-wal", config / "templog" / "temps.jsonl"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
    assert stat.S_IMODE((config / "templog").stat().st_mode) == 0o700
    assert stat.S_IMODE((config / "web" / "auth.json").stat().st_mode) == 0o640
    assert stat.S_IMODE((config / "web-tls" / "cert.pem").stat().st_mode) == 0o640
    assert stat.S_IMODE(outside.stat().st_mode) == 0o644  # a link is never followed
