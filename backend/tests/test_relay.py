"""Transport contracts: wake on producer progress, preserve framed audio."""
import asyncio
import threading
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from open_tts.api import StreamBatchRequest, register_routes
from open_tts.coordinator import coordinator
from open_tts.protocol import pack_frame, unpack_frames
from open_tts.runtime import ModelRuntime, await_job


@pytest.mark.parametrize('kind', ['stream', 'job'])
def test_handoff_does_not_need_a_polling_sleep(kind):
    # Force an empty interval, then release from an independent loop callback.
    # No tight machine-dependent latency bound, and no real model/server.
    gate = threading.Event()
    runtime = ModelRuntime()
    packet = pack_frame({'index': 0}, b'sample')

    def frames(*args, **kwargs):
        assert gate.wait(2)
        yield packet
        yield pack_frame({'index': 0, 'final': True})

    class Connected:
        async def is_disconnected(self):
            return False

    async def check():
        loop = asyncio.get_running_loop()
        loop.call_later(0.03, gate.set)
        if kind == 'job':
            assert await await_job(runtime.submit(lambda cancel: gate.wait(2)), Connected(), timeout=2)
        else:
            app = FastAPI()
            app.state.runtime = runtime
            register_routes(app)
            endpoint = next(r.endpoint for r in app.routes
                            if isinstance(r, APIRoute) and r.path == '/v1/synthesize-stream-batch')
            with patch.object(coordinator, 'stream_batch_frames', frames):
                response = await endpoint(StreamBatchRequest.model_validate({'texts': ['Fixture']}), Connected())
                chunks = [chunk async for chunk in response.body_iterator]
            assert chunks == [packet, pack_frame({'index': 0, 'final': True}), pack_frame({'done': True})]

    try:
        with patch('asyncio.sleep', side_effect=AssertionError('fixed polling sleep')):
            asyncio.run(check())
    finally:
        gate.set()
        assert runtime.shutdown(timeout=3)


def test_relay_inspects_exactly_one_frame_and_preserves_payload():
    from open_tts.protocol import relay_frame
    payload = bytes(range(256)) * 400
    header = {'index': 0, 'note': 'été 😀'}
    raw = pack_frame(header, payload)
    v1, failed = relay_frame(raw, 1, 19)
    assert v1 is raw and not failed
    v2, failed = relay_frame(raw, 2, 19)
    assert unpack_frames(v2) == ([(dict(header, protocol_version=2, sequence=19), payload)], b'')
    assert not failed
    assert relay_frame(pack_frame({'error': 'stopped'}), 2, 20)[1]
    for bad in [raw[:-1], raw + raw, b'']:
        with pytest.raises(ValueError):
            relay_frame(bad, 2, 19)
