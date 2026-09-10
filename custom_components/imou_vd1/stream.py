"""HTTP view serving the raw DHAV video stream to authenticated clients."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .connection import dhav_keyframe_offset
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Live video is worth more than complete video. A consumer that can't
# keep up gets its oldest queued frames dropped rather than having the
# whole pipeline wait for it, because the video-worker thread is the
# only thing draining the camera socket: block it and TCP backpressure
# reaches the camera, which then keeps sending - just later and later.
# That kind of lag never recovers on its own, so the queue is bounded
# instead. The budget rides out an ordinary event-loop hiccup (roughly a
# second at VD1 bitrates) and the trim target is what a client falls
# back to once it has, deliberately well short of the budget so mild
# jitter doesn't put it straight back at the limit.
MAX_CLIENT_BACKLOG = 512 * 1024
BACKLOG_TRIM_TARGET = 128 * 1024


class _QueueSink:
    """write()/flush() sink that Broadcaster can add_client() with
    directly - it already treats sinks generically, so no changes to
    Broadcaster are needed to plug this in alongside a raw socket.

    write() runs on the video-worker thread and must never block it, so
    it only appends to a bounded deque; the run() coroutine does all the
    awaiting on the event loop, and only this one client's output stalls
    when this one client is slow."""

    def __init__(self, response: web.StreamResponse, loop: asyncio.AbstractEventLoop) -> None:
        self._response = response
        self._loop = loop
        self._lock = threading.Lock()
        self._chunks: deque[bytes] = deque()
        self._queued = 0
        self._dropped = 0
        self._closed = False
        self._wakeup = asyncio.Event()

    # -- video-worker thread side --------------------------------------

    def write(self, data: bytes) -> None:
        with self._lock:
            if self._closed:
                # Broadcaster drops any client whose write() raises,
                # which is how a finished run() unregisters itself
                # without this module having to reach into Broadcaster.
                raise RuntimeError("stream client is gone")

            self._chunks.append(data)
            self._queued += len(data)

            if self._queued > MAX_CLIENT_BACKLOG:
                self._trim_locked()

        self._loop.call_soon_threadsafe(self._wakeup.set)

    def flush(self) -> None:
        pass  # write() has already handed everything to run()

    def _drop_head_locked(self) -> None:
        dropped = self._chunks.popleft()
        self._queued -= len(dropped)
        self._dropped += len(dropped)

    def _trim_locked(self) -> None:
        # The newest keyframe still in the backlog is both the most live
        # place to restart this client and a clean one, so look for that
        # first, scanning from the newest chunk back because that's
        # where it usually is (write() trims right after appending).
        for index in reversed(range(len(self._chunks))):
            offset = dhav_keyframe_offset(self._chunks[index], newest=True)

            if offset is None:
                continue

            for _ in range(index):
                self._drop_head_locked()

            head = self._chunks[0]
            self._chunks[0] = head[offset:]
            self._queued -= offset
            self._dropped += offset
            return

        # Nothing to resync on anywhere in the backlog - a stream we
        # can't parse still has to keep flowing, so fall back to plain
        # drop-oldest. Whole chunks only: every one is a whole number of
        # transport frames, so the consumer's parser stays in sync and
        # just sees a gap.
        while self._chunks and self._queued > BACKLOG_TRIM_TARGET:
            self._drop_head_locked()

    # -- event loop side -----------------------------------------------

    def _take(self) -> bytes | None:
        with self._lock:
            if not self._chunks:
                return None

            chunks = list(self._chunks)
            self._chunks.clear()
            self._queued = 0
            dropped, self._dropped = self._dropped, 0

        if dropped:
            _LOGGER.warning(
                "Stream client fell behind, dropped %d bytes to stay live", dropped
            )

        return b"".join(chunks)

    async def run(self) -> None:
        """Writes queued bytes to the client until it goes away, at
        which point response.write() raises and that propagates to the
        view. Coalesces everything queued into a single write, so a
        burst costs one await rather than one per read off the camera."""
        while True:
            data = self._take()

            if data is None:
                self._wakeup.clear()
                # write() may have queued something between _take() and
                # clear(); re-check before sleeping or that data waits
                # for the next chunk to wake us.
                data = self._take()

                if data is None:
                    await self._wakeup.wait()
                    continue

            await self._response.write(data)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._chunks.clear()
            self._queued = 0


class ImouVd1StreamView(HomeAssistantView):
    """Serves /api/imou_vd1/stream/{entry_id} from a CameraConnection's
    Broadcaster, bridging its synchronous fan-out onto the event loop."""

    url = "/api/imou_vd1/stream/{entry_id}"
    name = "api:imou_vd1:stream"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request, entry_id: str) -> web.StreamResponse:
        conn = self._hass.data.get(DOMAIN, {}).get(entry_id)
        if conn is None:
            return web.Response(status=404)

        response = web.StreamResponse(status=200, headers={"Content-Type": "application/octet-stream"})
        await response.prepare(request)

        sink = _QueueSink(response, asyncio.get_running_loop())

        conn.broadcaster.add_client(sink)
        try:
            # run() only returns by raising: aiohttp fails the write on
            # a transport that has gone away, which is the disconnect
            # notification neither this nor cli.py's handler otherwise
            # gets. No polling needed for it.
            await sink.run()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            _LOGGER.debug("Stream client disconnected")
        finally:
            conn.broadcaster.remove_client(sink)
            sink.close()

        return response
