"""Bounded native-producer -> async HTTP transport, independent of model choice."""
from __future__ import annotations

import queue
import time

from fastapi import HTTPException
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from .errors import ErrorCode
from .protocol import pack_frame, relay_frame
from .runtime import DISCONNECT_PROBE_SECONDS, FrameQueue, LoopSignal, check_job, set_job_phase


def framed_response(req, runtime, produce, *, size, version, headers, queue_limit,
                    heartbeat_seconds, idle_timeout):
    """Run ``produce(cancel_check)`` on the model owner. Only the sender numbers frames."""
    ready = LoopSignal()
    frames = FrameQueue(queue_limit, on_readable=ready.notify)

    def worker(cancel):
        gen = produce(cancel.is_set)
        try:
            for frame in gen:
                while not cancel.is_set():
                    try:
                        frames.put(frame, timeout=0.1)
                        set_job_phase("active")
                        break
                    except queue.Full:
                        set_job_phase("backpressure")
                check_job()  # Do not advance the generator after cancellation.
        finally:
            gen.close()

    job = runtime.submit(worker, size=size)
    job.future.add_done_callback(ready.notify)  # Also wake for failure or an empty producer.

    async def response():
        sequence = 0
        started = last_frame = last_keepalive = time.monotonic()

        def control(header):
            nonlocal sequence
            if version == 2:
                header.update(protocol_version=2, sequence=sequence)
            sequence += 1
            return pack_frame(header)

        try:
            while True:
                if await req.is_disconnected():
                    return
                # Clear before sampling BOTH sources. If completion is observed,
                # the producer can no longer enqueue: the subsequent empty read
                # certifies a drained queue. A later put/completion wakes us.
                ready.event.clear()
                finished = job.future.done()
                try:
                    raw = frames.get_nowait()
                except queue.Empty:
                    if finished:
                        break
                    now = time.monotonic()
                    remaining = last_frame + idle_timeout - now
                    if remaining <= 0:
                        job.cancel.set()
                        yield control({"error": "Stream timed out waiting for audio",
                                       "code": ErrorCode.STREAM_TIMEOUT.value, "outcome": "failed"})
                        return
                    until_beat = last_keepalive + heartbeat_seconds - now
                    if until_beat <= 0:
                        yield control({"keepalive": True})
                        last_keepalive = time.monotonic()
                        last_frame += last_keepalive - now  # Exclude downstream backpressure only.
                        continue
                    await ready.wait(min(remaining, until_beat, DISCONNECT_PROBE_SECONDS))
                    continue
                wire, failed = relay_frame(raw, version, sequence)
                sequence += 1
                yield wire
                if failed:
                    return
                last_keepalive = last_frame = time.monotonic()

            try:
                job.future.result()
            except Exception as exc:
                detail = exc.detail if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) else {}
                yield control({"error": detail.get("message", "Generation failed"),
                               "code": detail.get("code", ErrorCode.GENERATION_FAILED.value), "outcome": "failed"})
                return
            done: dict = {"done": True}
            if version == 2:
                done.update(outcome="completed", stream_seconds=time.monotonic() - started,
                            queue_peak_bytes=frames.peak_bytes, queue_wait_seconds=max(0, job.started - job.accepted))
            yield control(done)
        finally:
            job.cancel.set()

    return StreamingResponse(response(), media_type="application/octet-stream", headers=headers,
                             background=BackgroundTask(job.cancel.set))
