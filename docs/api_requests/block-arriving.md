# Drives whose file is still arriving

A microVM can start, or be restored from a snapshot, while another process still
downloads the file of one of its drives. Requests of the guest wait for the
pieces they touch, so neither vhost-user-blk nor a second block device is
needed.

There is no API field for it. Firecracker looks for a table beside the file, at
the drive's `path_on_host` with `.arriving` added, whenever it opens the file:
on `PUT /drives/{drive_id}`, on `PATCH /drives/{drive_id}` with a new path and
on `PUT /snapshot/load`. A file without a table is whole.

## The table

32-bit words in the host's byte order:

- word 0: the size of a piece in bytes;
- word `1 + n`: the state of piece `n` of the file.

| State | Name    | Meaning                                     | Set by                |
| ----- | ------- | ------------------------------------------- | --------------------- |
| 0     | missing | nobody has asked for the piece              | the downloader        |
| 1     | present | the piece is in the file                    | the downloader        |
| 2     | failed  | the piece will not come                     | either                |
| 3     | wanted  | missing, and a request of the guest waits   | Firecracker           |

The downloader

1. creates the disk file at its full size, then the table beside it, both
   writable by the user that Firecracker runs as;
1. fills a piece while its state is missing or wanted, wanted ones first;
1. then stores present, and never writes the piece again. It stores failed if it
   gives up on the piece.

It may wake the waiters of the word (`FUTEX_WAKE` on a shared mapping).
Otherwise a waiting request sees the new state within 2 ms. The state is in the
file alone, so a downloader that is restarted, or replaced by another process,
goes on where the table says.

The table may be removed once every piece is present. Firecracker keeps its
mapping until the drive is closed or its path is updated.

## What the guest sees

Reads, writes, discards and write-zeroes requests wait until every piece they
touch is present, so nothing overwrites what the guest has written. A request
for a failed piece gets an I/O error. A piece that does not arrive within 60 s
is marked failed, and fails its request and all later ones.

A request waits on the thread that processes its queue. Without `num_queues`
that is the VMM thread, and the API does not answer in the meantime. Set
[`num_queues`](../block.md#threaded-mode-and-multiqueue) on a drive whose file
may arrive late. Pausing the microVM for a snapshot still waits for the requests
under way.
