"""Minimal BLAKE3 hashing for validating imported FVS block files."""

_IV = (
    0x6A09E667,
    0xBB67AE85,
    0x3C6EF372,
    0xA54FF53A,
    0x510E527F,
    0x9B05688C,
    0x1F83D9AB,
    0x5BE0CD19,
)
_PERMUTATION = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)
_MASK = 0xFFFFFFFF
_CHUNK_START = 1
_CHUNK_END = 2
_PARENT = 4
_ROOT = 8
_BLOCK_LEN = 64
_CHUNK_LEN = 1024


def _rotate_right(value, count):
    return ((value >> count) | (value << (32 - count))) & _MASK


def _mix(state, a, b, c, d, x, y):
    state[a] = (state[a] + state[b] + x) & _MASK
    state[d] = _rotate_right(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & _MASK
    state[b] = _rotate_right(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b] + y) & _MASK
    state[d] = _rotate_right(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & _MASK
    state[b] = _rotate_right(state[b] ^ state[c], 7)


def _compress(cv, block_words, counter, block_len, flags):
    state = (
        list(cv)
        + list(_IV[:4])
        + [
            counter & _MASK,
            (counter >> 32) & _MASK,
            block_len,
            flags,
        ]
    )
    words = list(block_words)
    for _ in range(7):
        _mix(state, 0, 4, 8, 12, words[0], words[1])
        _mix(state, 1, 5, 9, 13, words[2], words[3])
        _mix(state, 2, 6, 10, 14, words[4], words[5])
        _mix(state, 3, 7, 11, 15, words[6], words[7])
        _mix(state, 0, 5, 10, 15, words[8], words[9])
        _mix(state, 1, 6, 11, 12, words[10], words[11])
        _mix(state, 2, 7, 8, 13, words[12], words[13])
        _mix(state, 3, 4, 9, 14, words[14], words[15])
        words = [words[i] for i in _PERMUTATION]

    return tuple(
        [state[i] ^ state[i + 8] for i in range(8)]
        + [state[i + 8] ^ cv[i] for i in range(8)]
    )


def _words(block):
    return tuple(
        int.from_bytes(block[i : i + 4].ljust(4, b"\0"), "little")
        for i in range(0, _BLOCK_LEN, 4)
    )


def _chunk_output(chunk, chunk_counter):
    blocks = [chunk[i : i + _BLOCK_LEN] for i in range(0, len(chunk), _BLOCK_LEN)] or [
        b""
    ]
    cv = _IV
    output = None
    for index, block in enumerate(blocks):
        flags = (_CHUNK_START if index == 0 else 0) | (
            _CHUNK_END if index == len(blocks) - 1 else 0
        )
        output = (cv, _words(block), chunk_counter, len(block), flags)
        if index != len(blocks) - 1:
            cv = _compress(*output)[:8]
    return output


def _chaining_value(output):
    return _compress(*output)[:8]


def _parent_output(left, right):
    return (_IV, tuple(left) + tuple(right), 0, _BLOCK_LEN, _PARENT)


def digest(data):
    """Return the 32-byte BLAKE3 digest of bytes-like input."""
    data = bytes(data)
    chunks = [data[i : i + _CHUNK_LEN] for i in range(0, len(data), _CHUNK_LEN)] or [
        b""
    ]
    stack = []
    for index, chunk in enumerate(chunks[:-1]):
        cv = _chaining_value(_chunk_output(chunk, index))
        total_chunks = index + 1
        while total_chunks & 1 == 0:
            cv = _chaining_value(_parent_output(stack.pop(), cv))
            total_chunks >>= 1
        stack.append(cv)

    output = _chunk_output(chunks[-1], len(chunks) - 1)
    while stack:
        output = _parent_output(stack.pop(), _chaining_value(output))

    root_words = _compress(*output[:-1], output[-1] | _ROOT)
    return b"".join(word.to_bytes(4, "little") for word in root_words[:8])


def hexdigest(data):
    return digest(data).hex()
