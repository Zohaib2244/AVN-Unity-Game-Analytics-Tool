"""Estimate game sizes from their share of the rows in shared monthly parts."""


def totals(records):
    return records.query(
        """SELECT sum(bytes_on_disk) AS bytes_on_disk, sum(data_compressed_bytes)
                  AS data_compressed_bytes, sum(data_uncompressed_bytes)
                  AS data_uncompressed_bytes, sum(rows) AS rows
           FROM system.parts WHERE active AND database = currentDatabase() AND table = 'events'"""
    )[0]


def share(bytes_, game_rows, total_rows):
    return bytes_ * min(game_rows, total_rows) // total_rows if total_rows else 0
