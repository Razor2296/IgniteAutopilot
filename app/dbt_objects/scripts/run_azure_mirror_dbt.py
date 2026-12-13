"""Read the private snapshot from stdin and invoke the dbt CLI in its own environment."""

import logging
import os
import sys

from dbt.cli.main import dbtRunner

logger = logging.getLogger(__name__)

CHUNK_SIZE_ENV = "DBT_AZURE_MIRROR_CHUNK_SIZE"
"""Environment variable containing the maximum size of a SQL literal chunk."""


def main() -> int:
    """Supply the snapshot to dbt without placing invoice data in process arguments."""
    try:
        payload = sys.stdin.buffer.read().decode("utf-8")
        chunk_size = int(os.environ[CHUNK_SIZE_ENV])
        chunks = [payload[start:start + chunk_size] for start in range(0, len(payload), chunk_size)]
        os.environ.update({f"DBT_AZURE_MIRROR_CHUNK_{idx}": chunk for idx, chunk in enumerate(chunks)})
        os.environ["DBT_AZURE_MIRROR_CHUNKS"] = str(len(chunks))
        return 0 if dbtRunner().invoke(sys.argv[1:]).success else 1
    except (OSError, ValueError, KeyError) as exc:
        logger.error("Could not start Azure mirror dbt operation (%s)", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
