#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Boots microVMs with release binaries, under the jailer and the built-in seccomp filters, and
uses what the safepit patches add. Needs root, /dev/kvm and nothing outside the standard library.

    smoke.py --firecracker F --jailer J --kernel vmlinux --init init [--upstream F0] [--pci]

`--init` is init.c built statically. `--upstream` is the Firecracker release that the patches are
based on, to exchange snapshots with."""

import argparse
import contextlib
import http.client
import json
import mmap
import os
import re
import resource
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

UID = 1234
MIB = 1 << 20
PORT = 5000


class UnixConnection(http.client.HTTPConnection):
    """HTTP to the API socket."""

    def __init__(self, path):
        super().__init__("localhost", timeout=120)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Guest:
    """A vsock connection to init."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(60)
        self.sock.connect(path)
        self.sock.sendall(b"CONNECT %d\n" % PORT)
        self.stream = self.sock.makefile("r")
        if not self.stream.readline().startswith("OK "):
            raise ConnectionError("the guest does not listen yet")

    def __call__(self, line):
        self.sock.sendall(line.encode() + b"\n")
        answer = self.stream.readline()
        if not answer:
            raise ConnectionError("closed")
        return answer.strip()

    def is_closed(self):
        """Whether the other side closed the connection, or does so within a moment."""
        try:
            return self("ping x") == ""
        except (ConnectionError, OSError):
            return True

    def close(self):
        """Close both ends."""
        self.stream.close()
        self.sock.close()


class MicroVm:
    """A jailed Firecracker."""

    count = 0

    def __init__(self, options, firecracker=None):
        MicroVm.count += 1
        self.firecracker = Path(firecracker or options.firecracker).resolve()
        name = f"vm{MicroVm.count}"
        self.root = Path(options.dir) / self.firecracker.name / name / "root"
        self.log = Path(options.dir) / f"{name}.log"
        command = [options.jailer, "--id", name, "--exec-file", self.firecracker]
        command += ["--uid", UID, "--gid", UID, "--chroot-base-dir", options.dir]
        command += ["--cgroup-version", 2, "--resource-limit", "no-file=17409"]
        command += ["--", "--api-sock", "/api.sock"]
        command += ["--enable-pci"] if options.pci else []
        with open(self.log, "wb") as log:
            self.process = subprocess.Popen(
                [str(arg) for arg in command], stdin=subprocess.DEVNULL, stdout=log, stderr=log
            )
        self.wait(lambda: (self.root / "api.sock").exists())
        self.wait(lambda: self.api("GET", "/version"))

    def size(self):
        """Processors and memory. Before the drives, whose queues are limited by the processors."""
        self.api("PUT", "/machine-config", {"vcpu_count": 2, "mem_size_mib": 128})

    def wait(self, ready, seconds=120):
        """Until `ready` returns something."""
        end = time.monotonic() + seconds
        while True:
            assert self.process.poll() is None, f"Firecracker ended: {self.process.returncode}"
            with contextlib.suppress(ConnectionError, OSError):
                if result := ready():
                    return result
            assert time.monotonic() < end, "timed out"
            time.sleep(0.02)

    def api(self, method, path, body=None, status=None):
        """One request. With a `status`, the one it should fail with."""
        connection = UnixConnection(str(self.root / "api.sock"))
        connection.request(method, path, None if body is None else json.dumps(body))
        response = connection.getresponse()
        text = response.read().decode()
        connection.close()
        expected = response.status == status if status else response.status < 300
        assert expected, f"{method} {path} {body}: {response.status} {text}"
        return json.loads(text) if text else {"status": response.status}

    def file(self, name, size=0, byte=None, source=None):
        """A file in the jail."""
        path = self.root / name
        path.unlink(missing_ok=True)
        if source:
            shutil.copyfile(source, path)
        else:
            with open(path, "wb") as file:
                file.truncate(size)
                if byte is not None:
                    file.write(bytes([byte]) * size)
        os.chown(path, UID, UID)
        return path

    def drive(self, name, path, **options):
        """Configure a drive."""
        body = {"drive_id": name, "path_on_host": path, "is_root_device": False}
        self.api("PUT", f"/drives/{name}", body | {"is_read_only": False} | options)

    def patch(self, name, path, **kwargs):
        """Point a drive at another file."""
        self.api("PATCH", f"/drives/{name}", {"drive_id": name, "path_on_host": path}, **kwargs)

    def boot(self, options):
        """Start, and return the first connection to the guest."""
        self.file("vmlinux", source=options.kernel)
        self.file("initrd", source=options.initrd)
        pci = "" if options.pci else " pci=off"
        boot = {"kernel_image_path": "/vmlinux", "initrd_path": "/initrd"}
        boot["boot_args"] = f"console=ttyS0 reboot=k panic=1{pci}"
        self.api("PUT", "/boot-source", boot)
        self.api("PUT", "/vsock", {"guest_cid": 3, "uds_path": "/v.sock"})
        self.api("PUT", "/entropy", {})
        self.api("PUT", "/actions", {"action_type": "InstanceStart"})
        return self.wait(self.guest, 300)

    def guest(self):
        """A new connection to the guest."""
        return Guest(str(self.root / "v.sock"))

    def state(self, state):
        """Pause or resume."""
        self.api("PATCH", "/vm", {"state": state})

    def snapshot(self, **options):
        """Create a snapshot of a paused microVM."""
        self.api("PUT", "/snapshot/create", {"snapshot_path": "/state"} | options)

    def load(self, source, memory="memory"):
        """Continue from the files of another microVM."""
        for name in ["state", memory, *source.disks()]:
            self.file(name, source=source.root / name)
        backend = {"backend_type": "File", "backend_path": f"/{memory}"}
        body = {"snapshot_path": "/state", "mem_backend": backend, "resume_vm": True}
        self.api("PUT", "/snapshot/load", body)
        return self.wait(self.guest)

    def disks(self):
        """The names of the disk files."""
        return [path.name for path in self.root.glob("*.img")]

    def copy_memory(self, map_name, name):
        """Read guest memory from outside, where `mem_map_path` says that it is."""
        path = self.file(name)
        with open(f"/proc/{self.process.pid}/mem", "rb", 0) as memory, open(path, "wb") as file:
            for region in json.loads((self.root / map_name).read_text()):
                for done in range(0, region["size"], MIB):
                    memory.seek(region["base_host_virt_addr"] + done)
                    file.seek(region["offset"] + done)
                    file.write(memory.read(min(MIB, region["size"] - done)))

    def end(self):
        """Kill it. It has to be alive: a refused syscall would have ended it."""
        assert self.process.poll() is None, f"Firecracker ended: {self.process.returncode}"
        self.process.kill()
        self.process.wait()
        shutil.rmtree(self.root.parent)


def initramfs(init, path):
    """A cpio archive with /init alone."""
    data = Path(init).read_bytes()
    with open(path, "wb") as file:
        for name, mode, body in [(b"init", 0o100755, data), (b"TRAILER!!!", 0, b"")]:
            fields = [0, mode, 0, 0, 1, 0, len(body), 0, 0, 0, 0, len(name) + 1, 0]
            header = b"070701" + b"".join(b"%08X" % field for field in fields) + name + b"\0"
            for part in header, body:
                file.write(part + b"\0" * (-len(part) % 4))


def equal(value, expected):
    """An assertion that says what it saw."""
    assert value == expected, f"{value!r}, not {expected!r}"


def step(text):
    """What is being checked."""
    print(f"{time.monotonic() - START:7.1f}s  {text}", flush=True)


def check_disk(vm, guest, name, file):
    """Write, discard and write-zeroes on a drive that has them all."""
    path = f"/block/{name}/queue"
    assert int(guest(f"sys {path}/discard_max_bytes")) > 0
    assert int(guest(f"sys {path}/write_zeroes_max_bytes")) > 0
    for command in "discard", "zero":
        equal(guest(f"fill {name} 0 {MIB} 90"), str(MIB))
        equal(file.read_bytes()[:MIB], b"\x5a" * MIB)
        blocks = file.stat().st_blocks
        equal(guest(f"{command} {name} 65536 {MIB // 2}"), "0")
        equal(file.read_bytes()[65536 : 65536 + MIB // 2], bytes(MIB // 2))
        assert file.stat().st_blocks < blocks, f"{command} kept the space"
        equal(guest(f"read {name} 65536 65536"), "65536 bytes of 0")
        equal(guest(f"read {name} 0 65536"), "65536 bytes of 90")
    assert vm.process.poll() is None


def size_is(vm, guest, name, size):
    """Wait for the guest to see a size."""
    vm.wait(lambda: int(guest(f"sys /block/{name}/size")) * 512 == size)


def check_attach(vm, guest, drive, name):
    """A volume goes in an empty slot and comes out, twice."""
    empty = f"/empty-{drive}.img"
    for byte in 7, 8:
        volume = vm.file(f"volume-{drive}.img", 8 * MIB, byte)
        size_is(vm, guest, name, 0)
        vm.patch(drive, f"/{volume.name}")
        size_is(vm, guest, name, 8 * MIB)
        equal(guest(f"read {name} 4096 {MIB}"), f"{MIB} bytes of {byte}")
        equal(guest(f"fill {name} {4 * MIB} {MIB} 77"), str(MIB))
        # A file that is not there changes nothing.
        vm.patch(drive, "/nothing.img", status=400)
        equal(guest(f"read {name} {4 * MIB} {MIB}"), f"{MIB} bytes of 77")
        vm.patch(drive, empty)
        size_is(vm, guest, name, 0)
        equal(volume.read_bytes()[4 * MIB : 5 * MIB], b"\x4d" * MIB)


def check_arriving(vm, guest, drive, name):
    """A read waits for the piece that it touches."""
    piece = 65536
    file = vm.file("volume-late.img", 4 * MIB)
    table = vm.file("volume-late.img.arriving", 4 + 4 * (4 * MIB // piece))
    with open(table, "r+b") as opened:
        words = mmap.mmap(opened.fileno(), 0)
    struct.pack_into("=I", words, 0, piece)
    vm.patch(drive, f"/{file.name}")
    size_is(vm, guest, name, 4 * MIB)

    asked = []

    def download():
        end = time.monotonic() + 30
        while time.monotonic() < end:
            for index in range(4 * MIB // piece):
                if struct.unpack_from("=I", words, 4 + 4 * index)[0] == 3:
                    asked.append(index)
                    with open(file, "r+b") as opened:
                        opened.seek(index * piece)
                        opened.write(b"\x2a" * piece)
                    struct.pack_into("=I", words, 4 + 4 * index, 1)
                    if index == 5:
                        return
            time.sleep(0.001)

    # The guest may read other pieces first, to look for partitions.
    thread = threading.Thread(target=download)
    thread.start()
    equal(guest(f"read {name} {5 * piece} {piece}"), f"{piece} bytes of 42")
    thread.join()
    assert 5 in asked
    for index in range(4 * MIB // piece):
        struct.pack_into("=I", words, 4 + 4 * index, 1)
    vm.patch(drive, f"/empty-{drive}.img")
    size_is(vm, guest, name, 0)
    table.unlink()
    file.unlink()


def check_connections(vm, count):
    """More vsock connections at once than upstream takes, and again after all of them closed."""
    for _ in range(3):
        connections = [vm.guest() for _ in range(count)]
        for guest in connections[:: max(1, count // 16)] + connections[-1:]:
            equal(guest("ping x"), "1")
        # With the first one, and the one that asks.
        last = vm.guest()
        vm.wait(lambda: last("connections") == str(count + 2))
        for guest in connections:
            guest.close()
        vm.wait(lambda: last("connections") == "2")
        last.close()


def check_everything(options):
    """All that is new in one microVM, and in the ones that continue it."""
    vm = MicroVm(options)
    version = vm.api("GET", "/version")["firecracker_version"]
    step(f"version {version}")
    if options.version:
        equal(f"v{version}", options.version)

    vm.size()
    disk = vm.file("disk.img", 16 * MIB)
    vm.drive(
        "disk", "/disk.img", io_engine="Async", discard=True, write_zeroes=True, direct_io=True
    )
    slots = {
        "sync": {},
        "async": {"io_engine": "Async", "direct_io": True, "blk_size": 4096},
        "thread": {"num_queues": 1, "discard": True, "cache_type": "Writeback"},
        "threads": {"num_queues": 2, "io_engine": "Async", "direct_io": True, "blk_size": 4096},
    }
    for name, slot in slots.items():
        vm.file(f"empty-{name}.img")
        vm.drive(name, f"/empty-{name}.img", **slot)
    vm.file("sync.img", 16 * MIB)
    vm.drive("last", "/sync.img", discard=True, write_zeroes=True)

    guest = vm.boot(options)
    step("booted")
    assert guest("random x") != guest("random x")
    for name, file in ("vda", disk), ("vdf", vm.root / "sync.img"):
        check_disk(vm, guest, name, file)
    step("discard, write-zeroes and direct I/O")
    for name, slot in zip(["vdb", "vdc", "vdd", "vde"], slots):
        check_attach(vm, guest, slot, name)
    step("attach and detach")
    for name, slot in ("vdb", "sync"), ("vdd", "thread"):
        check_arriving(vm, guest, slot, name)
    step("a file that is still arriving")
    check_connections(vm, options.connections)
    step(f"{options.connections} vsock connections")

    # With a volume in a slot.
    vm.file("volume-async.img", 8 * MIB, 9)
    vm.patch("async", "/volume-async.img")
    size_is(vm, guest, "vdc", 8 * MIB)
    pings = int(guest("ping x"))
    vm.state("Paused")
    vm.snapshot(mem_file_path="/memory", keep_vsock_connections=True)
    vm.snapshot(mem_map_path="/map", keep_vsock_connections=True)
    vm.copy_memory("map", "copied-memory")
    vm.state("Resumed")
    equal(guest("ping x"), str(pings + 1))
    step("a snapshot that keeps the vsock connections")

    for memory in "memory", "copied-memory":
        clone = MicroVm(options)
        clone_guest = clone.load(vm, memory)
        equal(clone_guest("ping x"), "1")
        # The connections of the source are not there.
        clone.wait(lambda: clone_guest("connections") == "1")
        equal(clone_guest(f"read vdc 0 {MIB}"), f"{MIB} bytes of 9")
        check_disk(clone, clone_guest, "vda", clone.root / "disk.img")
        clone.patch("async", "/empty-async.img")
        size_is(clone, clone_guest, "vdc", 0)
        check_attach(clone, clone_guest, "async", "vdc")
        clone.end()
        step(f"a microVM from the snapshot, with {memory}")

    vm.state("Paused")
    vm.snapshot(mem_file_path="/memory")
    vm.state("Resumed")
    assert guest.is_closed(), "the connection was kept without being asked"
    equal(vm.wait(vm.guest)("ping x"), "1")
    vm.end()
    step("a snapshot that does not")


def check_upstream(options, source_binary, target_binary):
    """A snapshot of one version continues in the other, without what is new."""
    vm = MicroVm(options, source_binary)
    vm.size()
    vm.file("disk.img", 4 * MIB, 5)
    vm.file("async.img", 4 * MIB, 6)
    vm.drive("disk", "/disk.img", discard=True)
    vm.drive("async", "/async.img", io_engine="Async")
    vm.boot(options)
    vm.state("Paused")
    vm.snapshot(mem_file_path="/memory")
    clone = MicroVm(options, target_binary)
    guest = clone.load(vm)
    vm.end()
    for name, byte in ("vda", 5), ("vdb", 6):
        equal(guest(f"read {name} 0 {MIB}"), f"{MIB} bytes of {byte}")
        equal(guest(f"fill {name} 0 {MIB} 11"), str(MIB))
        equal(guest(f"read {name} 0 {MIB}"), f"{MIB} bytes of 11")
    equal(guest("discard vda 0 65536"), "0")
    equal(guest("read vda 0 65536"), "65536 bytes of 0")
    clone.end()


def main():
    """Entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in "firecracker", "jailer", "kernel", "init":
        parser.add_argument(f"--{name}", required=True, type=lambda path: Path(path).resolve())
    parser.add_argument("--upstream")
    parser.add_argument("--version", help="the version that --firecracker has to report")
    parser.add_argument("--pci", action="store_true")
    parser.add_argument("--connections", type=int, default=1200)
    options = parser.parse_args()
    resource.setrlimit(resource.RLIMIT_NOFILE, (20000, 20000))

    # Short names: the path of a socket has at most 107 bytes.
    options.dir = tempfile.mkdtemp(prefix="s", dir=os.getcwd())
    os.chmod(options.dir, 0o755)
    options.initrd = Path(options.dir) / "initrd"
    initramfs(options.init, options.initrd)
    try:
        check_everything(options)
        if options.upstream:
            check_upstream(options, options.upstream, options.firecracker)
            step("a snapshot of the upstream release continues here")
            check_upstream(options, options.firecracker, options.upstream)
            step("a snapshot from here continues in the upstream release")
    except BaseException:
        for log in sorted(Path(options.dir).glob("*.log")):
            lines = log.read_text(errors="replace").splitlines()[-60:]
            print(f"--- {log.name}", *lines, sep="\n")
        raise
    finally:
        for process in re.findall(r"\d+", " ".join(os.listdir("/proc"))):
            with contextlib.suppress(OSError):
                if os.readlink(f"/proc/{process}/root").startswith(options.dir):
                    os.kill(int(process), 9)
        shutil.rmtree(options.dir, ignore_errors=True)
    print("ok")


START = time.monotonic()
if __name__ == "__main__":
    main()
