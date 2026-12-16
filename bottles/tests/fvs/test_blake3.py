import pytest

from bottles.fvs.blake3 import hexdigest


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"", "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"),
        (b"abc", "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85"),
    ],
)
def test_blake3_known_vectors(data, expected):
    assert hexdigest(data) == expected


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (2049, "5f4d72f40d7a5f82b15ca2b2e44b1de3c2ef86c426c95c1af0b6879522563030"),
        (4097, "9b4052b38f1c5fc8b1f9ff7ac7b27cd242487b3d890d15c96a1c25b8aa0fb995"),
        (8193, "bab6c09cb8ce8cf459261398d2e7aef35700bf488116ceb94a36d0f5f1b7bc3b"),
    ],
)
def test_blake3_chunk_tree_vector(size, expected):
    data = bytes(index % 251 for index in range(size))
    assert hexdigest(data) == expected
