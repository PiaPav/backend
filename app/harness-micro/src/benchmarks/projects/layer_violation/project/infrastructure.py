"""Receipt adapter.

Infrastructure may import domain but must not import application.
"""

from application import receipt_line


def write_receipt(stream, cents: int) -> None:
    stream.write(receipt_line(cents) + "\n")
