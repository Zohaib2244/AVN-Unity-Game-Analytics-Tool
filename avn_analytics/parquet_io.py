"""Common compressed Parquet output for exports and archives."""

import pyarrow as pa
import pyarrow.parquet as pq


def parquet_writer(path, schema):
    return pq.ParquetWriter(path, schema, compression="zstd", write_page_checksum=True)


def write_parquet_batch(writer, schema, columns):
    arrays = [pa.array(columns[field.name], type=field.type) for field in schema]
    writer.write_table(pa.Table.from_arrays(arrays, schema=schema))
