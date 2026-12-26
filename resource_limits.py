"""Small process-wide budgets for sign-ins and uploads."""
import asyncio
import ipaddress
import threading
import time
import os
from pathlib import Path
from starlette.responses import JSONResponse

MIB = 1024 * 1024
UPLOAD_SECONDS = 120
UPLOAD_IDLE_SECONDS = 20

def cached_file_bytes(stat_path, name):
    """Linux counts cached files as used memory, but gives them up as soon as a program needs the space."""
    try:
        for line in Path(stat_path).read_text().splitlines():
            field, _, value = line.partition(" ")
            if field == name:
                return int(value)
    except (OSError, ValueError):
        pass
    return 0

def container_memory(cgroup="/sys/fs/cgroup"):
    """Read the enforced Linux container budget, with a conservative fallback."""
    for limit_file, used_file, stat_file, cache_field in (
        ("memory.max", "memory.current", "memory.stat", "inactive_file"),
        ("memory/memory.limit_in_bytes", "memory/memory.usage_in_bytes", "memory/memory.stat", "total_inactive_file"),
    ):
        try:
            limit = int(Path(cgroup, limit_file).read_text().strip())
            used = int(Path(cgroup, used_file).read_text().strip())
            if 0 < limit < 1 << 50 and used >= 0:
                return limit, max(0, used - cached_file_bytes(Path(cgroup, stat_file), cache_field))
        except (OSError, ValueError):
            pass
    try:
        used = int(Path('/proc/self/statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE')
        return 512 * MIB, used
    except (OSError, ValueError, AttributeError, IndexError):
        return None

def capacity_for(memory_bytes):
    memory_mib = memory_bytes // MIB
    return (max(16, min(256, memory_mib // 8)) * MIB,
            max(1, min(32, memory_mib // 64)))

_memory = container_memory()
MAX_BODY_BYTES, MAX_ACTIVE_JOBS = capacity_for(_memory[0] if _memory else 512 * MIB)
MAX_JOBS = 4 * MAX_ACTIVE_JOBS  # Including the jobs that wait for a PMDB limit and do nothing meanwhile.
# JSON expands into Python objects. Reserve 10x serialized bytes plus headroom.
JSON_MEMORY_FACTOR = 10
MEMORY_HEADROOM = 64 * MIB

def visitor_key(address):
    """An IPv6 visitor can use any address of their /64 network, so count the network."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 4:
        return str(parsed)
    return str(parsed.ipv4_mapped or ipaddress.ip_network((parsed, 64), strict=False))

class RateBudget:
    """Attempts allowed per visitor and period, with a ceiling for all visitors together."""

    def __init__(self, limit=20, period=60, clock=time.monotonic, ceiling=200):
        self.limit, self.period, self.clock, self.ceiling = limit, period, clock, ceiling
        self.started, self.used, self.total = clock(), {}, 0
        self.lock = threading.Lock()

    def allow(self, visitor=''):
        with self.lock:
            now = self.clock()
            if now - self.started >= self.period:
                self.started, self.used, self.total = now, {}, 0
            if self.total >= self.ceiling or self.used.get(visitor, 0) >= self.limit:
                return False
            self.used[visitor] = self.used.get(visitor, 0) + 1
            self.total += 1
            return True

class RequestLimits:
    """Bound uploads. Every other request passes, so busy uploads never block sign-in or stopping a job.

    admit(scope) returns the account that uploads, or None to refuse. It runs before any of the body is read.
    """

    def __init__(self, app, admit, path='/migrate', max_bytes=MAX_BODY_BYTES, max_requests=2):
        self.app, self.admit, self.path = app, admit, path
        self.max_bytes, self.max_requests = max_bytes, max_requests
        self.uploading = set()
        self.reserved = 0
        self.reservation_lock = threading.Lock()

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['method'] != 'POST' or scope['path'] != self.path:
            return await self.app(scope, receive, send)
        async def reject(code, detail):
            await JSONResponse({'detail': detail}, status_code=code,
                               headers={'Cache-Control': 'no-store'})(scope, receive, send)
        owner = self.admit(scope)
        if owner is None:
            return await reject(401, 'Not authenticated with PMDB')
        # One upload per account, so a single account cannot take every slot.
        if owner in self.uploading or len(self.uploading) >= self.max_requests:
            return await reject(503, 'Server busy; retry later')
        def reserve(amount):
            with self.reservation_lock:
                memory = container_memory()
                if memory and memory[1] + (self.reserved + amount) * JSON_MEMORY_FACTOR + MEMORY_HEADROOM > memory[0]:
                    return False
                self.reserved += amount
                return True
        reserved = 0
        # Read at most the budget before FastAPI allocates the parsed JSON tree.
        self.uploading.add(owner)
        try:
            headers = dict(scope.get('headers', []))
            try:
                declared = int(headers.get(b'content-length', b'0'))
                if declared < 0:
                    raise ValueError
                if declared > self.max_bytes:
                    return await reject(413, f'Request exceeds the {self.max_bytes // MIB} MiB limit')
            except ValueError:
                return await reject(400, 'Invalid content length')
            if not reserve(declared):
                return await reject(503, 'Insufficient memory for this export; retry later or select fewer datasets')
            reserved = declared
            chunks, size = [], 0
            deadline = time.monotonic() + UPLOAD_SECONDS
            while True:
                try:
                    message = await asyncio.wait_for(receive(), max(0, min(UPLOAD_IDLE_SECONDS, deadline - time.monotonic())))
                except asyncio.TimeoutError:
                    return await reject(408, 'Request upload timed out')
                if message['type'] == 'http.disconnect':
                    return
                size += len(message.get('body', b''))
                if size > self.max_bytes:
                    return await reject(413, f'Request exceeds the {self.max_bytes // MIB} MiB limit')
                extra = max(0, size - reserved)
                if extra and not reserve(extra):
                    return await reject(503, 'Insufficient memory for this export; retry later or select fewer datasets')
                reserved += extra
                chunks.append(message)
                if not message.get('more_body', False):
                    break
            index = 0
            async def bounded_receive():
                nonlocal index
                if index < len(chunks):
                    message = chunks[index]
                    index += 1
                    return message
                return await receive()
            await self.app(scope, bounded_receive, send)
        finally:
            with self.reservation_lock:
                self.reserved -= reserved
            self.uploading.discard(owner)
