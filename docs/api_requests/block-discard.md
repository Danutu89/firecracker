# Block device discard and write-zeroes

Firecracker can expose virtio-blk discard support to Linux guests. When enabled,
the guest can issue discard/TRIM requests, for example through `fstrim`, and
Firecracker forwards those requests to the backing storage.

Discard is configured per virtio-block device through the `discard` field in the
`PUT /drives/{drive_id}` request. It is disabled by default.

The `write_zeroes` field does the same for write-zeroes requests, which Linux
guests issue for `BLKZEROOUT`, for example through `blkdiscard --zeroout` or when
a filesystem initializes its tables. It is disabled by default too, and
independent of `discard`. The range is deallocated in the backing storage in
both cases, whether or not the guest allowed it to be unmapped.

## Supported configuration

Discard and write-zeroes are supported for writable virtio-block devices, with
the `Sync` and the `Async` IO engine. They are not supported for:

- read-only drives;
- vhost-user block devices.

For regular backing files, Firecracker punches holes
(`FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE`). For block-device backends, the
`Sync` engine uses `BLKDISCARD` for a discard; everything else is the same
`fallocate`, which a block device turns into a write-zeroes of its own.

The `Async` engine submits the `fallocate` through `io_uring`. The ring of a
drive accepts the operation only if `discard` or `write_zeroes` is set for that
drive.

A backing file whose filesystem cannot punch holes makes a write-zeroes request
end with `VIRTIO_BLK_S_UNSUPP`; the guest then writes the zeroes itself.

## Discard alignment and drive updates

The discard alignment is measured in 512-byte sectors. Firecracker sets it to
the advertised [logical block size](../block.md#logical-block-size) divided by
the 512-byte sector size.

For a disk update, the new backend discard alignment must divide the advertised
alignment. Firecracker does not check this requirement, so the user must provide
a compatible backend. Otherwise, the backend can reject a valid guest request,
and Firecracker returns `VIRTIO_BLK_S_IOERR`. For example, replacing a regular
file with alignment `1` by a block file with 4096-byte logical sectors having
alignment `8` is invalid because `1 % 8 != 0`.

## Example configuration

```bash
curl --unix-socket ${socket} -i \
     -X PUT "http://localhost/drives/rootfs" \
     -H "accept: application/json" \
     -H "Content-Type: application/json" \
     -d "{
             \"drive_id\": \"rootfs\",
             \"path_on_host\": \"${drive_path}\",
             \"is_root_device\": true,
             \"is_read_only\": false,
             \"discard\": true,
             \"io_engine\": \"Sync\"
         }"
```

After the guest boots, Linux guests can usually issue discard requests with:

```bash
fstrim -av
```
