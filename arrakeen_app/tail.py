"""Incremental reader for append-only JSONL files."""

import json
import os
import re
import stat

CHUNK = 1 << 20
MAX_LINE = 64 << 20  # a longer line is dropped and counted as corrupt
TYPE_FIRST = re.compile(rb'\{"type":"([^"]{1,60})"')


class Tail:
    """Feeds each new complete row of one file to a callback, once.

    wanted: row types to parse. A row that begins with {"type":"x"} for another x is
    skipped without being parsed or even buffered. Rows that begin with another key are
    parsed, so the callback must still check the type.
    """

    def __init__(self, path, wanted=None):
        self.path = path
        self.wanted = wanted and frozenset(t.encode() for t in wanted)
        self.corrupt = 0
        self.id = None
        self._rewind()

    def _rewind(self):
        self.offset = 0
        self.corrupt = 0
        self._line = bytearray()
        self._checked = False  # the type test has been done for the current line
        self._skipping = False

    def read(self, on_row, on_restart=lambda: None):
        """Read what was appended. Returns False when nothing changed. Raises OSError."""
        st = os.stat(self.path)
        if not stat.S_ISREG(st.st_mode):  # opening a pipe would hang
            raise OSError("not a regular file")
        if (st.st_dev, st.st_ino) == self.id and st.st_size == self.offset:
            return False
        with open(self.path, "rb", buffering=0) as f:
            st = os.fstat(f.fileno())
            file_id = (st.st_dev, st.st_ino)
            if self.id is not None and (file_id != self.id or st.st_size < self.offset):
                self._rewind()
                on_restart()
            self.id = file_id
            f.seek(self.offset)
            # Stop at the size seen now, so a fast writer cannot keep us here.
            while self.offset < st.st_size:
                chunk = f.read(min(CHUNK, st.st_size - self.offset))
                if not chunk:
                    break
                self.offset += len(chunk)
                self._feed(chunk, on_row)
        return True

    def _feed(self, chunk, on_row):
        start = 0
        while (end := chunk.find(b"\n", start)) >= 0:
            self._hold(chunk[start:end], complete=True)
            line, skipped = self._line, self._skipping
            self._line, self._checked, self._skipping = bytearray(), False, False
            start = end + 1
            if not skipped and line.strip():
                self._parse(line, on_row)
        self._hold(chunk[start:])

    def _hold(self, piece, complete=False):
        if self._skipping:
            return
        self._line += piece
        if not self._checked and (complete or len(self._line) >= 80):
            self._checked = True
            match = self.wanted and TYPE_FIRST.match(self._line)
            self._skipping = bool(match and match[1] not in self.wanted)
        if len(self._line) > MAX_LINE:
            self.corrupt += 1
            self._skipping = True
        if self._skipping:
            self._line = bytearray()

    def _parse(self, line, on_row):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            row = None
        if isinstance(row, dict):
            on_row(row)
        else:
            self.corrupt += 1
