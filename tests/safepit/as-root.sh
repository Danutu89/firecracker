#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
#
# Runs a test program as root. Its stdin is not the pipe that a CI step has: the serial console of a
# test microVM listens to a pipe, and one that is closed wakes the event loop before the guest does.
exec sudo -E sh -c 'exec "$@" </dev/null' sh "$@"
