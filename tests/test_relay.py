"""Offline regression for the interleaved, bounded multi-slot relay."""
import hashlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))

import verify_baseline as baseline
from oracle import SPACE, WHITE, body, fixture, raw_header, replay
from terminal_update_stream import Decoder, Encoder, Receiver, Screen, Sender, StreamError
from terminal_update_stream.protocol import BLANK

SEEDS = {'dense': 870391, 'scroll': 870392, 'sparse': 870393}
ROWS, COLS, FRAMES = 24, 80, 48


def encode(raw):
    out = bytearray()
    writer = Encoder(out.extend)
    for at in range(0, len(raw), 16384):
        writer.feed(raw[at:at + 16384])
    writer.finish()
    return bytes(out)


def fixtures():
    """Return the three recordings as intact TUS1 plus the flipped dense tail."""
    wires = {name: encode(baseline.generate(name, seed)) for name, seed in SEEDS.items()}
    broken = bytearray(wires['dense'])
    broken[-1] ^= 1
    return wires, bytes(broken)


def oracle(wire):
    """Independent v1 playback: (screens, summary) using the package decoder."""
    screens = []
    decoder = Decoder(screens.append)
    for at in range(0, len(wire), 613):
        decoder.feed(wire[at:at + 613])
    return screens, decoder.finish()


def empty_identity(rows, cols):
    return Screen(rows, cols, (BLANK,) * (rows * cols)).identity().hex()


class Mux(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wires, cls.broken_dense = fixtures()
        cls.expected = {name: oracle(wire) for name, wire in cls.wires.items()}

    def test_round_trip_interleaved_preserves_frames_and_results(self):
        scroll = self.wires['scroll']
        sparse = self.wires['sparse']
        out = bytearray()

        def write(data):
            out.extend(data)
            return len(data)

        sender = Sender(write, [3, 9])
        receiver_results, screens = [], {3: [], 9: []}
        receiver = Receiver(lambda slot, result: receiver_results.append((slot, result)),
                            {3: screens[3].append, 9: screens[9].append})
        sources = {3: [scroll, sparse], 9: []}
        # Empty recording on slot 9 opens and ends with explicit dimensions.
        sender.begin(9, 2, 2)
        sender.end(9)
        state = {3: 0, 9: None}
        consumed = 0

        def pump():
            nonlocal consumed
            while consumed < len(out):
                take = min(16384, len(out) - consumed)
                receiver.feed(bytes(out[consumed:consumed + take]))
                consumed += take

        for index, wire in enumerate(sources[3]):
            sender.begin(3)
            at = 0
            while at < len(wire):
                accepted = sender.feed(3, wire[at:at + 257])
                at += accepted
                sender.step(97)
                pump()
            sender.end(3)
        sender.close()
        while not sender.finished:
            sender.step(97)
            pump()
        summary = receiver.finish()
        self.assertEqual(summary['recordings'], 3)
        self.assertEqual([result['slot'] for _, result in receiver_results], [9, 3, 3])
        self.assertEqual(receiver_results[0][1]['frames'], 0)
        self.assertEqual(receiver_results[0][1]['final_screen_sha256'], empty_identity(2, 2))
        self.assertEqual(screens[3], self.expected['scroll'][0] + self.expected['sparse'][0])
        self.assertEqual(receiver_results[1][1]['final_screen_sha256'],
                         self.expected['scroll'][1]['final_screen_sha256'])
        self.assertEqual(receiver_results[2][1]['final_screen_sha256'],
                         self.expected['sparse'][1]['final_screen_sha256'])

    def test_every_split_and_byte_sized_feed(self):
        first = fixture(1, 3, [(bytes.fromhex('020100010301000200c3a9'),
                                body([[('é', (1, 0, 1)), SPACE, SPACE]], (0, 1), (1, 0, 1)))])
        second = fixture(2, 2, [(b'', body([[SPACE] * 2] * 2, (0, 0), WHITE))])
        out = bytearray()
        sender = Sender(lambda data: (out.extend(data), len(data))[1], [0, 1])
        for slot, wire in ((1, first), (0, second)):
            at = 0
            while at < len(wire):
                at += sender.feed(slot, wire[at:at + 1])
                sender.step(1)
            sender.end(slot)
        sender.close()
        while not sender.finished:
            sender.step(1)
        for chunk in (1, 2, 3, 5, 17, 1000, len(out)):
            results, screens = [], []
            receiver = Receiver(lambda slot, result: results.append(result), {1: screens.append})
            for at in range(0, len(out), chunk):
                receiver.feed(out[at:at + chunk])
            receiver.finish()
            self.assertEqual([result['status'] for result in results], ['ok', 'ok'])
            self.assertEqual(screens[0].cells, (('é', (1, 0, 1)), SPACE, SPACE))

    def test_stall_accepts_nothing_then_resumes_without_loss(self):
        wire = self.wires['sparse']
        out = bytearray()
        allow = [False]
        calls = [0]

        def write(data):
            calls[0] += 1
            if not allow[0]:
                return 0
            take = min(len(data), 33)
            out.extend(data[:take])
            return take

        sender = Sender(write, [4])
        sender.begin(4)
        # Explicit stalled state: step reports no progress, feed takes nothing.
        self.assertEqual(sender.step(64), 0)
        self.assertEqual(sender.feed(4, wire[:100]), 0)
        self.assertEqual(sender.wanted(4), 0)
        self.assertEqual(sender.staged(4), 0)
        allow[0] = True
        accepted = 0
        receiver = Receiver()
        consumed = 0
        ended = False
        while not ended:
            if accepted < len(wire):
                accepted += sender.feed(4, wire[accepted:accepted + 100])
            sender.step(64)
            while consumed < len(out):
                take = min(4096, len(out) - consumed)
                receiver.feed(bytes(out[consumed:consumed + take]))
                consumed += take
            if accepted == len(wire):
                sender.end(4)
                ended = True
        sender.close()
        while not sender.finished:
            sender.step(64)
            while consumed < len(out):
                take = min(4096, len(out) - consumed)
                receiver.feed(bytes(out[consumed:consumed + take]))
                consumed += take
        summary = receiver.finish()
        self.assertEqual(summary['results'][0]['status'], 'ok')
        self.assertEqual(summary['results'][0]['frames'], FRAMES)
        self.assertEqual(summary['results'][0]['final_screen_sha256'],
                         self.expected['sparse'][1]['final_screen_sha256'])

    def test_bad_recording_isolated_and_later_recording_restarts(self):
        out = bytearray()
        sender = Sender(lambda data: (out.extend(data), len(data))[1], [0, 1])
        results, screens = [], []
        receiver = Receiver(lambda slot, result: results.append(result), {0: screens.append})
        # Slot 0: broken dense (bad trailer) then intact sparse in the same slot.
        sender.begin(0)
        at = 0
        while at < len(self.broken_dense):
            at += sender.feed(0, self.broken_dense[at:at + 4096])
            sender.step(4096)
        sender.end(0)
        # Slot 1: healthy scroll interleaved while dense is still unfinished.
        sender.begin(1)
        at = 0
        while at < len(self.wires['scroll']):
            at += sender.feed(1, self.wires['scroll'][at:at + 4096])
            sender.step(4096)
        sender.end(1)
        while not sender._slots[0].queued() == 0 or not sender._slots[1].queued() == 0:
            if sender.step(4096) == 0:
                break
        # Hand off sparse to slot 0 after the failure.
        sender.begin(0)
        at = 0
        while at < len(self.wires['sparse']):
            at += sender.feed(0, self.wires['sparse'][at:at + 4096])
            sender.step(4096)
        sender.end(0)
        sender.close()
        while not sender.finished:
            sender.step(4096)
        results, screens = [], {0: [], 1: []}
        receiver = Receiver(lambda slot, result: results.append(result),
                            {0: screens[0].append, 1: screens[1].append})
        for at in range(0, len(out), 2048):
            receiver.feed(out[at:at + 2048])
        receiver.finish()
        self.assertEqual(len(results), 3)
        by_status = {(item['slot'], item['status']): item for item in results}
        self.assertIn((1, 'ok'), by_status)
        self.assertIn((0, 'error'), by_status)
        failed = by_status[(0, 'error')]
        self.assertEqual((failed['error'], failed['offset']), ('tail_digest', 734211))
        successful = [item for item in results if item['slot'] == 0 and item['status'] == 'ok']
        self.assertEqual(len(successful), 1)
        self.assertEqual(successful[0]['final_screen_sha256'],
                         self.expected['sparse'][1]['final_screen_sha256'])
        # The 48 legal dense frames stay delivered; the bad frame never arrives.
        self.assertEqual(screens[0][:FRAMES], self.expected['dense'][0])
        self.assertEqual(len(self.expected['dense'][0]), FRAMES)

    def test_empty_recording_two_in_a_row_and_zero_byte_handoff(self):
        out = bytearray()
        sender = Sender(lambda data: (out.extend(data), len(data))[1], [7])
        for rows, cols in ((1, 1), (3, 2)):
            sender.begin(7, rows, cols)
            sender.end(7)
        sender.close()
        while not sender.finished:
            sender.step(64)
        results = []
        receiver = Receiver(lambda slot, result: results.append(result), {7: None})
        receiver.feed(out)
        receiver.finish()
        self.assertEqual([result['frames'] for result in results], [0, 0])
        self.assertEqual(results[0]['final_screen_sha256'], empty_identity(1, 1))
        self.assertEqual(results[1]['final_screen_sha256'], empty_identity(3, 2))

    def test_outer_corruption_is_rejected_and_never_misdelivers(self):
        wire = fixture(1, 3, [(b'', body([[SPACE] * 3], (0, 0), WHITE))])
        good = bytearray()
        sender = Sender(lambda data: (good.extend(data), len(data))[1], [0, 1])
        for slot in (0, 1):
            sender.begin(slot, 1, 3)
            sender.end(slot)
        sender.close()
        while not sender.finished:
            sender.step(64)

        def reject(stream, code):
            receiver = Receiver()
            with self.assertRaises(StreamError) as caught:
                for at in range(0, len(stream), 3):
                    receiver.feed(stream[at:at + 3])
            self.assertEqual(caught.exception.code, code)

        reject(b'XXXX' + bytes(good[4:]), 'relay_magic')
        # Unknown slot id in a chunk head.
        broken = bytearray(good)
        broken[8] = 99
        reject(bytes(broken), 'relay_slot')
        # Truncated common stream: feed accepts a prefix, finish refuses it.
        receiver = Receiver()
        receiver.feed(bytes(good[:-33]))
        with self.assertRaises(StreamError) as caught:
            receiver.finish()
        self.assertEqual(caught.exception.code, 'relay_truncated')
        # Trailer digest mismatch.
        broken = bytearray(good)
        broken[-1] ^= 1
        reject(bytes(broken), 'relay_digest')
        # Trailing bytes after the trailer.
        reject(bytes(good) + b'!', 'relay_trailing')

    def test_chunk_crc_failure_is_a_recording_error_and_slot_continues(self):
        wire = fixture(1, 3, [(b'', body([[SPACE] * 3], (0, 0), WHITE))])
        out = bytearray()
        sender = Sender(lambda data: (out.extend(data), len(data))[1], [5])
        sender.begin(5)
        at = 0
        while at < len(wire):
            at += sender.feed(5, wire[at:at + 4])
            sender.step(64)
        sender.end(5)
        sender.close()
        while not sender.finished:
            sender.step(64)
        # Flip one payload byte inside the (single) chunk.
        broken = bytearray(out)
        head = 6
        length = int.from_bytes(broken[head + 7:head + 11], 'little')
        broken[head + 11 + length // 2] ^= 0x40
        # Repair the outer trailer digest so only the chunk CRC is wrong.
        body_end = len(broken) - 33
        digest_offset = body_end + 1
        broken[digest_offset:] = hashlib.sha256(bytes(broken[:body_end])).digest()
        results = []
        receiver = Receiver(lambda slot, result: results.append(result), {5: None})
        receiver.feed(bytes(broken))
        receiver.finish()
        self.assertEqual(results[0]['status'], 'error')
        self.assertEqual(results[0]['error'], 'relay_crc')
        self.assertEqual(results[0]['offset'], 0)

    def test_cross_chunk_error_offset_counts_from_recording_head(self):
        wire = self.wires['dense']
        out = bytearray()
        sender = Sender(lambda data: (out.extend(data), len(data))[1], [0])
        sender.begin(0)
        at = 0
        while at < len(wire):
            at += sender.feed(0, wire[at:at + 5000])
            sender.step(100000)
        sender.end(0)
        sender.close()
        while not sender.finished:
            sender.step(100000)
        broken = bytearray(out)
        # Second chunk starts after the first 16369-byte payload plus its head/CRC.
        second_head = 6 + 15 + 16369
        self.assertEqual(int.from_bytes(broken[second_head + 7:second_head + 11], 'little'), 16369)
        broken[second_head + 11 + 10] ^= 0x55
        body_end = len(broken) - 33
        broken[body_end + 1:] = hashlib.sha256(bytes(broken[:body_end])).digest()
        results = []
        receiver = Receiver(lambda slot, result: results.append(result), {0: None})
        receiver.feed(bytes(broken))
        receiver.finish()
        self.assertEqual((results[0]['status'], results[0]['error'], results[0]['offset']),
                         ('error', 'relay_crc', 16369))

    def test_empty_recording_crc_failure_is_not_reported_as_success(self):
        out = bytearray()
        sender = Sender(lambda data: (out.extend(data), len(data))[1], [0])
        sender.begin(0, 2, 2)
        sender.end(0)
        sender.close()
        while not sender.finished:
            sender.step(64)
        broken = bytearray(out)
        # The single zero-length chunk: tag at 6, head to 17, then the CRC.
        broken[17] ^= 0x01
        body_end = len(broken) - 33
        broken[body_end + 1:] = hashlib.sha256(bytes(broken[:body_end])).digest()
        results = []
        receiver = Receiver(lambda slot, result: results.append(result), {0: None})
        receiver.feed(bytes(broken))
        receiver.finish()
        self.assertEqual((results[0]['status'], results[0]['error'], results[0]['offset']),
                         ('error', 'relay_crc', 0))

    def test_result_reported_before_other_slot_or_stream_finish(self):
        out = bytearray()
        sender = Sender(lambda data: (out.extend(data), len(data))[1], [0, 1])
        sender.begin(0, 1, 1)
        sender.end(0)
        sender.step(64)
        sender.step(64)
        # The mux stream is still open (slot 1 has not begun); the empty
        # recording on slot 0 must already be reported.
        results = []
        receiver = Receiver(lambda slot, result: results.append(result), {0: None})
        receiver.feed(bytes(out))
        self.assertEqual(len(results), 1)
        self.assertEqual((results[0]['slot'], results[0]['frames']), (0, 0))
        self.assertFalse(receiver._done)

    def test_v1_regression_unchanged(self):
        payload = self.wires['dense']
        screens, summary = oracle(payload)
        self.assertEqual(len(screens), FRAMES)
        self.assertEqual(summary['frames'], FRAMES)
        self.assertEqual(replay(self.wires['scroll'])[0],
                         raw_header(ROWS, COLS) + b''.join(s.body() for s in self.expected['scroll'][0]))


class Benchmark(unittest.TestCase):
    """The two required schedules; also proof the byte budget holds."""

    def schedule(self, step_limit, feed_cap, write_cap, stall_every):
        wires, broken_dense = fixtures()
        source_total = len(broken_dense) + len(wires['scroll']) + len(wires['sparse'])
        out = bytearray()
        calls = [0]

        def write(data):
            calls[0] += 1
            if stall_every and calls[0] % stall_every == 0:
                return 0
            take = min(len(data), write_cap)
            out.extend(data[:take])
            return take

        sender = Sender(write, [0, 1])
        results = []
        screens = {0: [], 1: []}
        receiver = Receiver(lambda slot, result: results.append((slot, result)),
                            {0: screens[0].append, 1: screens[1].append})
        queue = {0: [broken_dense, wires['sparse']], 1: [wires['scroll']]}
        pos = {0: 0, 1: 0}
        index = {0: 0, 1: 0}
        openr = {0: True, 1: True}
        scroll_ended = [False]
        scroll_ok = [False]
        consumed = [0]

        def pump():
            while consumed[0] < len(out):
                take = min(16384, len(out) - consumed[0])
                receiver.feed(bytes(out[consumed[0]:consumed[0] + take]))
                consumed[0] += take

        for _ in range(400000):
            for slot in (0, 1):
                if not openr[slot]:
                    continue
                if slot == 0 and index[0] == 0 and scroll_ended[0] and not scroll_ok[0]:
                    continue        # pause dense until scroll is fully acknowledged
                wire = queue[slot][index[slot]]
                if pos[slot] < len(wire):
                    pos[slot] += sender.feed(slot, wire[pos[slot]:pos[slot] + feed_cap])
                else:
                    sender.end(slot)
                    openr[slot] = False
                    if slot == 1:
                        scroll_ended[0] = True
            sender.step(step_limit)
            pump()
            if not scroll_ok[0] and any(slot == 1 and info.get('status') == 'ok'
                                        for slot, info in results):
                scroll_ok[0] = True
            if not openr[0] and index[0] == 0 and any(
                    slot == 0 and info.get('status') == 'error' for slot, info in results):
                index[0] = 1
                pos[0] = 0
                openr[0] = True
            if (index[0] == 1 and not openr[0] and not openr[1]
                    and all(part.queued() == 0 and not part.staged
                            for part in sender._slots.values())):
                break
        sender.close()
        while not sender.finished:
            sender.step(step_limit)
            pump()
        receiver.finish()
        return len(out), source_total, results, screens

    def test_dense_scroll_interleave_budget(self):
        total, source, results, screens = self.schedule(16384, 257, 16384, 0)
        self.assertLessEqual(total - source, 24576)
        self.assertEqual([slot for slot, _ in results], [1, 0, 0])
        self.assertEqual((results[0][1]['status'], results[0][1]['frames']), ('ok', 48))
        self.assertEqual((results[1][1]['status'], results[1][1]['error'], results[1][1]['offset']),
                         ('error', 'tail_digest', 734211))
        self.assertEqual((results[2][1]['status'], results[2][1]['frames']), ('ok', 48))
        self.assertEqual(len(screens[1]), 48)
        # 48 legal dense frames stay usable, then sparse replays 48 more.
        self.assertEqual(len(screens[0]), 96)

    def test_zero_progress_then_seventeen_byte_resume(self):
        total, source, results, screens = self.schedule(17, 257, 17, 7)
        self.assertLessEqual(total - source, 24576)
        self.assertEqual([slot for slot, _ in results], [1, 0, 0])
        self.assertEqual((results[0][1]['status'], results[0][1]['frames']), ('ok', 48))
        self.assertEqual((results[1][1]['error'], results[1][1]['offset']),
                         ('tail_digest', 734211))
        self.assertEqual((results[2][1]['status'], results[2][1]['frames']), ('ok', 48))
        self.assertEqual(len(screens[1]), 48)
        self.assertEqual(len(screens[0]), 96)


if __name__ == '__main__':
    unittest.main()
