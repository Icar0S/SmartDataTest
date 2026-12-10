"""Checks made on an uploaded file before pandas loads it.

The upload limit (MAX_UPLOAD_MB) counts the bytes received, which for Parquet
and XLSX are compressed. Both expand when read: a file of a few megabytes can
describe gigabytes of cells, and pandas loads it whole before any row limit is
applied. The container has 3 GB, so one such file took the backend down for
everybody. These checks read only the file's own metadata (the Parquet footer,
the XLSX zip directory) and refuse it before it is decompressed.
"""

from __future__ import annotations

import os
import zipfile
from pathlib import Path


class DatasetTooLarge(ValueError):
    """The file would be too big once loaded. The message is safe to show."""


def max_expanded_bytes() -> int:
    return int(os.getenv("MAX_EXPANDED_MB", "300")) * 1024 * 1024


def check_parquet(path: Path, max_rows: int | None = None) -> None:
    """Refuse a Parquet file whose rows or uncompressed size exceed the limits."""
    import pyarrow.parquet as pq  # pylint: disable=import-outside-toplevel

    try:
        metadata = pq.ParquetFile(path).metadata
    except Exception as exc:  # pylint: disable=broad-exception-caught
        raise DatasetTooLarge("Arquivo Parquet inválido ou corrompido.") from exc
    if max_rows is not None and metadata.num_rows > max_rows:
        raise DatasetTooLarge(
            f"O arquivo tem {metadata.num_rows} linhas; o máximo é {max_rows}."
        )
    expanded = sum(metadata.row_group(i).total_byte_size for i in range(metadata.num_row_groups))
    if expanded > max_expanded_bytes():
        raise DatasetTooLarge("O arquivo Parquet é grande demais depois de descomprimido.")


def check_xlsx(path: Path) -> None:
    """Refuse an XLSX (a zip) whose contents are too big once decompressed."""
    try:
        with zipfile.ZipFile(path) as archive:
            expanded = sum(info.file_size for info in archive.infolist())
    except zipfile.BadZipFile as exc:
        raise DatasetTooLarge("Arquivo XLSX inválido ou corrompido.") from exc
    if expanded > max_expanded_bytes():
        raise DatasetTooLarge("O arquivo XLSX é grande demais depois de descomprimido.")


def check_before_reading(path: Path, max_rows: int | None = None) -> None:
    """Apply the check that fits *path*'s extension; other types need none."""
    suffix = Path(path).suffix.lower()
    if suffix == ".parquet":
        check_parquet(path, max_rows)
    elif suffix in (".xlsx", ".xlsm"):
        check_xlsx(path)
