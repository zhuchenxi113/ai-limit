import importlib.util
import ipaddress
import json
from pathlib import Path
import struct
from unittest.mock import mock_open, patch

import pytest


WINDOWS = Path(__file__).resolve().parents[1] / "menubar" / "windows"
spec = importlib.util.spec_from_file_location("guard", WINDOWS / "ai-guard-wsl.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


@pytest.mark.parametrize("state,address,expected", [
    ("01", "2001:db8:2::80", True),
    ("04", "2001:db8:2::80", True),
    ("09", "2001:db8:2::80", True),
    ("06", "2001:db8:2::80", False),
    ("01", "2001:db8:2::82", False),
])
def test_linux_tcp_state(state, address, expected):
    words = struct.unpack("!4I", ipaddress.ip_address(address).packed)
    encoded = struct.pack("=4I", *words).hex().upper()
    data = f"sl local_address remote_address st\n0: ignored {encoded}:5F7B {state} 00000020:00000000\n"
    with patch("builtins.open", mock_open(read_data=data)):
        assert guard.pending([ipaddress.ip_network("2001:db8:2::80/128")]) is expected


def test_pending_blocks_removal(capsys):
    with patch.object(guard.os, "uname", create=True) as uname, \
         patch.object(guard.os, "geteuid", create=True, return_value=0), \
         patch.object(guard, "exchange", return_value=[]) as exchange, \
         patch.object(guard, "pending", return_value=True):
        uname.return_value.release = "microsoft-standard-WSL2"
        guard.main("delete", "ailimit_guard_" + "a" * 32, "0", "2001:db8:2::80/128")
        assert capsys.readouterr().out.strip() == "pending"
        assert exchange.call_count == 1
        assert struct.unpack_from("=H", exchange.call_args.args[0], 4)[0] == 0xa01


def test_installed_ipv6_ranges():
    groups = json.loads((WINDOWS / "ai-guard-networks.json").read_text())
    for prefixes in groups.values():
        for prefix in prefixes:
            if ":" in prefix:
                net = ipaddress.ip_network(prefix)
                data = guard.rule(3, net)
                assert net.netmask.packed in data and net.network_address.packed in data
    assert 'Source: "ai-guard-wsl.py"' in (WINDOWS / "installer.iss").read_text(encoding="utf8")


@pytest.mark.parametrize("original", [b"", b"[network]\nhostname=x", b"[boot]\r\nsystemd=true\r\n"])
def test_boot_preserves_settings(original):
    import configparser
    parsed = configparser.ConfigParser()
    parsed.read_string(guard.boot_config(original, "/etc/test/restore.py").decode())
    assert parsed["boot"]["command"] == "/usr/bin/python3 -I /etc/test/restore.py"
    if b"systemd" in original:
        assert parsed.getboolean("boot", "systemd")
    if b"hostname" in original:
        assert parsed["network"]["hostname"] == "x"


def test_existing_boot_command_is_not_replaced():
    with pytest.raises(RuntimeError):
        guard.boot_config(b"[boot]\nCommand = something\n", "/etc/test/restore.py")


def test_boot_program_runs_startup_without_cli_arguments():
    args = ("ailimit_guard_" + "a" * 32, "fdfe:dcba:9876::1", "2001:db8:2::80/128")
    code = guard.boot_program(Path(guard.__file__).read_bytes(), *args)
    with patch.dict("sys.modules", {"fcntl": None}), pytest.raises(ModuleNotFoundError, match="fcntl"):
        exec(code, {"__name__": "__main__"})
