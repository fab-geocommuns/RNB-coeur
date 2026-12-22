import csv
import logging
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, TextIO

import requests
from batid.exceptions import BanFileDuplicateBanIdError, BanFileTruncatedError
from batid.models import Address, City
from batid.services.administrative_areas import dpts_list
from batid.services.imports import building_import_history
from batid.services.source import Source
from batid.utils.db import long_query_timeout
from celery import Signature
from django.contrib.gis.geos import Point
from django.core.cache import cache
from django.db import transaction
from django.db.models.fields.json import KT
from django.db.models.functions import Upper
from django.db.models.lookups import In

logger = logging.getLogger(__name__)

BAN_LOOKUP_URL = "https://plateforme.adresse.data.gouv.fr/lookup/{insee_code}"
BAN_LOOKUP_TIMEOUT = 30
# Pause between two cities, to stay gentle with the BAN API
BAN_LOOKUP_DELAY = 0.1

RELIABLE_BAN_IDS_CACHE_TIMEOUT = 60 * 10

# The BAN lookup does not know Paris, Lyon and Marseille as cities, only their
# districts ("arrondissements"), while our City table only knows the cities.
CITIES_DISTRICTS = {
    "75056": [f"751{i:02d}" for i in range(1, 21)],
    "69123": [f"6938{i}" for i in range(1, 10)],
    "13055": [f"132{i:02d}" for i in range(1, 17)],
}
DISTRICTS_CITY = {
    district: city
    for city, districts in CITIES_DISTRICTS.items()
    for district in districts
}


def create_ban_full_import_tasks(dpt_list: list) -> list:
    tasks = []
    bulk_launch_uuid = str(uuid.uuid4())
    for dpt in dpt_list:
        dpt_tasks = _create_ban_dpt_import_tasks(dpt, bulk_launch_uuid)
        tasks.extend(dpt_tasks)
    return tasks


def _create_ban_dpt_import_tasks(dpt: str, bulk_launch_id=None) -> list:

    tasks = []
    src_params = {
        "dpt": dpt,
    }

    # 1) We refresh the BAN IDs reliability of the cities of the department
    reliability_task = Signature(  # type: ignore[var-annotated]
        "batid.tasks.update_dpt_cities_ban_ids_reliability",
        args=(dpt,),
        immutable=True,
    )
    tasks.append(reliability_task)

    # 2) We download the BAN file
    dl_task = Signature(  # type: ignore[var-annotated]
        "batid.tasks.dl_source",
        args=["ban_with_ids", src_params],  # type: ignore[arg-type]
        immutable=True,
    )
    tasks.append(dl_task)

    task = Signature(  # type: ignore[var-annotated]
        "batid.tasks.import_ban", args=[src_params, bulk_launch_id], immutable=True  # type: ignore[arg-type]
    )
    tasks.append(task)

    return tasks


# Below this ratio of our addresses count (still_exists=False excluded), the
# BAN file of a department is considered truncated
TRUNCATED_FILE_MIN_RATIO = 0.6

# bulk_update writes one CASE per field with one branch per address: its cost
# grows with the square of the number of addresses
BULK_UPDATE_BATCH_SIZE = 500

# Counters of the rows of the BAN file, see import_ban_addresses
ROWS_COUNTERS = [
    "created_with_ban_id",
    "created_without_ban_id",
    "ban_id_set",
    "ban_id_replaced",
    "ban_id_removed",
    "key_renamed",
    "key_lowercased",
    "key_lowercase_collision",
    "fields_updated",
    "comparison_failed",
    "ambiguous",
    "unchanged",
]

# The Address fields filled from a BAN file row, but the interop key
BAN_ROW_FIELDS = [
    "street_number",
    "street_rep",
    "street",
    "city_name",
    "city_zipcode",
    "city_insee_code",
    "point",
]


def import_ban_addresses(
    src_params: dict,
    bulk_launch_uuid: Optional[str] = None,
    batch_size: int = 10000,
) -> dict:
    """
    Import the BAN file of a department (see
    https://github.com/fab-geocommuns/RNB-coeur/issues/1139).

    A row has a reliable BAN ID if its id_ban_adresse is filled, if the BAN IDs
    of its city are reliable (see has_city_reliable_ban_ids) and if the file
    gives no other BAN ID to its interop key. Otherwise its BAN ID is ignored.
    A key with several BAN IDs is an anomaly of the BAN: we hold one address by
    key and can not tell which BAN ID is the right one. The BAN IDs already set
    on our addresses for such a key are removed ("ban_id_removed", see
    _BanRowsImporter._remove_shared_key_ban_ids).

    Each row is handled by one of these rules:
    - A: an address holds its reliable BAN ID. Its interop key and fields are
      aligned on the row, unless the key is held by another address
      ("ambiguous"). A successful comparison or geocoding not applied yet is
      marked as done (see _BanRowsImporter._supersede_pending_ban_update).
    - B: else, an address holds its interop key (case-insensitive). Only the
      BAN ID is set, if the row has a reliable one, if the address position
      matches the row (see matches_ban_row) and if the current BAN ID of the
      address is absent from the whole file. The fields are not updated. A
      pending comparison or geocoding holding another BAN ID is marked as done.
    - C: else, the address is created with the reliable BAN ID if any.
    In rules A and B, a key differing from the row one only by its case is
    lowercased ("key_lowercased"), unless another address holds the row key
    ("key_lowercase_collision"). No interop key nor BAN ID is ever held by two
    addresses.

    A row asking for a key still held by an address freeing it further in the
    file is "ambiguous". The ambiguous rows are replayed after the file, while
    their number decreases (see _BanRowsImporter.replay_ambiguous_rows). The
    rows still ambiguous are left to the next import.

    Before any row is handled, the department is rejected if the file holds the
    same reliable BAN ID on several rows (BanFileDuplicateBanIdError) or if it
    is likely truncated (BanFileTruncatedError).

    After the rows, the addresses of the department whose key is absent from
    the file are counted and logged. still_exists is not changed: it is the job
    of flag_addresses_from_ban_file.

    Returns the department and the counters: the operations done, the rows
    left as is because of a conflict ("ambiguous", "key_lowercase_collision")
    or of a position mismatch ("comparison_failed"), "unchanged" for the rows
    whose address was already aligned, "keys_with_several_ban_ids" and
    "keys_missing_from_file".
    """
    dpt = src_params["dpt"]

    # First, we register the import
    if bulk_launch_uuid:
        building_import_history.insert_building_import("ban", bulk_launch_uuid, dpt)

    src = Source("ban_with_ids")
    src.set_params(src_params)
    file_path = src.find(src.filename)

    reliable_cities: dict[str, bool] = {}
    # Opened once for the checks and the import: another download of the
    # department may replace the file meanwhile, and the import must read the
    # version that was checked
    with open(file_path, "r") as f:
        scan = _scan_ban_file(f, reliable_cities)
        _check_file_not_truncated(dpt, scan.rows_count)

        importer = _BanRowsImporter(scan, reliable_cities)
        f.seek(0)
        reader = csv.DictReader(f, delimiter=";")
        batch = []
        for row in reader:
            batch.append(row)
            if len(batch) >= batch_size:
                importer.import_batch(batch)
                batch = []
        if batch:
            importer.import_batch(batch)

    importer.replay_ambiguous_rows(batch_size)

    stats = {
        "dpt": dpt,
        **importer.stats,
        "keys_with_several_ban_ids": len(scan.shared_keys),
        "keys_missing_from_file": _log_keys_missing_from_file(dpt, scan.upper_keys),
    }
    logger.info(f"[{dpt}] BAN import done: {stats}")
    return stats


@dataclass
class _BanFileScan:
    rows_count: int
    # All the BAN IDs of the file, reliable or not, lowercased
    ban_ids: set[str]
    # All the interop keys of the file, uppercased
    upper_keys: set[str]
    # The interop keys, uppercased, to which the file gives several BAN IDs, in
    # the cities with reliable BAN IDs
    shared_keys: set[str]
    # The BAN IDs of the shared_keys, lowercased
    shared_keys_ban_ids: set[str]


def _scan_ban_file(f: TextIO, reliable_cities: dict) -> _BanFileScan:
    """Read the whole BAN file once before importing it. Raises
    BanFileDuplicateBanIdError if a reliable BAN ID is on several rows."""
    rows_count = 0
    ban_ids: set[str] = set()
    upper_keys: set[str] = set()
    # reliable BAN ID -> keys of its rows
    reliable_ban_ids_keys: dict[str, list[str]] = {}

    reader = csv.DictReader(f, delimiter=";")
    for row in reader:
        rows_count += 1
        upper_keys.add(row["id"].upper())

        ban_id = _row_ban_id(row)
        if ban_id:
            ban_ids.add(ban_id)

        reliable_ban_id = _reliable_ban_id(row, reliable_cities)
        if reliable_ban_id:
            reliable_ban_ids_keys.setdefault(reliable_ban_id, []).append(row["id"])

    duplicates = {
        ban_id: keys for ban_id, keys in reliable_ban_ids_keys.items() if len(keys) > 1
    }
    if duplicates:
        details = ", ".join(
            f"{ban_id} ({', '.join(keys)})" for ban_id, keys in duplicates.items()
        )
        raise BanFileDuplicateBanIdError(
            f"Reliable BAN IDs on several rows of the BAN file: {details}"
        )

    # No BAN ID is on several rows (checked above): each one has a single key
    key_by_ban_id = {
        ban_id: keys[0].upper() for ban_id, keys in reliable_ban_ids_keys.items()
    }

    ban_ids_count_by_key = Counter(key_by_ban_id.values())
    shared_keys = {key for key, count in ban_ids_count_by_key.items() if count > 1}
    shared_keys_ban_ids = {
        ban_id for ban_id, key in key_by_ban_id.items() if key in shared_keys
    }

    return _BanFileScan(
        rows_count=rows_count,
        ban_ids=ban_ids,
        upper_keys=upper_keys,
        shared_keys=shared_keys,
        shared_keys_ban_ids=shared_keys_ban_ids,
    )


def _check_file_not_truncated(dpt: str, rows_count: int) -> None:
    """A truncated file would make us consider the BAN IDs of its missing rows
    as gone. Raises BanFileTruncatedError if the file holds fewer addresses
    than TRUNCATED_FILE_MIN_RATIO of ours (still_exists=False excluded)."""
    # Counting a large department exceeds the worker statement timeout
    with long_query_timeout():
        db_count = (
            Address.objects.filter(cle_interop__istartswith=dpt)
            .exclude(still_exists=False)
            .count()
        )
    if rows_count < db_count * TRUNCATED_FILE_MIN_RATIO:
        raise BanFileTruncatedError(
            f"[{dpt}] The BAN file holds {rows_count} addresses, we hold {db_count}: "
            f"it is likely truncated"
        )


def _row_ban_id(row: dict) -> Optional[str]:
    """The BAN ID of the row, in the canonical form of the addresses index. An
    invalid one is ignored."""
    ban_id = (row.get("id_ban_adresse") or "").strip()
    if not ban_id:
        return None

    canonical = _canonical_ban_id(ban_id)
    if canonical is None:
        logger.warning(f"Invalid BAN ID {ban_id} ignored, row {row['id']}")
    return canonical


def _canonical_ban_id(ban_id: str) -> Optional[str]:
    """The lowercased, hyphenated form of a BAN ID, as str(Address.ban_id)
    gives it, or None if it is not a UUID. Two spellings of the same UUID
    (with or without hyphens, any case) give the same value."""
    try:
        return str(uuid.UUID(ban_id.strip()))
    except ValueError:
        return None


def _reliable_ban_id(row: dict, reliable_cities: dict) -> Optional[str]:
    """The BAN ID of the row if the BAN IDs of its city are reliable.
    reliable_cities memoizes the reliability of the cities, for the whole
    import."""
    ban_id = _row_ban_id(row)
    if not ban_id:
        return None

    insee_code = row["code_insee"]
    if insee_code not in reliable_cities:
        reliable_cities[insee_code] = has_city_reliable_ban_ids(insee_code)

    return ban_id if reliable_cities[insee_code] else None


def _ban_row_fields(row: dict) -> dict:
    """The Address fields of a BAN file row, but the interop key. Empty values
    are None."""
    point = None
    if row["lon"] and row["lat"]:
        point = Point(float(row["lon"]), float(row["lat"]), srid=4326)

    return {
        "street_number": row["numero"] or None,
        "street_rep": row["rep"] or None,
        "street": row["nom_voie"] or None,
        "city_name": row["nom_commune"] or None,
        "city_zipcode": row["code_postal"] or None,
        "city_insee_code": row["code_insee"] or None,
        "point": point,
    }


def _log_keys_missing_from_file(dpt: str, upper_keys: set) -> int:
    """Count and log the addresses of the department whose key is absent from
    the BAN file (case-insensitive)."""
    # The set difference is done here rather than in a NOT IN query holding the
    # hundreds of thousands of keys of a department
    addresses = Address.objects.filter(cle_interop__istartswith=dpt).values_list(
        "internal_id", "cle_interop"
    )

    count = 0
    # Reading a large department can exceed the worker statement timeout. The
    # query runs when iterated: the loop must stay in the block
    with long_query_timeout():
        for internal_id, cle_interop in addresses.iterator():
            if cle_interop.upper() in upper_keys:
                continue
            logger.info(
                f"[{dpt}] Key missing from the BAN file: internal_id={internal_id}, "
                f"cle_interop={cle_interop}"
            )
            count += 1

    return count


class _BanRowsImporter:
    """Import the rows of a BAN file, batch by batch. The addresses a batch
    needs are loaded at once and indexed in memory. The index is kept up to
    date while the rows are handled, so that each row sees the changes of the
    previous ones. The changes are written at the end of the batch."""

    def __init__(self, scan: _BanFileScan, reliable_cities: dict):
        self.file_ban_ids = scan.ban_ids
        self.shared_keys = scan.shared_keys
        self.shared_keys_ban_ids = scan.shared_keys_ban_ids
        self.reliable_cities = reliable_cities
        self.stats = dict.fromkeys(ROWS_COUNTERS, 0)
        # The rows counted "ambiguous", in the order they were handled
        self.ambiguous_rows: list[dict] = []

    def replay_ambiguous_rows(self, batch_size: int) -> None:
        """Replay the ambiguous rows, in their order, until a round settles none
        of them. When the house numbers of a street are shifted (1 becomes 3, 3
        becomes 5, 5 becomes 7), an address can take its new key only once its
        neighbour has freed it: a single pass may settle one address only, and
        the next imports one more each."""
        rows = self.ambiguous_rows
        while rows:
            self.ambiguous_rows = []
            # The rows still ambiguous are counted again by this round
            self.stats["ambiguous"] -= len(rows)
            for start in range(0, len(rows), batch_size):
                self.import_batch(rows[start : start + batch_size])
            if len(self.ambiguous_rows) == len(rows):
                return
            rows = self.ambiguous_rows

    def import_batch(self, rows: list) -> None:
        self._load_addresses(rows)
        # (internal_id, new key), in the order of the rows: written one by one
        # in this order, so that a key is always freed before being taken again
        self._key_changes: list[tuple[int, str]] = []
        # The BAN IDs (rule B) and the fields (rule A) are written apart: most
        # updates only set a BAN ID, and each written field has a cost
        self._ban_id_updated: dict[int, Address] = {}
        self._fields_updated: dict[int, Address] = {}
        self._created: list[Address] = []
        # internal_id of the addresses whose pending BAN update is superseded
        self._pending_updates_superseded: list[int] = []

        for row in rows:
            self._row_counted = False
            self._row_ambiguous = False
            self._import_row(row)
            if self._row_ambiguous:
                self.ambiguous_rows.append(row)
            if not self._row_counted:
                self._count("unchanged")

        self._write()

    def _load_addresses(self, rows: list) -> None:
        reliable_ban_ids = [
            ban_id
            for ban_id in (_reliable_ban_id(row, self.reliable_cities) for row in rows)
            if ban_id
        ]
        upper_keys = [row["id"].upper() for row in rows]

        addresses: dict[int, Address] = {}
        querysets = [
            Address.objects.filter(In(Upper("cle_interop"), upper_keys)),
        ]
        if reliable_ban_ids:
            querysets.append(Address.objects.filter(ban_id__in=reliable_ban_ids))
        for queryset in querysets:
            # Only the BAN ID of the details is read (see _set_ban_id)
            for loaded in queryset.defer("ban_update_details").annotate(
                pending_ban_id=KT("ban_update_details__ban_id")
            ):
                addresses.setdefault(loaded.internal_id, loaded)

        self._by_ban_id: dict[str, Address] = {}
        self._by_upper_key: dict[str, list[Address]] = defaultdict(list)
        for address in addresses.values():
            if address.ban_id:
                self._by_ban_id[str(address.ban_id).lower()] = address
            self._by_upper_key[address.cle_interop.upper()].append(address)

    def _import_row(self, row: dict) -> None:
        ban_id = _reliable_ban_id(row, self.reliable_cities)
        if row["id"].upper() in self.shared_keys:
            self._remove_shared_key_ban_ids(row, ban_id)
            ban_id = None

        address = self._by_ban_id.get(ban_id) if ban_id else None
        if address:
            self._update_found_by_ban_id(address, row)
        elif self._by_upper_key.get(row["id"].upper()):
            self._update_found_by_key(row, ban_id)
        else:
            self._create(row, ban_id)

    def _remove_shared_key_ban_ids(self, row: dict, ban_id: Optional[str]) -> None:
        """Remove the BAN ID of the addresses linked to a row whose key has
        several BAN IDs: the address holding the BAN ID of the row, which may
        have another key, and the ones holding its key. Left on an address, such
        a BAN ID would hide it from a search by key with one of the others (see
        batid.services.ban_address).

        An address holding the key with the BAN ID of a row with another key is
        left as is: rule A will rename it. The row is "ambiguous", to be
        replayed once the key is freed."""
        addresses = list(self._by_upper_key.get(row["id"].upper(), []))
        if ban_id and ban_id in self._by_ban_id:
            addresses.append(self._by_ban_id[ban_id])

        for address in addresses:
            if not address.ban_id:
                continue
            removed = str(address.ban_id).lower()
            if removed in self.file_ban_ids and removed not in self.shared_keys_ban_ids:
                self._count("ambiguous")
                logger.info(
                    f"Ambiguous BAN row {row['id']} (BAN ID {ban_id}): the address "
                    f"internal_id={address.internal_id} holds the BAN ID {removed}, "
                    f"present in the BAN file with another key"
                )
                continue
            logger.info(
                f"BAN ID removed: internal_id={address.internal_id}, "
                f"cle_interop={address.cle_interop}, old={removed}, the key "
                f"{row['id']} has several BAN IDs in the BAN file"
            )
            del self._by_ban_id[removed]
            address.ban_id = None
            self._mark_updated(self._ban_id_updated, address)
            self._count("ban_id_removed")

    def _update_found_by_ban_id(self, address: Address, row: dict) -> None:
        """Rule A: align the key and the fields of the address on the row."""
        key = row["id"]

        if address.cle_interop != key:
            holders = [
                a for a in self._by_upper_key.get(key.upper(), []) if a is not address
            ]
            if holders:
                holders_ids = [a.internal_id for a in holders]
                if address.cle_interop.upper() == key.upper():
                    self._count("key_lowercase_collision")
                    logger.info(
                        f"Key lowercase collision: internal_id={address.internal_id} "
                        f"cle_interop={address.cle_interop} can not take {key}, held "
                        f"by internal_id={holders_ids}"
                    )
                else:
                    self._count("ambiguous")
                    logger.info(
                        f"Ambiguous BAN row {key} (BAN ID {row['id_ban_adresse']}): "
                        f"the BAN ID is held by internal_id={address.internal_id}, "
                        f"the key by internal_id={holders_ids}"
                    )
                return

            self._change_key(address, key)

        self._supersede_pending_ban_update(address)
        if self._align_fields(address, row):
            self._count("fields_updated")

    def _update_found_by_key(self, row: dict, ban_id: Optional[str]) -> None:
        """Rule B: set the reliable BAN ID of the row on the address holding its
        key. The fields are not updated."""
        key = row["id"]
        addresses = self._by_upper_key[key.upper()]

        if len(addresses) > 1:
            self._count("key_lowercase_collision")
            logger.info(
                f"Key lowercase collision: {key} is held in several cases by "
                f"internal_id={[a.internal_id for a in addresses]}"
            )
            return

        address = addresses[0]
        if address.cle_interop != key:
            self._change_key(address, key)

        if ban_id:
            self._set_ban_id(address, ban_id, row)

    def _set_ban_id(self, address: Address, ban_id: str, row: dict) -> None:
        current_ban_id = str(address.ban_id).lower() if address.ban_id else None

        if current_ban_id and current_ban_id in self.file_ban_ids:
            self._count("ambiguous")
            logger.info(
                f"Ambiguous BAN row {row['id']} (BAN ID {ban_id}): the address "
                f"internal_id={address.internal_id} holds the BAN ID "
                f"{current_ban_id}, still present in the BAN file"
            )
            return

        # Imported here: update_addresses_ban imports this module
        from batid.services.imports.update_addresses_ban import matches_ban_row

        if not matches_ban_row(address, row):
            self._count("comparison_failed")
            return

        if current_ban_id:
            self._count("ban_id_replaced")
            logger.info(
                f"BAN ID replaced: internal_id={address.internal_id}, "
                f"old={current_ban_id}, new={ban_id}"
            )
            del self._by_ban_id[current_ban_id]
        else:
            self._count("ban_id_set")

        address.ban_id = ban_id
        self._by_ban_id[ban_id] = address
        self._mark_updated(self._ban_id_updated, address)

        # One holding the same BAN ID, or none, still applies: it updates the
        # fields that rule B leaves as is
        pending_ban_id = _canonical_ban_id(getattr(address, "pending_ban_id", "") or "")
        if pending_ban_id and pending_ban_id != ban_id:
            self._supersede_pending_ban_update(address)

    def _create(self, row: dict, ban_id: Optional[str]) -> None:
        """Rule C"""
        address = Address(
            cle_interop=row["id"],
            source="Import BAN",
            ban_id=ban_id,
            **_ban_row_fields(row),
        )
        self._count("created_with_ban_id" if ban_id else "created_without_ban_id")

        self._created.append(address)
        self._by_upper_key[address.cle_interop.upper()].append(address)
        if ban_id:
            self._by_ban_id[ban_id] = address

    def _change_key(self, address: Address, key: str) -> None:
        if address.cle_interop.upper() == key.upper():
            self._count("key_lowercased")
        else:
            self._count("key_renamed")

        self._by_upper_key[address.cle_interop.upper()].remove(address)
        self._by_upper_key[key.upper()].append(address)
        address.cle_interop = key
        if address.internal_id is not None:
            self._key_changes.append((address.internal_id, key))

    def _align_fields(self, address: Address, row: dict) -> bool:
        """Copy the fields of the row onto the address. The point is kept when
        the row has none. Returns whether a field has changed."""
        changed = False
        for field, value in _ban_row_fields(row).items():
            current = getattr(address, field)
            if field == "point":
                if value is None or (
                    current is not None and current.coords == value.coords
                ):
                    continue
            elif (current or None) == value:
                continue

            setattr(address, field, value)
            changed = True

        if changed:
            self._mark_updated(self._fields_updated, address)
        return changed

    def _supersede_pending_ban_update(self, address: Address) -> None:
        """A successful comparison or geocoding not applied yet holds the BAN
        address of an older file. Applied after this import, it would restore
        old values, a key or a BAN ID taken meanwhile by another address, or
        replace the address with itself in its buildings. The address is marked
        as done."""
        # Imported here: update_addresses_ban imports this module
        from batid.services.imports.update_addresses_ban import (
            COMPARISON_SUCCESS,
            GEOCODING_SUCCESS,
        )

        if (
            address.ban_update_flag not in (COMPARISON_SUCCESS, GEOCODING_SUCCESS)
            or address.ban_update_done is True
        ):
            return
        address.ban_update_done = True
        if address.internal_id is not None:
            self._pending_updates_superseded.append(address.internal_id)

    def _mark_updated(self, updated: dict[int, Address], address: Address) -> None:
        # An address created in this batch is written as is by bulk_create
        if address.internal_id is not None:
            updated[address.internal_id] = address

    def _count(self, counter: str) -> None:
        self.stats[counter] += 1
        self._row_counted = True
        if counter == "ambiguous":
            self._row_ambiguous = True

    def _write(self) -> None:
        now = datetime.now(timezone.utc)
        with transaction.atomic():
            for internal_id, key in self._key_changes:
                Address.objects.filter(internal_id=internal_id).update(
                    cle_interop=key, updated_at=now
                )

            for updated, fields in [
                (self._ban_id_updated, ["ban_id"]),
                (self._fields_updated, BAN_ROW_FIELDS),
            ]:
                for address in updated.values():
                    # bulk_update does not apply auto_now
                    address.updated_at = now
                Address.objects.bulk_update(
                    updated.values(),
                    [*fields, "updated_at"],
                    batch_size=BULK_UPDATE_BATCH_SIZE,
                )

            # Same transaction as the key changes: a key freed here can not be
            # restored by a pending BAN update
            if self._pending_updates_superseded:
                Address.objects.filter(
                    internal_id__in=self._pending_updates_superseded
                ).update(ban_update_done=True)

            # ignore_conflicts: an address created meanwhile by another process
            # must not abort the import
            Address.objects.bulk_create(self._created, ignore_conflicts=True)


def update_all_cities_ban_ids_reliability(
    dpt_start: Optional[str] = None, dpt_end: Optional[str] = None
) -> str:
    """
    Refresh the has_reliable_ban_ids column of all the cities, department by
    department (optionally from dpt_start to dpt_end).
    Cities unknown to the BAN are set to None (see
    update_one_city_ban_ids_reliability). Any other failing check raises and
    stops the process: the departments already processed keep their values,
    and the run can be resumed with dpt_start.
    """
    dpts = dpts_list(dpt_start, dpt_end)

    checked_count = 0
    changed_count = 0
    unverifiable_count = 0

    for dpt in dpts:
        (
            dpt_checked_count,
            dpt_changed_count,
            dpt_unverifiable_count,
        ) = _update_dpt_cities_ban_ids_reliability(dpt)
        checked_count += dpt_checked_count
        changed_count += dpt_changed_count
        unverifiable_count += dpt_unverifiable_count

        logger.info(
            "BAN IDs reliability dpt %s done: %s cities checked, %s changed, "
            "%s unverifiable",
            dpt,
            dpt_checked_count,
            dpt_changed_count,
            dpt_unverifiable_count,
        )

    return (
        f"[{dpts[0]} to {dpts[-1]}] BAN IDs reliability: {checked_count} cities "
        f"checked, {changed_count} changed, {unverifiable_count} unverifiable"
    )


def update_dpt_cities_ban_ids_reliability(dpt: str) -> str:
    """
    Refresh the has_reliable_ban_ids column of all the cities of a department.
    Cities unknown to the BAN are set to None (see
    update_one_city_ban_ids_reliability). Any other failing check (BAN API
    error, ...) raises and stops the process.
    """
    checked_count, changed_count, unverifiable_count = (
        _update_dpt_cities_ban_ids_reliability(dpt)
    )

    return (
        f"[{dpt}] BAN IDs reliability: {checked_count} cities checked, "
        f"{changed_count} changed, {unverifiable_count} unverifiable"
    )


def _update_dpt_cities_ban_ids_reliability(dpt: str) -> tuple[int, int, int]:
    """
    Returns the number of cities checked, the number of cities changed and the
    number of cities unverifiable (unknown to the BAN).
    """
    insee_codes = (
        City.objects.filter(code_insee__startswith=dpt)
        .order_by("code_insee")
        .values_list("code_insee", flat=True)
    )

    checked_count = 0
    changed_count = 0
    unverifiable_count = 0

    for insee_code in insee_codes:
        changed, is_reliable = update_one_city_ban_ids_reliability(insee_code)
        if changed:
            changed_count += 1
        if is_reliable is None:
            unverifiable_count += 1
        checked_count += 1

        time.sleep(BAN_LOOKUP_DELAY)

    return checked_count, changed_count, unverifiable_count


def update_one_city_ban_ids_reliability(
    insee_code: str,
) -> tuple[bool, Optional[bool]]:
    """
    Ask the BAN whether the BAN IDs of the city are reliable and save the answer
    in the has_reliable_ban_ids column, only if the value has to change.
    Cities unknown to the BAN (eg: old cities merged into another one, still
    present in our City table) can't be verified: their value is set to None,
    meaning not reliable.
    Returns whether the column has been changed, and the new reliability value.
    """
    city = City.objects.defer("shape").get(code_insee=insee_code)

    # Paris, Lyon and Marseille are reliable only if all their districts are
    lookup_codes = CITIES_DISTRICTS.get(insee_code, [insee_code])
    is_reliable: Optional[bool] = True
    for code in lookup_codes:
        code_is_reliable = _ban_lookup_is_reliable(code)
        if code_is_reliable is None:
            logger.warning(
                "BAN IDs reliability: %s unknown to the BAN lookup, city %s "
                "set as unverifiable",
                code,
                insee_code,
            )
            is_reliable = None
            break
        if not code_is_reliable:
            is_reliable = False
            break

    if city.has_reliable_ban_ids == is_reliable:
        return False, is_reliable

    city.has_reliable_ban_ids = is_reliable
    city.save(update_fields=["has_reliable_ban_ids", "updated_at"])
    cache.delete(_reliable_ban_ids_cache_key(insee_code))

    return True, is_reliable


def has_city_reliable_ban_ids(insee_code: str) -> bool:
    """
    Are the BAN IDs of this city reliable? Districts codes of Paris, Lyon and
    Marseille are accepted. Cities which are unknown or have never been checked
    are considered not reliable.
    The answer is cached for 10 minutes to avoid querying the db thousand of times for a similar insee_code
    """
    city_insee_code = DISTRICTS_CITY.get(insee_code, insee_code)
    cache_key = _reliable_ban_ids_cache_key(city_insee_code)

    is_reliable = cache.get(cache_key)
    if is_reliable is None:
        is_reliable = _read_city_ban_ids_reliability(city_insee_code)
        cache.set(cache_key, is_reliable, timeout=RELIABLE_BAN_IDS_CACHE_TIMEOUT)

    return bool(is_reliable)


def _reliable_ban_ids_cache_key(insee_code: str) -> str:
    return f"city_reliable_ban_ids_{insee_code}"


def _read_city_ban_ids_reliability(insee_code: str) -> bool:
    value = (
        City.objects.filter(code_insee=insee_code)
        .values_list("has_reliable_ban_ids", flat=True)
        .first()
    )
    return value is True


def _ban_lookup_is_reliable(insee_code: str) -> Optional[bool]:
    """
    Returns None if the BAN lookup does not know the insee code (404).
    Reliability rules (see https://github.com/fab-geocommuns/RNB-coeur/issues/1037):
    - withBanId is true: reliable
    - withBanId is false and no street comes from a "bal" source: reliable
    - withBanId is false and at least one street comes from a "bal" source: not reliable
    withBanId may be absent from the response (seen on old BALs without any BAN ID):
    it is treated as false.
    """
    response = requests.get(
        BAN_LOOKUP_URL.format(insee_code=insee_code), timeout=BAN_LOOKUP_TIMEOUT
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    data = response.json()

    if data.get("withBanId"):
        return True

    for voie in data.get("voies", []):
        # "voies" mixes streets and "lieux-dits", we only look at the streets
        if voie.get("type") != "voie":
            continue

        sources = voie.get("sources") or []
        if "bal" in sources:
            return False

    return True
