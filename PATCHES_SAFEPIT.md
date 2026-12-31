# Firecracker v1.19.0-safepit1

Firecracker [v1.19.0](https://github.com/firecracker-microvm/firecracker/releases/tag/v1.19.0)
with ten patches for [Safepit](https://github.com/Danutu89/safepit), one commit
each. The archives have the layout of the official ones and static musl binaries
for x86_64 and aarch64. `firecracker --version`, `jailer --version` and
`GET /version` report `1.19.0-safepit1`.

Everything new is off until it is asked for, except where the table says
"always".

## Patches

| #  | What                                                                  | When                                             | Source                                                                    |
| -- | --------------------------------------------------------------------- | ------------------------------------------------ | ------------------------------------------------------------------------- |
| 1  | Random bytes from `getrandom`, not from the generator of aws-lc       | always                                           | ejc3 `d7aab0d800ab`                                                       |
| 2  | Up to 16384 vsock connections; the kill queue recovers                | always, up to what `RLIMIT_NOFILE` allows        | ejc3 `4593522e5975`, `fda73720da43`; the limit by `RLIMIT_NOFILE` is ours |
| 3  | Snapshot of the state alone, with a map of guest memory               | `mem_map_path`                                   | ejc3 `b79c86e5b306`, without `base_mem_file_path`                         |
| 4  | Drives whose file is still being downloaded                           | a `<path_on_host>.arriving` file                 | ejc3 `d8b3d61f8538`                                                       |
| 5  | A snapshot leaves the vsock connections of its microVM open           | `keep_vsock_connections`                         | ours                                                                      |
| 6  | The process stays on the kernel's global futex hash                   | always, on Linux 6.16 and later                  | ejc3 `12ae9a5c3ae4`                                                       |
| 7  | x86_64 snapshots start on an older KVM, and on Zen 4 after Zen 5      | always, for guests that boot with this build     | ejc3 `24858b19c78c`, `8811d4cc2cea`                                       |
| 8  | `POSIX_FADV_RANDOM` on backing files                                  | always, for raw images                           | ejc3 `647c8039559e`; the rule for `blk_worker` is ours                    |
| 9  | Discard with `Async`; write-zeroes; direct I/O                        | `discard`, `write_zeroes`, `direct_io`           | ours                                                                      |
| 10 | Volumes attach and detach while the microVM runs, without PCI too     | `PATCH /drives/{id}`                             | ours, on the `PATCH` of upstream                                          |

"ejc3" is [ejc3/firecracker](https://github.com/ejc3/firecracker), under
Apache-2.0 like Firecracker. The messages of the commits say what was changed on
the way. The fix for a bare resume (ejc3 `a34d51c93357`, upstream #6100) was
already in v1.19.0.

## API

All fields are optional, and `false` or absent by default.

### `PUT /drives/{id}`

| Field          | Type | Meaning                                                                                                                                     |
| -------------- | ---- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `discard`      | bool | As upstream, and now with `io_engine` `Async` too                                                                                           |
| `write_zeroes` | bool | The guest zeroes a range by deallocating it in the file. Not on read-only drives                                                            |
| `direct_io`    | bool | Opens the file with `O_DIRECT`. Raw images only. The guest gets blocks of 512 or 4096 bytes, as the file needs; a smaller `blk_size` is refused |

See [block-discard.md](docs/api_requests/block-discard.md) and
[block.md](docs/block.md#direct-io).

### Attach and detach a volume

`PATCH /drives/{id}`, with nothing needed in the guest but virtio-blk. Works with
`pci=off`.

```bash
truncate -s 0 empty.img                 # in the jail, owned by its user

# Before boot: an empty slot. The guest sees /dev/vdb with a size of 0.
curl --unix-socket api.sock -X PUT http://localhost/drives/volume1 -d '{
  "drive_id": "volume1", "path_on_host": "/empty.img",
  "is_root_device": false, "is_read_only": false,
  "io_engine": "Async", "direct_io": true, "blk_size": 4096,
  "discard": true, "write_zeroes": true
}'

# Attach. The guest gets an interrupt, and /sys/block/vdb/size becomes the size
# of the volume.
curl --unix-socket api.sock -X PATCH http://localhost/drives/volume1 \
  -d '{"drive_id": "volume1", "path_on_host": "/volume.img"}'

# Detach, after the guest unmounted it.
curl --unix-socket api.sock -X PATCH http://localhost/drives/volume1 \
  -d '{"drive_id": "volume1", "path_on_host": "/empty.img"}'
```

- The answer is `204` when the drive uses the new file. Requests in flight ended
  on the old one, and Firecracker does no more I/O there. A guest sees the new
  size shortly after.
- `400` when the file cannot be used. The drive keeps the one it has.
- Everything but the path is fixed at boot: read-only or not, `blk_size`, engine,
  `direct_io`, `num_queues`. Boot with as many slots, of each kind, as needed.
- From one volume to another always through the empty file.

The details are in [patch-block.md](docs/api_requests/patch-block.md).

### `PUT /snapshot/create`

| Field                    | Type   | Meaning                                                                                                                                                      |
| ------------------------ | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `mem_map_path`           | string | In place of `mem_file_path`: writes no memory, only a JSON array of `{base_host_virt_addr, size, offset, ...}` to a new file. Read the memory from `/proc/<pid>/mem` before resuming |
| `keep_vsock_connections` | bool   | The microVM that is saved keeps its vsock connections when it resumes. The microVMs restored from the snapshot still start without them                      |

See
[snapshot-support.md](docs/snapshotting/snapshot-support.md).

### Drives that are still arriving

No API field: Firecracker looks for `<path_on_host>.arriving` whenever it opens a
drive's file. The format of the table is in
[block-arriving.md](docs/api_requests/block-arriving.md). A piece that does not
come within 60 s fails its requests. Waiting stops the thread of the queue, which
is the VMM thread, API included, unless the drive has `num_queues`.

### vsock connections

The limit is `RLIMIT_NOFILE` less 1025, at least 1023 and at most 16384. The
jailer's default of 2048 files gives 1023, as upstream. For all 16384, start the
jailer with `--resource-limit no-file=17409`.

## Seccomp

One syscall is new in the built-in filters, for both architectures:

| Syscall     | Threads             | Allowed only with                      | Patch |
| ----------- | ------------------- | -------------------------------------- | ----- |
| `fadvise64` | `vmm`, `blk_worker` | advice equal to 1, `POSIX_FADV_RANDOM` | 8     |

- Patch 9 needs no new rule: `fallocate` was already allowed with
  `PUNCH_HOLE | KEEP_SIZE` alone, and the `io_uring` calls too. What a ring may do
  is restricted by the ring itself. `IORING_OP_FALLOCATE` is added to read, write
  and fsync only for a drive with `discard` or `write_zeroes`.
- The `prctl` of patch 6 and the `getrlimit` of patch 2 happen before the filters
  are installed.
- A custom filter (`--seccomp-filter`) made for v1.19.0 needs the `fadvise64`
  rule.

## Snapshots

The snapshot version is still `13.0.0` and the layout of the state is the same.

- Snapshots of v1.19.0 load here, for drives with either engine.
- Snapshots made here load in v1.19.0, unless they use something new. Do not load
  there a snapshot of a drive with `direct_io` or `write_zeroes`, nor one made
  with `keep_vsock_connections`: its guest would not learn that its connections
  are gone.
- Patch 7 changes what a guest sees in CPUID at boot: no shadow stacks or IBT,
  nor the instructions that Zen 5 added. A CPU template can turn them on. Guests
  from older snapshots keep what they had.

## Verified

The workflow [release-safepit.yml](.github/workflows/release-safepit.yml) runs
before anything is published:

- the unit tests of all crates on x86_64 with KVM, and those that need no KVM on
  aarch64;
- on x86_64, [smoke.py](tests/safepit/smoke.py) with the binaries of the archive,
  under the jailer and the built-in seccomp filters, with MMIO and with PCI:
  discard and write-zeroes, attach and detach on the VMM thread and on worker
  threads, an arriving file, 1200 vsock connections, both new kinds of snapshot,
  and snapshots exchanged with the official v1.19.0 in both directions.

The runners for aarch64 have no KVM. There, `smoke.py` and the other unit tests
were run on an emulated machine, with KVM, before the release.

Not tested: a snapshot of a Zen 5 host on a Zen 4 one, and the effect of any
patch on performance.

## A new release

1. Set the version with `tools/bump-version.sh`, for example `1.19.0-safepit2`.
2. Push the commit, then a tag `v<version>`. The workflow refuses a tag that is
   not the version in `Cargo.toml`.
