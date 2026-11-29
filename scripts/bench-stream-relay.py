"""Offline handoff benchmark: model-owner yield -> API response iterator.

Run with backend/venv/bin/python scripts/bench-stream-relay.py. No sockets,
model loads, speech synthesis, token files, or Chrome profile required.
"""
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from fastapi import FastAPI
from fastapi.routing import APIRoute
from open_tts.api import StreamBatchRequest, register_routes
from open_tts.coordinator import coordinator
from open_tts.protocol import pack_frame, unpack_frames
from open_tts.runtime import ModelRuntime


class Connected:
    async def is_disconnected(self):
        return False


async def measure():
    app = FastAPI()
    app.state.runtime = ModelRuntime()
    register_routes(app)
    route = next(r.endpoint for r in app.routes
                         if isinstance(r, APIRoute) and r.path == '/v1/synthesize-stream-batch')
    payload = bytes(96000)  # typical packet size; transport fixture, not model output
    count = 96
    sent, lag = [], []

    def frames(*args, **kwargs):
        for i in range(count):
            raw = pack_frame({'index': 0, 'packet': i}, payload)
            time.sleep(0.003)  # paced producer; not part of the measured handoff
            sent.append(time.perf_counter_ns())
            yield raw
        yield pack_frame({'index': 0, 'final': True})

    try:
        with patch.object(coordinator, 'stream_batch_frames', frames):
            response = await route(StreamBatchRequest(texts=['Fixture'], protocol_version=2), Connected())
            headers = []
            async for chunk in response.body_iterator:
                received = time.perf_counter_ns()
                decoded, rest = unpack_frames(chunk)
                assert len(decoded) == 1 and not rest
                header, audio = decoded[0]
                assert header['sequence'] == len(headers) and header['protocol_version'] == 2
                headers.append(header)
                if 'packet' in header:
                    i = header['packet']
                    assert i == len(lag) and audio == payload
                    lag.append((received - sent[i]) / 1e6)
            assert len(lag) == count and headers[-2]['final'] and headers[-1]['outcome'] == 'completed'
    finally:
        assert app.state.runtime.shutdown(timeout=5), 'owner did not terminate'
    return {'frames': count, 'payload_bytes_each': len(payload), 'p50_ms': round(statistics.median(lag), 4),
            'p95_ms': round(statistics.quantiles(lag, n=100, method='inclusive')[94], 4)}


if __name__ == '__main__':
    print(json.dumps(asyncio.run(measure())))
