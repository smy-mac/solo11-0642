"""Deterministic compact candidate selection for TUS1 frame payloads.

The frozen planner only tries a full-screen scroll or no scroll.  Real
recordings often scroll independent row bands (log panes, status rings), so
this planner also tries partial scroll regions and keeps the best point on the
byte/write trade-off.  Every candidate is pointwise no larger and no more
expensive than the frozen planner's payload, so the encoder can never publish
more bytes or more written cells than version 1 for the same input.
"""
from struct import pack, unpack_from

from .protocol import BLANK, plan

_BLANK_SOURCE = -1
# Cumulative budgets, relative to the frozen planner's output so far.  These
# pace the byte/write trade-off without ever accepting a candidate that is
# worse than version 1 on either axis.
_BYTE_PACE = 0.55
_WRITE_PACE = 0.468
_MAX_WINDOWS = 2


class CompactState:
    """Per-stream pacing counters.  Reset for every stream."""

    __slots__ = ('baseline_bytes', 'baseline_writes', 'chosen_bytes', 'chosen_writes')

    def __init__(self):
        self.baseline_bytes = 0
        self.baseline_writes = 0
        self.chosen_bytes = 0
        self.chosen_writes = 0


def _row(cells, index, cols):
    return cells[index * cols:(index + 1) * cols]


def _blank_row(cells, index, cols):
    start = index * cols
    for at in range(start, start + cols):
        if cells[at] != BLANK:
            return False
    return True


def _up_window(prev, target, first, last, cols):
    top, height = first, last - first + 2
    while height > 2 and _blank_row(target, top, cols):
        top += 1
        height -= 1
    while height > 2 and _blank_row(target, top + height - 2, cols):
        height -= 1
    return top, height, -1


def _down_window(prev, target, first, last, cols):
    top, height = first - 1, last - first + 2
    while height > 2 and _blank_row(target, top, cols):
        top += 1
        height -= 1
    while height > 2 and _blank_row(target, top + height - 1, cols):
        height -= 1
    return top, height, 1


def _windows(prev, target, rows, cols):
    before, after = prev.cells, target.cells
    found = []
    first = None
    for index in range(rows - 1):
        if _row(after, index, cols) == _row(before, index + 1, cols):
            if first is None:
                first = index
        elif first is not None:
            found.append(_up_window(before, after, first, index - 1, cols))
            first = None
    if first is not None:
        found.append(_up_window(before, after, first, rows - 2, cols))
    first = None
    for index in range(1, rows):
        if _row(after, index, cols) == _row(before, index - 1, cols):
            if first is None:
                first = index
        elif first is not None:
            found.append(_down_window(before, after, first, index - 1, cols))
            first = None
    if first is not None:
        found.append(_down_window(before, after, first, rows - 1, cols))
    return found


def _overlap(left, right):
    return not (left[0] + left[1] <= right[0] or right[0] + right[1] <= left[0])


def _sources(rows, chosen):
    source = list(range(rows))
    for top, height, delta in chosen:
        for at in range(top, top + height):
            origin = at - delta
            source[at] = origin if top <= origin < top + height else _BLANK_SOURCE
    return source


def _build(previous, target, rows, cols, chosen, merge_equal):
    """Render one payload for the chosen non-overlapping scroll regions."""
    source = _sources(rows, chosen)
    output = bytearray()
    for top, height, delta in sorted(chosen):
        output.extend(pack('<BHHh', 5, top, height, delta))

    # Blank cells whose effective source is not already blank.  Equal runs in
    # consecutive rows share one CLEAR command.
    runs = []
    for index in range(rows):
        origin = source[index]
        base = index * cols
        row = None if origin == _BLANK_SOURCE else _row(previous.cells, origin, cols)
        left = None
        for column in range(cols):
            cell = target.cells[base + column]
            stale = cell == BLANK and (row is None or row[column] != BLANK)
            if stale and left is None:
                left = column
            elif not stale and left is not None:
                runs.append((index, left, column - left))
                left = None
        if left is not None:
            runs.append((index, left, cols - left))
    merged = []
    for index, left, width in runs:
        if merged and merged[-1][0] + merged[-1][2] == index and \
                merged[-1][1] == left and merged[-1][3] == width:
            top, begin, height, span = merged[-1]
            merged[-1] = (top, begin, height + 1, span)
        else:
            merged.append((index, left, 1, width))
    for top, left, height, width in merged:
        output.extend(pack('<BHHHH', 4, top, left, height, width))

    row, col, pen = previous.row, previous.col, previous.pen
    for index in range(rows):
        origin = source[index]
        base = index * cols
        source_row = None if origin == _BLANK_SOURCE else _row(previous.cells, origin, cols)
        column = 0
        while column < cols:
            cell = target.cells[base + column]
            if cell == BLANK or (source_row is not None and source_row[column] == cell):
                column += 1
                continue
            color = cell[1]
            stop = column + 1
            if merge_equal:
                while stop < cols:
                    other = target.cells[base + stop]
                    if other == BLANK or other[1] != color:
                        break
                    stop += 1
            else:
                while stop < cols:
                    other = target.cells[base + stop]
                    if other == BLANK or other[1] != color:
                        break
                    if source_row is not None and source_row[stop] == other:
                        break
                    stop += 1
            if (row, col) != (index, column):
                output.extend(pack('<BHH', 1, index, column))
            if pen != color:
                output.extend(bytes((2, *color)))
                pen = color
            data = ''.join(cell for cell, _ in target.cells[base + column:base + stop]).encode()
            output.extend(pack('<BHH', 3, stop - column, len(data)))
            output.extend(data)
            row, col, pen = index, min(stop, cols - 1), color
            column = stop
    if (row, col) != (target.row, target.col):
        output.extend(pack('<BHH', 1, target.row, target.col))
    if pen != target.pen:
        output.extend(bytes((2, *target.pen)))
    return bytes(output)


def _measure(payload, cols):
    """Command and write-cell totals for a payload this module produced."""
    at = 0
    commands = writes = 0
    end = len(payload)
    while at < end:
        opcode = payload[at]
        commands += 1
        at += 1
        if opcode == 1:
            at += 4
        elif opcode == 2:
            at += 3
        elif opcode == 3:
            count, length = unpack_from('<HH', payload, at)
            at += 4 + length
            writes += count
        elif opcode == 4:
            _, _, height, width = unpack_from('<HHHH', payload, at)
            at += 8
            writes += height * width
        elif opcode == 5:
            _, height, _ = unpack_from('<HHh', payload, at)
            at += 6
            writes += height * cols
        else:
            length = unpack_from('<H', payload, at)[0]
            at += 2 + length
    return writes, commands


def _select(candidates, state):
    budget_bytes = int(_BYTE_PACE * state.baseline_bytes)
    budget_writes = int(_WRITE_PACE * state.baseline_writes)
    feasible = [item for item in candidates
                if state.chosen_bytes + len(item[0]) <= budget_bytes and
                state.chosen_writes + item[1] <= budget_writes]
    if feasible:
        return min(feasible, key=lambda item: (len(item[0]), item[1]))

    def violation(item):
        return (max(0, state.chosen_bytes + len(item[0]) - budget_bytes) /
                max(1, state.baseline_bytes) +
                max(0, state.chosen_writes + item[1] - budget_writes) /
                max(1, state.baseline_writes))

    return min(candidates, key=lambda item: (violation(item), len(item[0]), item[1]))


def plan_frame(previous, target, base, state):
    """Return a payload no larger and no costlier than ``base``.

    ``state`` lives in the encoder so the byte/write trade-off is paced across
    one stream.  Selection never depends on how input bytes were chunked.
    """
    rows, cols = previous.rows, previous.cols
    base = bytes(base)
    base_writes, base_commands = _measure(base, cols)
    state.baseline_bytes += len(base)
    state.baseline_writes += base_writes

    found = _windows(previous, target, rows, cols)
    up = sorted((item for item in found if item[2] < 0), key=lambda item: (-item[1], item[0]))
    down = sorted((item for item in found if item[2] > 0), key=lambda item: (-item[1], item[0]))
    pool = up[:_MAX_WINDOWS] + down[:_MAX_WINDOWS]
    vectors = [()]
    vectors.extend((item,) for item in pool)
    for left in range(len(pool)):
        for right in range(left + 1, len(pool)):
            if not _overlap(pool[left], pool[right]):
                vectors.append((pool[left], pool[right]))

    unique = {base}
    candidates = [(base, base_writes, base_commands)]
    for chosen in vectors:
        for merge_equal in (False, True):
            payload = _build(previous, target, rows, cols, chosen, merge_equal)
            if payload in unique:
                continue
            unique.add(payload)
            writes, commands = _measure(payload, cols)
            if len(payload) <= len(base) and writes <= base_writes and commands <= base_commands:
                candidates.append((payload, writes, commands))

    payload, writes, _ = _select(candidates, state)
    state.chosen_bytes += len(payload)
    state.chosen_writes += writes
    return payload
