import csv
import logging
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable, Optional
from uuid import UUID

from batid.exceptions import (
    BalAddressConflict,
    BANBadRequest,
    BANBadResultType,
    BANBanIdMismatch,
    BANCleInteropConflict,
    BANUnknownCleInterop,
)
from batid.models import Address, Building, BuildingImport
from batid.services.ban_address import resolve_local_ban_address
from batid.services.bdg_status import BuildingStatus
from batid.services.imports import building_import_history
from batid.services.RNB_team_user import get_RNB_team_user
from batid.services.source import Source, remove_after_task_success
from batid.utils.db import dictfetchall
from batid.utils.geo import radius_in_degrees
from celery import Signature
from django.contrib.gis.geos import Point
from django.db import connection, transaction

logger = logging.getLogger(__name__)

# The BAL files give the BAN IDs in the uid_adresse column, eg
# " @a:<address BAN ID> @v:<street BAN ID> @c:<city BAN ID>". The column is
# empty for the cities whose BAL holds no BAN ID.
UID_ADRESSE_BAN_ID = re.compile(r"@a:(\S+)")


@dataclass(frozen=True)
class BalAddress:
    """The address of a BAL file row"""

    point: Point
    cle_interop: str
    # None if the row has none, or if it can not be used to find the address (see
    # keys_with_several_ban_ids)
    ban_id: Optional[UUID]


def create_all_bal_links_tasks(dpts: list):

    tasks = []

    bulk_launch_uuid = uuid.uuid4()

    for dpt in dpts:
        dpt_tasks = _create_bal_links_dpt_tasks(dpt, bulk_launch_uuid)
        tasks.append(dpt_tasks)

    return tasks


def _create_bal_links_dpt_tasks(dpt: str, bulk_launch_uuid=None):

    tasks = []
    src_params = {
        "dpt": dpt,
    }

    # 1) We download the BAL file
    dl_task = Signature(  # type: ignore[var-annotated]
        "batid.tasks.dl_source",
        args=["bal", src_params],  # type: ignore[arg-type]
        immutable=True,
    )
    tasks.append(dl_task)

    # 2) We create links between BAL and RNB
    links_task = Signature(  # type: ignore[var-annotated]
        "batid.tasks.create_dpt_bal_rnb_links",
        args=[src_params, bulk_launch_uuid],  # type: ignore[arg-type]
        immutable=True,
    )
    tasks.append(links_task)

    return tasks


def filter_by_position(rows: list) -> list:
    """
    For each cle_interop, keep only rows whose position is "bâtiment" if any such
    row exists. Otherwise keep all rows for that cle_interop.
    """
    batiment_rows: dict[str, list] = {}
    other_rows: dict[str, list] = {}

    for row in rows:
        key = row["cle_interop"]
        if row["position"] == "bâtiment":
            batiment_rows.setdefault(key, []).append(row)
        else:
            other_rows.setdefault(key, []).append(row)

    result = []
    all_keys = set(batiment_rows) | set(other_rows)
    for key in all_keys:
        if key in batiment_rows:
            result.extend(batiment_rows[key])
        else:
            result.extend(other_rows[key])

    return result


def create_dpt_bal_rnb_links(src_params: dict, bulk_launch_uuid=None):

    dpt = src_params["dpt"]
    logger.info("BAL import dpt %s: starting", dpt)

    src = Source("bal")
    src.set_params(src_params)

    building_import = building_import_history.insert_building_import(
        "bal", bulk_launch_uuid, dpt
    )
    # A replay (Celery retry or redelivery) reuses the row and goes through every row
    # of the file again: refusals are counted from zero. Links already created are
    # skipped (see _known_building_address_link), so their count is kept.
    building_import.building_refused_count = 0
    building_import.save()

    total_updated = 0
    total_refused = 0
    batch_num = 0

    with open(src.find(src.filename), "r") as f:
        # On the whole file: the BAN ID of a not certified row may be the one held
        # by our address, or the one the BAN API gives to the key
        ambiguous_keys = keys_with_several_ban_ids(csv.DictReader(f, delimiter=";"))
        f.seek(0)
        reader = csv.DictReader(f, delimiter=";")
        certified_rows = [row for row in reader if row["certification_commune"] != "0"]

    filtered_rows = filter_by_position(certified_rows)

    batch = []

    for row in filtered_rows:

        bal_address = BalAddress(
            point=Point(float(row["long"]), float(row["lat"]), srid=4326),
            cle_interop=row["cle_interop"],
            ban_id=None if row["cle_interop"] in ambiguous_keys else row_ban_id(row),
        )

        batch.append(bal_address)
        if len(batch) >= 1000:
            batch_num += 1
            updated, refused = process_batch(batch, building_import)
            total_updated += updated
            total_refused += refused
            batch = []

    if len(batch) > 0:
        batch_num += 1
        updated, refused = process_batch(batch, building_import)
        total_updated += updated
        total_refused += refused

    # We remove the source file
    remove_after_task_success(src.find(src.filename))

    logger.info(
        "BAL import dpt %s done: %d batches, %d links created, %d refused",
        dpt,
        batch_num,
        total_updated,
        total_refused,
    )

    return {
        "dpt": dpt,
        "total_updated": total_updated,
        "total_refused": total_refused,
    }


def row_ban_id(row: dict) -> Optional[UUID]:
    """The address BAN ID of a BAL file row, if any. An invalid one is
    ignored."""
    match = UID_ADRESSE_BAN_ID.search(row.get("uid_adresse") or "")
    if not match:
        return None

    try:
        return UUID(match.group(1))
    except ValueError:
        logger.warning(
            "Invalid BAN ID %s ignored, BAL row %s", match.group(1), row["cle_interop"]
        )
        return None


def keys_with_several_ban_ids(rows: Iterable[dict]) -> set[str]:
    """
    The interop keys to which the rows give several BAN IDs, eg one by entrance
    of the same street number. We hold one address by key: it can hold only one
    of these BAN IDs, so these rows are matched by their key only.
    """
    ban_ids_by_key: dict[str, set[UUID]] = defaultdict(set)
    for row in rows:
        ban_id = row_ban_id(row)
        if ban_id is not None:
            ban_ids_by_key[row["cle_interop"]].add(ban_id)

    return {key for key, ban_ids in ban_ids_by_key.items() if len(ban_ids) > 1}


def find_bdg_to_link(address_point: Point) -> Optional[Building]:
    """The single real building the address point falls on, or the single
    building of its plot."""
    with connection.cursor() as cursor:

        # Simple Intersects approach first
        matching_rnb_id = _match_bdg_intersecting(cursor, address_point)

        if matching_rnb_id is None:

            # There was no match
            # We try the more complex plot-based approach

            matching_rnb_id = _match_bdg_on_plot(cursor, address_point)

    if matching_rnb_id is None:
        return None

    return Building.objects.get(rnb_id=matching_rnb_id)


def find_address_to_link(bal_address: BalAddress) -> Optional[Address]:
    """
    The local address of a BAL row, found as resolve_local_ban_address does: by
    its BAN ID first, then by its key among the addresses without BAN ID.
    Without BAN ID, by its key only.
    Returns None if no local address matches: the address is then created
    from the BAN API (see Address.create_address_from_api), which also settles
    a key held by an address with another BAN ID. Raises BalAddressConflict if
    the key is held by several addresses which can not be told apart.
    """
    match = resolve_local_ban_address(bal_address.cle_interop, bal_address.ban_id)
    addresses = list(match.addresses.defer("ban_update_details"))

    if len(addresses) > 1:
        # The key is held in several cases (eg "abc" and "ABC"): the old
        # behaviour, an exact key lookup, is kept
        exact = [a for a in addresses if a.cle_interop == bal_address.cle_interop]
        if len(exact) != 1:
            raise BalAddressConflict(
                f"BAL row {bal_address.cle_interop}: key held by internal_id="
                f"{[a.internal_id for a in addresses]}"
            )
        return exact[0]

    if addresses:
        return addresses[0]

    return None


def _match_bdg_intersecting(cursor, address_point: Point) -> Optional[str]:

    on_bdg_sql = """
        SELECT bdg.rnb_id
        FROM batid_building as bdg
        WHERE ST_Intersects(bdg.shape, %(address_point)s)
        AND bdg.status = ANY(%(status)s)
        AND bdg.is_active = TRUE
    """

    params = {
        "address_point": f"{address_point}",
        "status": list(BuildingStatus.REAL_BUILDINGS_STATUS),
    }

    rows = dictfetchall(cursor, on_bdg_sql, params)

    if len(rows) != 1:
        return None

    return rows[0]["rnb_id"]


def _match_bdg_on_plot(cursor, address_point: Point) -> Optional[str]:
    """

    This function tries to create a link between a BAL address and a BDG via the plot.

    We want to be SUPER conservative with this approach.
    There are many many edge cases where this can go wrong.
    So we add the following constraints:
    - The address point must be within 5 meters of one and only one plot
    - Any building with more than 50% of its area on that plot is considered as belonging to that plot
    - The plot must have one and only one building matching the above condition
    - The matching building should have 90+% of its area on that plot
    - The building must be active and with a "real" status
    """

    # First, we check how many plots are nearby (within 5 meters) of the address point. If there is not exactly one, we give up immediately
    # The bbox pre-filter lets the planner use the geometry index
    close_plots_sql = """
        select shape, st_area(shape::geography) as area
        from batid_plot
        where shape && ST_Expand(%(address_point)s::geometry, %(radius_deg)s)
        and st_dwithin(%(address_point)s, shape::geography, 5)
    """

    plots = dictfetchall(
        cursor,
        close_plots_sql,
        {
            "address_point": f"{address_point}",
            "radius_deg": radius_in_degrees(radius_m=5, geom=address_point),
        },
    )

    if len(plots) != 1:
        return None

    # We avoid plot bigger than 50_000m2
    # This value is somewhat arbitrary, we met one edge case which can be avoided by ignoring very big plots.
    if plots[0]["area"] > 50_000:
        return None

    # Second, we get all buildings intersecting the plot, and check how much of their area is on the plot.
    # If there is not exactly one building with more than 50% of its area on the plot, we give up

    plot_shape = plots[0]["shape"]

    bdgs_on_plot_sql = """
        select bdg.rnb_id,
        CASE WHEN ST_Area(bdg.shape) = 0 THEN 1 ELSE St_Area(ST_Intersection(bdg.shape, %(plot_shape)s)) / St_Area(bdg.shape) END AS bdg_cover_ratio
        from batid_building as bdg
        where st_intersects(bdg.shape, %(plot_shape)s)
        AND bdg.status = ANY(%(status)s)
        AND bdg.is_active = true
    """

    bdgs_on_plot = dictfetchall(
        cursor,
        bdgs_on_plot_sql,
        {
            "plot_shape": f"{plot_shape}",
            "status": list(BuildingStatus.REAL_BUILDINGS_STATUS),
        },
    )

    # We check how many buidldings have more than 50% of their area on the plot
    candidate_bdgs = [bdg for bdg in bdgs_on_plot if bdg["bdg_cover_ratio"] >= 0.5]

    if len(candidate_bdgs) != 1:
        return None

    # We check that the matching building has 90+% of its area on the plot, otherwise we consider the match too weak
    if candidate_bdgs[0]["bdg_cover_ratio"] < 0.9:
        return None

    return candidate_bdgs[0]["rnb_id"]


def find_and_update_bdg(
    bal_address: BalAddress, bdg_import_id: int
) -> Optional[Building]:
    """
    Link the address of a BAL row to the building it falls on:
    1. the building is searched first: most rows have none, the address is not
       looked up for them;
    2. the local address is found (see find_address_to_link), or created from
       the BAN API (see Address.create_address_from_api);
    3. the link is dropped if it exists or has existed: an import can not undo
       a contribution removing it;
    4. the address is added to the building.
    Returns the updated building, None if no link is created. Raises
    BalAddressConflict, BANCleInteropConflict, BANBanIdMismatch (the BAN gives
    the key another BAN ID than the row) and the BAN API errors.
    """
    bdg_to_link = find_bdg_to_link(bal_address.point)
    if bdg_to_link is None:
        return None

    address = find_address_to_link(bal_address)
    if address is None:
        # May return an existing address, eg one whose BAN ID the BAN renewed
        address = Address.create_address_from_api(
            bal_address.ban_id, bal_address.cle_interop
        )

    if _known_building_address_link(address.internal_id, bdg_to_link.rnb_id):
        return None

    bdg_addresses = (
        Address.cle_interop_from_internal_ids(bdg_to_link.addresses_internal_id) or []
    )
    bdg_addresses.append(address.cle_interop)

    bdg_to_link.update(
        user=get_RNB_team_user(),
        event_origin={"source": "import", "id": bdg_import_id},
        addresses_cle_interop=bdg_addresses,
        status=None,
    )

    return bdg_to_link


def process_batch(batch: list, bdg_import: BuildingImport) -> tuple[int, int]:

    with transaction.atomic():

        updated_count = 0
        refused_count = 0
        for bal_address in batch:

            try:
                updated_bdg = find_and_update_bdg(bal_address, bdg_import.id)

                if isinstance(updated_bdg, Building):
                    updated_count += 1
            # BANAPIDown is not a refusal: it rolls the batch back and fails the task
            except BalAddressConflict as conflict:
                logger.info("BAL row refused: %s", conflict)
                refused_count += 1
                continue
            except (
                BANUnknownCleInterop,
                BANBadRequest,
                BANBadResultType,
                BANBanIdMismatch,
                BANCleInteropConflict,
            ) as _:
                refused_count += 1
                continue

        bdg_import.building_refused_count += refused_count  # type: ignore
        bdg_import.building_updated_count += updated_count  # type: ignore
        bdg_import.save()

    logger.info(
        "Batch done: size=%d, links_created=%d, refused=%d",
        len(batch),
        updated_count,
        refused_count,
    )

    return updated_count, refused_count


def _known_building_address_link(address_internal_id: int, rnb_id: str) -> bool:
    """Is or has the address ever been linked to the building?"""

    q = """
        select 1
        from batid_building_with_history as bdg
        where bdg.rnb_id = %(rnb_id)s
        and %(address_internal_id)s = any(bdg.addresses_internal_id)
    """

    params = {
        "rnb_id": rnb_id,
        "address_internal_id": address_internal_id,
    }

    with connection.cursor() as cursor:
        rows = dictfetchall(cursor, q, params)

    return len(rows) > 0
