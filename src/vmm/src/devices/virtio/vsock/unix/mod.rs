// Copyright 2018 Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//

/// This module implements the Unix Domain Sockets backend for vsock - a mediator between
/// guest-side AF_VSOCK sockets and host-side AF_UNIX sockets. The heavy lifting is performed by
/// `muxer::VsockMuxer`, a connection multiplexer that uses `super::csm::VsockConnection` for
/// handling vsock connection states.
/// Check out `muxer.rs` for a more detailed explanation of the inner workings of this backend.
mod muxer;
mod muxer_killq;
mod muxer_rxq;

use std::sync::atomic::{AtomicUsize, Ordering};

pub use muxer::VsockMuxer as VsockUnixBackend;

use crate::devices::virtio::vsock::csm::VsockConnectionBackend;

mod defs {
    /// Maximum combined number of vsock connections and host sockets waiting for CONNECT, on a
    /// process that may open enough files. See [`super::connection_limit`].
    pub const MAX_CONNECTIONS: usize = 16384;

    /// The same limit under the 2048 open files that the jailer allows by default.
    pub const DEFAULT_CONNECTIONS: usize = 1023;

    /// Open files that connections leave to the rest of the process.
    pub const RESERVED_FDS: usize = 2048 - DEFAULT_CONNECTIONS;

    /// Size of the muxer connection kill queue.
    pub const MUXER_KILLQ_SIZE: u32 = 2048;

    /// Size of the muxer RX packet queue.
    ///
    /// A full kill-queue sweep enqueues one RST per killed connection and then
    /// enqueues the response that triggered the sweep.
    pub const MUXER_RXQ_SIZE: u32 = MUXER_KILLQ_SIZE + 1;
}

/// How many connections a muxer created from now on accepts.
static CONNECTION_LIMIT: AtomicUsize = AtomicUsize::new(defs::DEFAULT_CONNECTIONS);

/// The connections that a process with this many open files (`RLIMIT_NOFILE`) can hold.
///
/// Each connection takes a file descriptor and a guest opens as many as it likes, so without this
/// it could leave the VMM none for the files that a drive update or a snapshot opens.
fn connection_limit(open_files: usize) -> usize {
    open_files
        .saturating_sub(defs::RESERVED_FDS)
        .clamp(defs::DEFAULT_CONNECTIONS, defs::MAX_CONNECTIONS)
}

/// Sizes the connection limit for this process's `RLIMIT_NOFILE`. Called once at start, because
/// the seccomp filters do not allow asking for the limit later.
pub fn set_open_file_limit(open_files: u64) {
    let open_files = usize::try_from(open_files).unwrap_or(usize::MAX);
    CONNECTION_LIMIT.store(connection_limit(open_files), Ordering::Relaxed);
}

/// Vsock backend related errors.
#[derive(Debug, thiserror::Error, displaydoc::Display)]
pub enum VsockUnixBackendError {
    /// Error registering a new epoll-listening FD: {0}
    EpollAdd(std::io::Error),
    /// Error creating an epoll FD: {0}
    EpollFdCreate(std::io::Error),
    /// The host made an invalid vsock port connection request.
    InvalidPortRequest,
    /// Error accepting a new connection from the host-side Unix socket: {0}
    UnixAccept(std::io::Error),
    /// Error binding to the host-side Unix socket: {0}
    UnixBind(std::io::Error),
    /// Error connecting to a host-side Unix socket: {0}
    UnixConnect(std::io::Error),
    /// Error reading from host-side Unix socket: {0}
    UnixRead(std::io::Error),
    /// Muxer connection limit reached.
    TooManyConnections,
}

type MuxerConnection = super::csm::VsockConnection<std::os::unix::net::UnixStream>;

impl VsockConnectionBackend for std::os::unix::net::UnixStream {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_connection_limit_leaves_files_to_the_vmm() {
        // The jailer's default keeps the upstream limit, and so does anything lower.
        for open_files in [0, 1024, 2048] {
            assert_eq!(connection_limit(open_files), 1023);
        }
        assert_eq!(connection_limit(4096), 4096 - 1025);
        assert_eq!(connection_limit(16384 + 1025), 16384);
        assert_eq!(connection_limit(usize::MAX), 16384);
    }
}
