import math
from contextlib import closing
import struct
from dataclasses import dataclass, field
from backend import IDebugBackend, FrameStreamer, TargetStateError
from operator import itemgetter


@dataclass(frozen=True)
class Channel:
    name: str
    kind: str
    width: int
    steps: tuple

    decoder: struct.Struct = field(init=False, repr=False, compare=False, default=None)

    def __post_init__(self):
        if self.width:
            if self.kind == "float":
                code = {4: "f", 8: "d"}[self.width]
            else:
                code = {1: "B", 2: "H", 4: "I", 8: "Q"}[self.width]
                if self.kind == "signed":
                    code = code.lower()
            object.__setattr__(self, "decoder", struct.Struct("<" + code))

    def resolve(self, backend, cache):
        address, *offsets = self.steps
        for offset in offsets:
            if address not in cache:
                cache[address] = int.from_bytes(backend.read(address, 4), "little")
            if not cache[address]:
                raise ValueError("null pointer in " + self.name)
            address = cache[address] + offset
        if not 0 <= address <= 2**32 - max(1, self.width):
            raise ValueError("address overflow")
        return address

    def decode(self, data, offset=0):
        value = self.decoder.unpack_from(data, offset)[0]
        if self.kind == "float" and not math.isfinite(value):
            return None
        return value


def blocks(spans, gap, ordered=False):
    groups = []
    for start, end, channel in (spans if ordered else sorted(spans, key=itemgetter(0))):
        if groups and start <= groups[-1][1] + gap and end - groups[-1][0] <= 1024:
            group = groups[-1]
            group[1] = max(group[1], end)
            group[2].append((start, channel))
        else:
            groups.append([start, end, [(start, channel)]])
    return groups


def resolve(indexed, backend, values, cache):
    spans = []
    for index, channel in indexed:
        pos = channel.resolve(backend, cache)
        if channel.width:
            spans.append((pos, pos + channel.width, (index, channel)))
        else:
            values[index] = pos
    return spans


def layout(values, spans, gap, pointers):
    groups = blocks(spans, gap, ordered=True)
    requests = [(base, end-base) for base, end, _ in groups]
    fields = [[(index, pos-base, channel.decode)
               for pos, (index, channel) in members] for base, _, members in groups]
    return values, requests, fields, pointers


class Sampler:
    def __init__(self, channels, gap, verify=False, sequence=None):
        self.sequence = sequence
        self.gap = gap
        self.verify = verify
        self.values = [None] * len(channels)
        fixed, self.dynamic = [], []
        for i, ch in enumerate(channels):
            (fixed if len(ch.steps) == 1 else self.dynamic).append((i, ch))
        self.fixed = sorted(resolve(fixed, None, self.values, {}), key=itemgetter(0))
        self.static = None if self.dynamic else layout(self.values, self.fixed, gap, 0)

    def append_counters(self, addresses):
        # Preserve order and duplicate guard reads. Never merge through MMIO.
        values, requests, fields, _ = self.static
        for address in addresses:
            requests.append((address, 4))
            fields.append([(len(values), 0, Channel("", "unsigned", 4, (address,)).decode)])
            values.append(None)

    def sample(self, backend: IDebugBackend):
        if self.sequence is not None:
            version = backend.read(self.sequence, 4)
            if version[0] & 1:
                raise TargetStateError("sequence busy")
        cache = {}
        if self.static:
            template, requests, fields, pointers = self.static
        else:
            values = self.values.copy()
            dynamic = resolve(self.dynamic, backend, values, cache)
            spans = self.fixed + dynamic
            spans.sort(key=itemgetter(0))
            template, requests, fields, pointers = layout(values, spans, self.gap, len(cache))
        batch = getattr(backend, "read_blocks", None)
        if batch and len(requests) > 1:
            buffers = batch(requests)
        else:
            buffers = [backend.read(*request) for request in requests]
        if self.sequence is not None:
            if backend.read(self.sequence, 4) != version:
                raise TargetStateError("sequence changed")
            pointers += 2
        if self.verify:
            for address, expected in cache.items():
                if int.from_bytes(backend.read(address, 4), "little") != expected:
                    raise TargetStateError(f"pointer changed at {address:#x}")
                pointers += 1
        return self.decode(template, requests, fields, pointers, buffers)

    def frames(self, backend, count, clock, native=None):
        if native is None:
            native = callable(getattr(type(backend), "stream_frames", None))
        if native and self.static and self.sequence is None:
            stream_backend: FrameStreamer = backend
            template, requests, fields, pointers = self.static
            with closing(stream_backend.stream_frames(requests, count)) as stream:
                if len(requests) == 1 and len(template) == 1:
                    _, offset, decode = fields[0][0]
                    for buffers, now in stream:
                        (block,) = buffers
                        yield [decode(block, offset)], 1, now
                else:
                    decode = self.decode
                    for buffers, now in stream:
                        values, reads = decode(template, requests, fields, pointers, buffers)
                        yield values, reads, now
        else:
            for _ in range(count):
                yield (*self.sample(backend), clock())

    @staticmethod
    def decode(template, requests, fields, pointers, buffers):
        values = template.copy()
        if len(buffers) != len(requests):
            raise ValueError("incomplete frame")
        for data, members in zip(buffers, fields):
            for index, offset, decode in members:
                values[index] = decode(data, offset)
        return values, len(requests) + pointers


def sample(backend: IDebugBackend, channels, gap):
    return Sampler(channels, gap).sample(backend)
