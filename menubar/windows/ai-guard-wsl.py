"""Mirrored WSL IPv6 egress guard via Linux nf_tables, without external packages."""
import ipaddress
import json
import os
import re
import socket
import struct
import sys


def attr(key, data):
    return struct.pack("=HH", 4 + len(data), key) + data + bytes(-len(data) % 4)


def nest(key, data):
    return attr(key | 0x8000, data)


def number(key, value):
    return attr(key, struct.pack("!I", value))


def string(key, value):
    return attr(key, value.encode("ascii") + b"\0")


def fields(data):
    while data:
        size, key = struct.unpack_from("=HH", data)
        if not 4 <= size <= len(data):
            raise ValueError("invalid netlink attribute")
        yield key & 0x3fff, data[4:size]
        data = data[(size + 3) & ~3:]


def expression(name, data):
    return nest(1, string(1, name) + nest(2, data))


def compare(value, unequal=False):
    return expression("cmp", number(1, 1) + number(2, int(unequal)) + nest(3, attr(1, value)))


def payload(base, offset, size):
    return expression("payload", number(1, 1) + number(2, base) + number(3, offset) + number(4, size))


def rule(index, network):
    mask = (number(1, 1) + number(2, 1) + number(3, 16)
            + nest(4, attr(1, network.netmask.packed)) + nest(5, attr(1, bytes(16))))
    return (payload(1, 24, 16) + expression("bitwise", mask) + compare(network.network_address.packed)
            + expression("meta", number(1, 1) + number(2, 5)) + compare(struct.pack("=I", index), True)
            + expression("counter", b"")
            + expression("immediate", number(1, 0) + nest(2, nest(2, number(1, 0)))))


def message(kind, flags, seq, body=b""):
    # Batch delimiters carry the subsystem ID. All other messages use IPv6.
    header = struct.pack("!BBH", 0, 0, 10) if kind in (16, 17) else struct.pack("!BBH", 10, 0, 0)
    return struct.pack("=IHHII", 20 + len(body), kind, flags, seq, 0) + header + body


def exchange(request, pending):
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 12) as sock:
        sock.settimeout(3)
        sock.sendto(request, (0, 0))
        while pending:
            data, peer = sock.recvfrom(65536)
            if peer[0]:
                raise ValueError("unexpected netlink peer")
            while data:
                size, kind, flags, seq, _ = struct.unpack_from("=IHHII", data)
                if not 16 <= size <= len(data) or flags & 16:
                    raise ValueError("invalid or interrupted netlink response")
                if kind in (2, 3):
                    code = -struct.unpack_from("=i", data, 16)[0]
                    if code:
                        raise OSError(code, os.strerror(code))
                    pending.discard(seq)
                elif kind == 0xa06 and seq in pending:
                    yield dict(fields(data[20:size]))
                data = data[(size + 3) & ~3:]


def pending(networks):
    with open("/proc/net/tcp6", encoding="ascii") as stream:
        if "local_address" not in stream.readline():
            raise RuntimeError("unavailable TCP table")
        for line in stream:
            parts = line.split()
            raw = bytes.fromhex(parts[2].split(":")[0])
            address = ipaddress.IPv6Address(struct.pack("!4I", *struct.unpack("=4I", raw)))
            if parts[3] not in ("06", "0A") and any(address in net for net in networks):
                return True
    return False


def resolve(device):
    import subprocess
    addresses = {ipaddress.IPv6Address(addr) for addr in device.split(",")}
    links = json.loads(subprocess.check_output(["ip", "-j", "-6", "address", "show"]))
    link, = [item for item in links if any(ipaddress.IPv6Address(a["local"]) in addresses
                                           for a in item["addr_info"])]
    return link["ifindex"]


def boot_config(original, path):
    import configparser
    text = original.decode("utf-8")
    config = configparser.ConfigParser(interpolation=None)
    config.read_string(text)
    if any(section.lower() == "boot" and (section != "boot" or config.has_option(section, "command"))
           for section in config.sections()):
        raise RuntimeError("Existing WSL boot command or nonstandard section; refusing to overwrite")
    line = "command=/usr/bin/python3 -I " + path + "\n"
    if config.has_section("boot"):
        header = re.search(r"(?m)^[ \t]*\[boot\][ \t]*\r?$", text)
        if not header:
            raise RuntimeError("Unsupported boot header")
        text = text[:header.end()] + "\n" + line + text[header.end():]
    else:
        text += "\n[boot]\n" + line
    return text.encode()


def boot_program(code, table, device, prefixes):
    params = ("boot_args = %r\n" % ((table, device, prefixes),)).encode()
    program = params + code
    compile(program, "restore.py", "exec")
    return program


def startup(action, table, device, prefixes):
    import fcntl
    import time
    from pathlib import Path
    root = Path("/etc") / table
    config = Path("/etc/wsl.conf")
    program = root / "restore.py"
    backup = root / "original"
    if config.is_symlink() or root.is_symlink():
        raise RuntimeError("Unexpected symlink")
    if action == "install":
        if config.exists() and (config.stat().st_uid or config.stat().st_mode & 0o022):
            raise RuntimeError("Unsafe WSL config permissions")
        original = config.read_bytes() if config.exists() else b""
        updated = boot_config(original, str(program))
        root.mkdir(mode=0o700)
        try:
            if config.exists():
                backup.write_bytes(original)
                backup.chmod(config.stat().st_mode & 0o777)
            program.write_bytes(boot_program(source, table, device, prefixes))
            tmp = root / "config"
            tmp.write_bytes(updated)
            tmp.chmod(config.stat().st_mode & 0o777 if config.exists() else 0o644)
            tmp.replace(config)
        except Exception:
            import shutil
            shutil.rmtree(root)
            raise
        print("installed")
        return
    if not root.exists() and action == "uninstall":
        print("absent")
        return
    with program.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = backup.read_bytes() if backup.exists() else b""
        if config.read_bytes() != boot_config(original, str(program)):
            raise RuntimeError("WSL configuration changed; refusing to overwrite")
        if action == "uninstall":
            if backup.exists():
                backup.replace(config)
            else:
                config.unlink()
            program.unlink()
            root.rmdir()
            print("removed")
            return
        if action == "verify":
            print("installed")
            return
        os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
        # Never trust a pre-restart interface number. Block all until resolved.
        try:
            main("block", table, "0", prefixes)
        except FileExistsError:
            return
        for _ in range(60):
            try:
                index = resolve(device)
            except ValueError:
                time.sleep(0.25)
                continue
            main("replace", table, str(index), prefixes)
            return


def main(action, table, device, prefixes):
    if not re.fullmatch("ailimit_(test|guard)_[0-9a-f]{32}", table):
        raise ValueError("invalid guard name")
    if "microsoft" not in os.uname().release.lower() or os.geteuid():
        raise RuntimeError("requires WSL root")
    networks = [ipaddress.IPv6Network(p) for p in prefixes.split(",")]
    if not networks or any(not net.prefixlen for net in networks):
        raise ValueError("invalid IPv6 policy")
    name = string(1, table)
    chain = name + string(2, "output")
    if action in ("install", "verify", "uninstall"):
        startup(action, table, device, prefixes)
        return
    if action == "resolve":
        print(resolve(device))
        return
    if action in ("delete", "busy"):
        try:
            list(exchange(message(0xa01, 5, 6, name), {6}))
        except FileNotFoundError:
            print("absent")
            return
        if pending(networks):
            print("pending")
            return
        if action == "busy":
            print("idle")
            return
    if action == "count":
        rows = list(exchange(message(0xa07, 0x301, 1, chain), {1}))
        rules = [r for r in rows if r[1] == table.encode() + b"\0" and r[2] == b"output\0"]
        if len(rules) != len(networks):
            raise RuntimeError("unexpected IPv6 rule count")
        total = 0
        for row in rules:
            expressions = [dict(fields(item)) for _, item in fields(row[4])]
            comparisons = [dict(fields(e[2])) for e in expressions if e[1] == b"cmp\0"]
            if dict(fields(comparisons[-1][3]))[1] != struct.pack("=I", int(device)):
                raise RuntimeError("unexpected tunnel index")
            counter, = [dict(fields(e[2])) for e in expressions if e[1] == b"counter\0"]
            total += struct.unpack("!Q", counter[2])[0]
        print(total)
        return
    if action in ("create", "block", "replace"):
        hook = nest(4, number(1, 3) + number(2, 0))
        commands = [message(0xa00, 0x605, 2, name),
                    message(0xa03, 0x605, 3, name + string(3, "output") + hook + string(7, "filter")),
                    ]
        index = int(device)
        if action != "block":
            socket.if_indextoname(index)
        if action == "replace":
            commands.insert(0, message(0xa02, 5, len(networks) + 4, name))
        commands.extend(message(0xa06, 0xc05, i, chain + nest(4, rule(index, net)))
                        for i, net in enumerate(networks, 4))
    elif action == "delete":
        commands = [message(0xa02, 5, 2, name)]
    else:
        raise ValueError("unknown operation")
    batch = message(16, 1, 1) + b"".join(commands) + message(17, 1, len(commands) + 2)
    list(exchange(batch, set(range(2, 2 + len(commands)))))
    if action == "delete":
        try:
            list(exchange(message(0xa01, 5, 6, name), {6}))
        except FileNotFoundError:
            print("removed")
            return
        raise RuntimeError("lab table still present")


if __name__ == "__main__":
    if "boot_args" in globals():
        startup("boot", *boot_args)
    else:
        main(*sys.argv[1:])
