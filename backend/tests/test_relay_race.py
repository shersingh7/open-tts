"""Race: the producer can finish between an empty probe and inspecting the future."""
import asyncio
import queue
import threading
from unittest.mock import patch

import pytest
from open_tts import streaming
from open_tts.protocol import pack_frame, unpack_frames
from open_tts.runtime import FrameQueue, ModelRuntime


@pytest.mark.parametrize('fail', [False, True])
def test_final_put_wins_over_empty_probe(fail):
    release, published = threading.Event(), threading.Event()

    class RacingQueue(FrameQueue):
        held = False

        def get_nowait(self):
            try:
                return super().get_nowait()
            except queue.Empty:
                if not self.held:
                    self.held = True
                    release.set()
                    assert published.wait(2)  # Empty snapshot; producer has since put and terminated.
                raise

    class Runtime(ModelRuntime):
        def submit(self, *args, **kwargs):
            job = super().submit(*args, **kwargs)
            job.future.add_done_callback(lambda _: published.set())
            return job

    class Request:
        async def is_disconnected(self):
            return False

    def produce(cancel_check):
        assert release.wait(2)
        yield pack_frame({'index': 0}, b'audio')
        if fail:
            raise RuntimeError('test failure')
        yield pack_frame({'index': 0, 'final': True})

    async def exercise(runtime):
        with patch.object(streaming, 'FrameQueue', RacingQueue):
            response = streaming.framed_response(Request(), runtime, produce, size=1, version=2,
                          headers={}, queue_limit=3, heartbeat_seconds=2, idle_timeout=3)
            chunks = []
            async for chunk in response.body_iterator:
                assert isinstance(chunk, bytes)
                chunks.append(chunk)
            frames, tail = unpack_frames(b''.join(chunks))
            assert not tail and frames[0][1] == b'audio'
            assert [h['sequence'] for h, _ in frames] == list(range(len(frames)))
            if fail:
                assert len(frames) == 2 and frames[-1][0]['outcome'] == 'failed'
                assert all('done' not in h for h, _ in frames)
            else:
                assert len(frames) == 3 and frames[1][0]['final'] and frames[-1][0]['done']

    runtime = Runtime()
    try:
        asyncio.run(exercise(runtime))
    finally:
        release.set()
        assert runtime.shutdown(timeout=3)
