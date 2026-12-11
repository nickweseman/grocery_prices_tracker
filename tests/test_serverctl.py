"""`arbiter serve` replaces an earlier Arbiter web app still holding the port."""
import pytest

from arbiter.serverctl import PortInUse, is_arbiter_serve, parse_netstat, take_over_port

NETSTAT = """
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1180
  TCP    127.0.0.1:8765         0.0.0.0:0              LISTENING       29564
  TCP    127.0.0.1:8765         127.0.0.1:2211         TIME_WAIT       0
  TCP    127.0.0.1:13550        127.0.0.1:8765         ESTABLISHED     25700
  TCP    192.168.1.5:9000       0.0.0.0:0              LISTENING       77
"""


def test_parse_netstat():
    assert parse_netstat(NETSTAT, 8765) == 29564
    assert parse_netstat(NETSTAT, 135) == 1180
    assert parse_netstat(NETSTAT, 9000) is None  # not a local address
    assert parse_netstat(NETSTAT, 13550) is None  # not listening


@pytest.mark.parametrize("cmd,ok", [
    (r'"C:\proj\.venv\Scripts\pythonw.exe" -m arbiter.cli serve', True),
    (r'"C:\Users\x\WindowsApps\pythonw.exe" -m arbiter.cli serve --port 9000', True),
    (r'C:\proj\.venv\Scripts\arbiter.exe serve', True),
    (r'"C:\proj\.venv\Scripts\pythonw.exe" -m arbiter.cli run --store amazon --trigger schedule', False),
    (r'"C:\Python\python.exe" -m http.server 8765', False),
    ("", False),
])
def test_is_arbiter_serve(cmd, ok):
    assert is_arbiter_serve(cmd) is ok


def test_free_port_is_left_alone():
    assert take_over_port("127.0.0.1", 8765, free=lambda: True, owner=pytest.fail) is None


def test_old_arbiter_server_is_stopped():
    killed, state = [], {"free": False}

    def kill(pid):
        killed.append(pid)
        state["free"] = True

    note = take_over_port("127.0.0.1", 8765, free=lambda: state["free"], owner=lambda port: 29564,
                          cmdline=lambda pid: '"pythonw.exe" -m arbiter.cli serve', kill=kill)
    assert killed == [29564] and "process 29564" in note


def test_other_program_is_not_stopped():
    with pytest.raises(PortInUse, match="another program"):
        take_over_port("127.0.0.1", 8765, free=lambda: False, owner=lambda port: 77,
                       cmdline=lambda pid: "python -m http.server 8765", kill=pytest.fail)
    with pytest.raises(PortInUse, match="could not be found"):
        take_over_port("127.0.0.1", 8765, free=lambda: False, owner=lambda port: None, kill=pytest.fail)


def test_still_in_use_after_stopping():
    with pytest.raises(PortInUse, match="still in use"):
        take_over_port("127.0.0.1", 8765, wait=0.3, free=lambda: False, owner=lambda port: 5,
                       cmdline=lambda pid: "arbiter serve", kill=lambda pid: None)
