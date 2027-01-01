"""Archive the candidates in two stores, then reduce their table."""

import csv
import gzip
import hashlib
import json
import os
import shutil
import zlib
from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO, TextIOWrapper, UnsupportedOperation
from typing import Any, BinaryIO, NoReturn, Protocol

import boto3
from batid.models import BuildingImport, Candidate
from boto3.s3.transfer import TransferConfig
from botocore.config import Config  # type: ignore[import-untyped]
from botocore.exceptions import ClientError  # type: ignore[import-untyped]
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import F
from django.db.models.functions import Coalesce
from psycopg import sql

S3_PREFIX = "archives/batid_candidate/"
# Scaleway accepts 1,000 parts per upload
S3_PART_SIZE = 128 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024
COPY_CHUNK_SIZE = 8192

CANDIDATE_TABLE = "batid_candidate"
CHECK_TABLE = "batid_candidate_archive_check"


@dataclass(frozen=True)
class ImportDecisions:
    # None for candidates that do not say which import created them
    import_id: int | None
    created: int
    updated: int
    refused: int
    pending: int


def count_decisions() -> list[ImportDecisions]:
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT
                (created_by->>'id')::int,
                count(*) FILTER (WHERE inspection_details->>'decision' = 'creation'),
                count(*) FILTER (WHERE inspection_details->>'decision' = 'update'),
                count(*) FILTER (WHERE inspection_details->>'decision' = 'refusal'),
                count(*) FILTER (WHERE inspected_at IS NULL)
            FROM batid_candidate
            GROUP BY 1
            ORDER BY 1
            """)
        return [
            ImportDecisions(
                import_id=import_id,
                created=created,
                updated=updated,
                refused=refused,
                pending=pending,
            )
            for import_id, created, updated, refused, pending in cursor.fetchall()
        ]


def fill_import_counters(decisions: list[ImportDecisions]) -> int:
    """Return the number of imports filled. An import already filled is left alone: its
    accepted candidates may be deleted since."""
    filled = 0
    for decision in decisions:
        if decision.import_id is None or decision.pending:
            continue
        filled += (
            BuildingImport.objects.annotate(
                decisions_count=Coalesce(F("building_created_count"), 0)
                + Coalesce(F("building_updated_count"), 0)
                + Coalesce(F("building_refused_count"), 0)
            )
            .filter(id=decision.import_id, decisions_count=0)
            .update(
                building_created_count=decision.created,
                building_updated_count=decision.updated,
                building_refused_count=decision.refused,
            )
        )
    return filled


def s3_backup_client():
    return boto3.client(
        "s3",
        aws_access_key_id=os.environ.get("S3_BACKUP_ACCESS_KEY_ID"),
        aws_secret_access_key=os.environ.get("S3_BACKUP_SECRET_ACCESS_KEY"),
        endpoint_url=os.environ.get("S3_BACKUP_ENDPOINT_URL"),
        region_name=os.environ.get("S3_BACKUP_REGION_NAME"),
        config=Config(
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


def run_copy_from(*, cursor, query: sql.Composed, file: gzip.GzipFile) -> None:
    # psycopg keeps the connection non-blocking and busy-polls on write
    # readiness during COPY FROM, which costs about 25% wall time and 20x CPU on
    # large files. A blocking connection avoids it; it is restored afterwards
    # because Django reuses this connection for later queries.
    pgconn = cursor.connection.pgconn
    was_nonblocking = pgconn.nonblocking
    pgconn.nonblocking = 0
    try:
        with cursor.copy(query) as copy:
            while chunk := file.read(COPY_CHUNK_SIZE):
                copy.write(chunk)
    finally:
        pgconn.nonblocking = was_nonblocking


class CandidateArchiveError(Exception):
    pass


class Readable(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


class ChunkReader:
    """read(n) returns exactly n bytes until the end: with fewer, boto3 believes that
    the file is finished."""

    def __init__(self, chunks: Iterable[bytes]):
        self._chunks = iter(chunks)
        self._buffer = bytearray()

    def read(self, size: int = -1, /) -> bytes:
        while size < 0 or len(self._buffer) < size:
            chunk = next(self._chunks, None)
            if chunk is None:
                break
            self._buffer += chunk
        end = len(self._buffer) if size < 0 else size
        data = bytes(self._buffer[:end])
        del self._buffer[:end]
        return data


class HashingReader:
    def __init__(self, stream: Readable):
        self._stream = stream
        self._hash = hashlib.sha256()

    def read(self, size: int = -1, /) -> bytes:
        data = self._stream.read(size)
        self._hash.update(data)
        return data

    def seek(self, offset: int, /) -> NoReturn:
        """Required by the gzip types. Going back would make the hash wrong."""
        raise UnsupportedOperation("a hashed stream is only read forward")

    def sha256(self) -> str:
        """Hash of the whole stream: what is left is read first."""
        while self.read(CHUNK_SIZE):
            pass
        return self._hash.hexdigest()


class Store(ABC):
    @abstractmethod
    def fingerprint(self, name: str) -> dict[str, Any] | None:
        """What changes when the object is replaced. None when it is absent."""

    @abstractmethod
    def open(self, name: str) -> Any:
        """Binary stream, to use as a context manager."""

    @abstractmethod
    def _write(self, *, name: str, stream: Readable) -> None: ...

    def write(self, *, name: str, stream: Readable) -> None:
        if self.fingerprint(name) is not None:
            raise CandidateArchiveError(f"{name} already exists, nothing written")
        self._write(name=name, stream=stream)

    def write_json(self, *, name: str, content: dict) -> None:
        self.write(name=name, stream=BytesIO(json.dumps(content, indent=2).encode()))

    def read_json(self, name: str) -> dict | None:
        if self.fingerprint(name) is None:
            return None
        with self.open(name) as stream:
            return json.loads(stream.read())


class S3Store(Store):
    def __init__(self, *, client, bucket: str):
        self._client = client
        self._bucket = bucket

    def fingerprint(self, name: str) -> dict[str, Any] | None:
        try:
            head = self._client.head_object(Bucket=self._bucket, Key=S3_PREFIX + name)
        except ClientError as e:
            if e.response["Error"]["Code"] == "404":
                return None
            raise
        return {"size": head["ContentLength"], "etag": head["ETag"]}

    def open(self, name: str) -> Any:
        return self._client.get_object(Bucket=self._bucket, Key=S3_PREFIX + name)[
            "Body"
        ]

    def _write(self, *, name: str, stream: Readable) -> None:
        self._client.upload_fileobj(
            stream,
            self._bucket,
            S3_PREFIX + name,
            Config=TransferConfig(
                multipart_threshold=S3_PART_SIZE,
                multipart_chunksize=S3_PART_SIZE,
                use_threads=False,
            ),
        )


class LocalStore(Store):
    def __init__(self, directory: str):
        self._directory = directory
        os.makedirs(directory, exist_ok=True)

    def _path(self, name: str) -> str:
        return os.path.join(self._directory, name)

    def fingerprint(self, name: str) -> dict[str, Any] | None:
        try:
            stat = os.stat(self._path(name))
        except FileNotFoundError:
            return None
        return {"size": stat.st_size, "modified_ns": stat.st_mtime_ns}

    def open(self, name: str) -> BinaryIO:
        return open(self._path(name), "rb")

    def _write(self, *, name: str, stream: Readable) -> None:
        partial_path = self._path(f"{name}.partial")
        with open(partial_path, "wb") as f:
            try:
                shutil.copyfileobj(stream, f, CHUNK_SIZE)
            except BaseException:
                os.remove(partial_path)
                raise
        os.rename(partial_path, self._path(name))


def first_s3_store() -> S3Store:
    return S3Store(
        client=s3_backup_client(), bucket=os.environ["S3_BACKUP_BUCKET_NAME"]
    )


def second_s3_store(bucket: str) -> S3Store:
    client = boto3.client(
        "s3",
        aws_access_key_id=os.environ.get("S3_SCALEWAY_ACCESS_KEY_ID"),
        aws_secret_access_key=os.environ.get("S3_SCALEWAY_SECRET_ACCESS_KEY"),
        endpoint_url=os.environ.get("S3_SCALEWAY_ENDPOINT_URL"),
        region_name=os.environ.get("S3_SCALEWAY_REGION_NAME"),
        config=Config(
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )
    return S3Store(client=client, bucket=bucket)


def archive_candidates(store: Store) -> str:
    """Return the name to give to the other actions."""
    if not Candidate.objects.exists():
        raise CandidateArchiveError("no candidate to archive, nothing sent")

    name = f"stock_{datetime.now(timezone.utc).strftime('%Y-%m-%d_%H-%M-%S')}"
    stock, missing_rnb_ids = _object_names(name)
    _copy_to_store(store=store, name=stock, source=CANDIDATE_TABLE)
    # Accepted candidates that are the only trace left of their RNB ID
    _copy_to_store(
        store=store,
        name=missing_rnb_ids,
        source="""(
            SELECT
                c.inspection_details->>'rnb_id' AS rnb_id,
                c.source,
                c.source_id,
                c.source_version,
                c.inspected_at
            FROM batid_candidate c
            WHERE c.inspection_details->>'decision' IN ('creation', 'update')
                AND NOT EXISTS (
                    SELECT 1 FROM batid_building b
                    WHERE b.rnb_id = c.inspection_details->>'rnb_id'
                )
                AND NOT EXISTS (
                    SELECT 1 FROM batid_building_history h
                    WHERE h.rnb_id = c.inspection_details->>'rnb_id'
                )
        )""",
    )
    print(f"Archived: {stock}, {missing_rnb_ids}")
    print(f"Name for the next actions: {name}")
    return name


def verify_archive(*, name: str, store: Store) -> None:
    """The record of what the archive holds is never rewritten: it is the only proof
    left once the table is reduced."""
    stock, missing_rnb_ids = _object_names(name)
    fingerprints = {
        object_name: _existing_fingerprint(store=store, name=object_name)
        for object_name in (stock, missing_rnb_ids)
    }

    with transaction.atomic():
        stock_sha256 = _reload_in_check_table(store=store, name=stock)
        rows, checksum = _content_checksum(CHECK_TABLE)

        with store.open(missing_rnb_ids) as stream:
            reader = HashingReader(stream)
            with gzip.open(reader) as unzipped:
                lines = csv.reader(TextIOWrapper(unzipped, encoding="utf-8"))
                if next(lines, None) is None:
                    raise CandidateArchiveError(f"{missing_rnb_ids} is empty")
                missing_rows = sum(1 for _ in lines)
            missing_sha256 = reader.sha256()

        proof = {
            "rows": rows,
            "checksum": checksum,
            "missing_rnb_ids": missing_rows,
            "sha256": {stock: stock_sha256, missing_rnb_ids: missing_sha256},
        }
        recorded = store.read_json(_proof_name(name))
        if recorded is None:
            store.write_json(
                name=_proof_name(name), content={**proof, "fingerprints": fingerprints}
            )
        elif {key: recorded[key] for key in proof} != proof:
            raise CandidateArchiveError(
                f"{name} differs from {_proof_name(name)}, which is left unchanged: "
                f"recorded {recorded}, read {proof}"
            )

    print(f"Verified: {rows} candidates, checksum {checksum}")
    print(f"{missing_rows} missing RNB IDs")


def copy_archive(*, name: str, first: Store, second: Store) -> None:
    proof = _read_record(store=first, name=_proof_name(name), action="verify")

    fingerprints = {}
    for object_name in _object_names(name):
        if second.fingerprint(object_name) is None:
            with first.open(object_name) as stream:
                second.write(name=object_name, stream=ChunkReader(_chunks_of(stream)))

        fingerprints[object_name] = _existing_fingerprint(
            store=second, name=object_name
        )
        with second.open(object_name) as stream:
            sha256 = HashingReader(stream).sha256()
        if sha256 != proof["sha256"][object_name]:
            raise CandidateArchiveError(
                f"the second copy of {object_name} differs from the verified archive"
            )

    record_name = _second_copy_name(name)
    recorded = first.read_json(record_name)
    if recorded is None:
        first.write_json(name=record_name, content={"fingerprints": fingerprints})
    elif recorded["fingerprints"] != fingerprints:
        raise CandidateArchiveError(
            f"the second copy changed since {record_name}: recorded "
            f"{recorded['fingerprints']}, found {fingerprints}"
        )
    print(f"Second copy checked: {', '.join(fingerprints)}")


def reduce_candidates(*, name: str, first: Store, second: Store) -> None:
    """Keep the pending candidates and the last refusal of each object still refused at
    its last inspection, with the date of its first appearance."""
    proof = _read_record(store=first, name=_proof_name(name), action="verify")
    second_copy = _read_record(store=first, name=_second_copy_name(name), action="copy")

    size_before = _candidate_table_size()
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        cursor.execute("LOCK TABLE batid_candidate IN SHARE MODE")
        # Statistics that count no row make the join of object_life compare every pair
        cursor.execute("ANALYZE batid_candidate")

        rows, checksum = _content_checksum(CANDIDATE_TABLE)
        if (rows, checksum) != (proof["rows"], proof["checksum"]):
            raise CandidateArchiveError(
                f"the table changed since the archive: {rows} candidates, checksum "
                f"{checksum}, archived {proof['rows']}, checksum {proof['checksum']}"
            )

        _settle_counters()
        kept, pending = _prepare_kept_candidates(cursor)

        _check_fingerprints(store=first, recorded=proof["fingerprints"])
        _check_fingerprints(store=second, recorded=second_copy["fingerprints"])

        cursor.execute("LOCK TABLE batid_candidate IN ACCESS EXCLUSIVE MODE")
        cursor.execute("TRUNCATE batid_candidate")
        cursor.execute("INSERT INTO batid_candidate SELECT * FROM kept_candidate")
        found = _count_candidates(cursor=cursor, table=CANDIDATE_TABLE)
        if found != (kept, pending):
            raise CandidateArchiveError(
                f"{found} candidates (all, pending) in the reduced table, expected "
                f"{(kept, pending)}"
            )

    with connection.cursor() as cursor:
        cursor.execute("VACUUM (ANALYZE) batid_candidate")
    print(f"Candidates: {rows} before, {kept} after, {pending} of them pending")
    print(f"Size: {size_before} before, {_candidate_table_size()} after")


def restore_candidates(*, name: str, store: Store) -> None:
    """Put the archived table back after 'reduce', as long as nothing changed since.
    The counters of the imports stay filled."""
    proof = _read_record(store=store, name=_proof_name(name), action="verify")

    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        cursor.execute("LOCK TABLE batid_candidate IN SHARE MODE")
        _check_reloaded_archive(cursor=cursor, rows=proof["rows"])
        _check_nothing_new(cursor)

        cursor.execute("LOCK TABLE batid_candidate IN ACCESS EXCLUSIVE MODE")
        cursor.execute("TRUNCATE batid_candidate")
        # Filling a table without its indexes, then creating them, is much faster
        indexes = _drop_indexes(cursor)
        cursor.execute(f"INSERT INTO batid_candidate SELECT * FROM {CHECK_TABLE}")
        rows, checksum = _content_checksum(CANDIDATE_TABLE)
        if (rows, checksum) != (proof["rows"], proof["checksum"]):
            raise CandidateArchiveError(
                f"the restored table differs from the archive: {rows} candidates, "
                f"checksum {checksum}, archived {proof['rows']}, checksum "
                f"{proof['checksum']}"
            )
        print(f"Rows back: {rows}, checksum {checksum}")
        for index_name, definition in indexes:
            cursor.execute(definition)
            print(f"Index back: {index_name}")

    with connection.cursor() as cursor:
        cursor.execute("VACUUM (ANALYZE) batid_candidate")
    print(f"Restored: {rows} candidates, {_candidate_table_size()}")


def _check_reloaded_archive(*, cursor, rows: int) -> None:
    """A crash of the database empties the check table, which is not logged."""
    cursor.execute("SELECT to_regclass(%s)", [CHECK_TABLE])
    found = None
    if cursor.fetchone()[0]:
        cursor.execute(f"SELECT count(*) FROM {CHECK_TABLE}")
        found = cursor.fetchone()[0]
    if found != rows:
        raise CandidateArchiveError(
            f"{CHECK_TABLE} holds {found} candidates, archived {rows}: run 'verify' "
            "first"
        )


def _check_nothing_new(cursor) -> None:
    """An import or an inspection launched since 'reduce' would be lost."""
    cursor.execute(f"""
        SELECT count(*)
        FROM batid_candidate c
        LEFT JOIN {CHECK_TABLE} a ON a.id = c.id
        WHERE a.id IS NULL
            OR a.inspected_at IS DISTINCT FROM c.inspected_at
            OR a.source_version IS DISTINCT FROM c.source_version
        """)
    changed = cursor.fetchone()[0]
    if changed:
        raise CandidateArchiveError(
            f"{changed} candidates are newer than the archive: restoring it would "
            "lose them"
        )


def _drop_indexes(cursor) -> list[tuple[str, str]]:
    """Name and definition of the indexes dropped: all but the primary key."""
    cursor.execute("""
        SELECT c.relname, pg_get_indexdef(i.indexrelid)
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        WHERE i.indrelid = 'batid_candidate'::regclass AND NOT i.indisprimary
        ORDER BY 1
        """)
    indexes = cursor.fetchall()
    for index_name, _ in indexes:
        cursor.execute(
            sql.SQL("DROP INDEX {index}").format(index=sql.Identifier(index_name))
        )
    return indexes


def _object_names(name: str) -> tuple[str, str]:
    return f"{name}.csv.gz", f"{name}_missing_rnb_ids.csv.gz"


def _proof_name(name: str) -> str:
    return f"{name}.json"


def _second_copy_name(name: str) -> str:
    return f"{name}.second_copy.json"


def _read_record(*, store: Store, name: str, action: str) -> dict:
    record = store.read_json(name)
    if record is None:
        raise CandidateArchiveError(f"{name} is missing: run '{action}' first")
    return record


def _existing_fingerprint(*, store: Store, name: str) -> dict[str, Any]:
    fingerprint = store.fingerprint(name)
    if fingerprint is None:
        raise CandidateArchiveError(f"{name} is missing")
    return fingerprint


def _check_fingerprints(*, store: Store, recorded: dict) -> None:
    for name, fingerprint in recorded.items():
        found = store.fingerprint(name)
        if found != fingerprint:
            raise CandidateArchiveError(
                f"{name} changed since it was checked: {found}, recorded {fingerprint}"
            )


def _copy_to_store(*, store: Store, name: str, source: str) -> None:
    with connection.cursor() as cursor:
        with cursor.copy(f"COPY {source} TO STDOUT WITH (FORMAT csv, HEADER)") as rows:
            store.write(name=name, stream=ChunkReader(_gzip(rows)))


def _gzip(chunks: Iterable[bytes]) -> Iterator[bytes]:
    compressor = zlib.compressobj(wbits=zlib.MAX_WBITS | 16)
    for chunk in chunks:
        yield compressor.compress(chunk)
    yield compressor.flush()


def _chunks_of(stream: Readable) -> Iterator[bytes]:
    while chunk := stream.read(CHUNK_SIZE):
        yield chunk


def _reload_in_check_table(*, store: Store, name: str) -> str:
    """Return the SHA-256 of the archive."""
    with connection.cursor() as cursor:
        cursor.execute(f"DROP TABLE IF EXISTS {CHECK_TABLE}")
        cursor.execute(f"CREATE UNLOGGED TABLE {CHECK_TABLE} (LIKE batid_candidate)")
        with store.open(name) as stream:
            reader = HashingReader(stream)
            with gzip.open(reader) as unzipped:
                run_copy_from(
                    cursor=cursor,
                    query=sql.SQL(
                        "COPY {table} FROM STDIN WITH (FORMAT csv, HEADER MATCH)"
                    ).format(table=sql.Identifier(CHECK_TABLE)),
                    file=unzipped,
                )
            return reader.sha256()


def _content_checksum(table: str) -> tuple[int, str]:
    """Rows and checksum of the content of a table, whatever the order of the rows."""
    with transaction.atomic(), connection.cursor() as cursor:
        # Dates are written in the time zone of the session
        cursor.execute("SET LOCAL TIME ZONE 'UTC'")
        cursor.execute(
            sql.SQL(
                "SELECT count(*), "
                "coalesce(sum(hashtextextended(c::text, 0)::numeric), 0) "
                "FROM {table} c"
            ).format(table=sql.Identifier(table))
        )
        rows, checksum = cursor.fetchone()
        return rows, str(checksum)


def _settle_counters() -> None:
    decisions = count_decisions()
    partly_inspected = [
        d.import_id
        for d in decisions
        if d.import_id is not None and d.pending and d.created + d.updated + d.refused
    ]
    if partly_inspected:
        raise CandidateArchiveError(
            f"imports {partly_inspected} are partly inspected, their counters would "
            "never be right: finish the inspection first"
        )
    print(f"Imports whose counters are filled: {fill_import_counters(decisions)}")


def _prepare_kept_candidates(cursor) -> tuple[int, int]:
    """Fill the temporary table kept_candidate. Return its rows and its pending rows."""
    # The dates decide, not the ids: a release is not inspected in the order of its ids
    cursor.execute("""
        CREATE TEMP TABLE last_refusal ON COMMIT DROP AS
        SELECT DISTINCT ON (source, source_id) source, source_id, id
        FROM batid_candidate
        WHERE inspection_details->>'decision' = 'refusal'
            AND inspection_details->>'reason' IS DISTINCT FROM 'nothing_to_update'
        ORDER BY source, source_id, inspected_at DESC, id DESC
        """)
    cursor.execute("""
        CREATE TEMP TABLE object_life ON COMMIT DROP AS
        SELECT
            source,
            source_id,
            min(c.created_at) AS first_seen,
            max(c.inspected_at) FILTER (
                WHERE c.inspection_details->>'decision' = 'refusal'
                    AND c.inspection_details->>'reason'
                        IS DISTINCT FROM 'nothing_to_update'
            ) > coalesce(
                max(c.inspected_at) FILTER (
                    WHERE NOT (
                        c.inspection_details->>'decision' = 'refusal'
                        AND c.inspection_details->>'reason'
                            IS DISTINCT FROM 'nothing_to_update'
                    )
                ),
                '-infinity'
            ) AS still_refused
        FROM last_refusal r
        JOIN batid_candidate c USING (source, source_id)
        GROUP BY source, source_id
        """)
    cursor.execute("""
        CREATE TEMP TABLE kept_candidate ON COMMIT DROP AS
        SELECT c.*
        FROM batid_candidate c
        LEFT JOIN last_refusal r ON r.id = c.id
        LEFT JOIN object_life o
            ON o.source = r.source AND o.source_id = r.source_id
        WHERE c.inspected_at IS NULL OR o.still_refused
        """)
    cursor.execute("""
        UPDATE kept_candidate k SET created_at = o.first_seen
        FROM object_life o
        WHERE o.source = k.source AND o.source_id = k.source_id
        """)

    cursor.execute("""
        SELECT source, source_version, count(*) FROM kept_candidate
        GROUP BY 1, 2 ORDER BY 1, 2
        """)
    for source, source_version, count in cursor.fetchall():
        print(f"Kept: {source} {source_version}: {count}")

    kept, _ = _count_candidates(cursor=cursor, table="kept_candidate")
    _, pending = _count_candidates(cursor=cursor, table=CANDIDATE_TABLE)
    return kept, pending


def _count_candidates(*, cursor, table: str) -> tuple[int, int]:
    """Rows and pending rows of a table of candidates."""
    cursor.execute(
        sql.SQL(
            "SELECT count(*), count(*) FILTER (WHERE inspected_at IS NULL) FROM {table}"
        ).format(table=sql.Identifier(table))
    )
    return cursor.fetchone()


def _candidate_table_size() -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_size_pretty(pg_total_relation_size(%s::regclass))",
            [CANDIDATE_TABLE],
        )
        return cursor.fetchone()[0]


class Command(BaseCommand):
    help = (
        "Archive the candidates, check the archive, copy it to a second bucket, then "
        "reduce the table. The four actions are launched one by one, in this order. "
        "'restore' puts the archived table back."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "action", choices=["archive", "verify", "copy", "reduce", "restore"]
        )
        parser.add_argument("--name", help="Name printed by 'archive'")
        parser.add_argument(
            "--second-bucket", help="Private Scaleway bucket of the second copy"
        )
        parser.add_argument(
            "--local-dir",
            help="Replace both buckets by the folders 'first' and 'second' of this one",
        )

    def handle(self, *args, **options):
        action = options["action"]
        name = options["name"]
        if action != "archive" and not name:
            raise CommandError(f"--name is required by '{action}'")

        with connection.cursor() as cursor:
            cursor.execute("SET statement_timeout = 0")

        try:
            if action == "archive":
                archive_candidates(self._first_store(options))
            elif action == "verify":
                verify_archive(name=name, store=self._first_store(options))
            elif action == "copy":
                copy_archive(
                    name=name,
                    first=self._first_store(options),
                    second=self._second_store(options),
                )
            elif action == "restore":
                restore_candidates(name=name, store=self._first_store(options))
            else:
                reduce_candidates(
                    name=name,
                    first=self._first_store(options),
                    second=self._second_store(options),
                )
        except CandidateArchiveError as e:
            raise CommandError(str(e)) from e

    def _first_store(self, options) -> Store:
        if options["local_dir"]:
            return LocalStore(os.path.join(options["local_dir"], "first"))
        return first_s3_store()

    def _second_store(self, options) -> Store:
        if options["local_dir"]:
            return LocalStore(os.path.join(options["local_dir"], "second"))
        if not options["second_bucket"]:
            raise CommandError(f"--second-bucket is required by '{options['action']}'")
        return second_s3_store(options["second_bucket"])
