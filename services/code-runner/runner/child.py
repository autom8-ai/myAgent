"""Applies per-process limits, then runs the submitted script as __main__."""

import resource
import runpy
import sys


def _limit(kind, value):
    _, hard = resource.getrlimit(kind)
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    resource.setrlimit(kind, (value, value))


def main():
    seconds, script = int(sys.argv[1]), sys.argv[2]
    if sys.platform == 'linux':
        _limit(resource.RLIMIT_CORE, 0)
        _limit(resource.RLIMIT_CPU, seconds * 2)  # CPU seconds: two CPUs at most
        _limit(resource.RLIMIT_FSIZE, 32_000_000)
        _limit(resource.RLIMIT_NOFILE, 256)
        _limit(resource.RLIMIT_NPROC, 128)  # counted per user; the container has its own uid
    sys.argv = [script]
    runpy.run_path(script, run_name='__main__')


main()
