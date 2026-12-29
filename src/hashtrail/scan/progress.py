"""How far a scan is: what the progress bars of the command line and the GUI show."""

from dataclasses import dataclass

from hashtrail.units import format_duration, format_size, plural

# Opening a file takes time too, not just reading it. For the estimates, every file counts
# as this many bytes in addition to its size; otherwise many small files look too fast.
BYTES_PER_FILE_OPENED = 64 * 1024

# An estimate from the first moments would jump around wildly.
MIN_SECONDS_FOR_ESTIMATE = 2.0


@dataclass(frozen=True)
class ScanProgress:
    """A moment in a scan. First it looks at all folders, then it reads new and changed files."""

    files_seen: int = 0
    files_expected: int = 0  # as many as the catalog knew before; 0 for a first scan
    is_reading: bool = False  # False: still looking at the folders
    files_to_read: int = 0  # these four are only known once it is reading
    bytes_to_read: int = 0
    files_read: int = 0
    bytes_read: int = 0
    seconds_reading: float = 0.0
    current_file: str | None = None
    # False: files that may be duplicates are read first. True: that is done, and only the others are left. None: there is no such order.
    are_duplicates_read: bool | None = None

    @property
    def fraction(self) -> float | None:
        """How much of the current step is done, from 0 to 1. None if that can't be told."""
        if self.is_reading:
            return min(self._work_done / self._work_total, 1.0) if self._work_total else 1.0
        return min(self.files_seen / self.files_expected, 1.0) if self.files_expected else None

    @property
    def bytes_per_second(self) -> float:
        return self.bytes_read / self.seconds_reading if self.seconds_reading > 0 else 0.0

    @property
    def seconds_left(self) -> float | None:
        """Estimated time until everything is read. None if it's too early to tell."""
        if not self.is_reading or self.seconds_reading < MIN_SECONDS_FOR_ESTIMATE or self._work_done == 0:
            return None
        work_left = max(self._work_total - self._work_done, 0)
        return work_left * self.seconds_reading / self._work_done

    @property
    def step(self) -> str:
        """What the scan is doing, in words."""
        if not self.is_reading:
            return "Looking for changes"
        if self.are_duplicates_read is None:
            return "Reading new and changed files"
        if self.are_duplicates_read:
            return "Reading the rest, files of a size that no other file has"
        return "Reading files that may be duplicates first"

    @property
    def details(self) -> str:
        """How far the step is, in words, e.g. "1.2 GB of 3.4 GB, 80.0 MB/s, about 3 minutes left"."""
        if not self.is_reading:
            return f"{plural(self.files_seen, 'file')} seen"
        text = f"{format_size(self.bytes_read)} of {format_size(self.bytes_to_read)}"
        if self.seconds_left is not None:
            speed = format_size(int(self.bytes_per_second))
            text += f", {speed}/s, about {format_duration(self.seconds_left)} left"
        return text

    @property
    def _work_total(self) -> int:
        return self.bytes_to_read + self.files_to_read * BYTES_PER_FILE_OPENED

    @property
    def _work_done(self) -> int:
        return self.bytes_read + self.files_read * BYTES_PER_FILE_OPENED
