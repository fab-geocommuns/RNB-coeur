import json
import os
import random
import uuid
from datetime import date, datetime, timezone
from typing import Optional

import fiona
from batid.models import Building, BuildingImport, Candidate
from batid.services.administrative_areas import dpts_list
from batid.services.imports import building_import_history
from batid.services.source import BufferToCopy, Source
from batid.utils.db import copy_from_file
from batid.utils.geo import drop_z, fix_nested_shells
from celery import Signature, chain, chord
from django.contrib.gis.geos import GEOSGeometry
from django.db import DatabaseError, connection, transaction
from django.db.models import Sum


def create_bdtopo_full_import_tasks(dpt_list: list, release_date: str) -> chord:
    """The department chains run in parallel; the summary task runs once all of them
    succeeded, with the list of their skipped feature counts. A department failing
    for good means no summary."""

    chains = []

    bulk_launch_uuid = uuid.uuid4()

    for dpt in dpt_list:

        dpt_chain = create_bdtopo_dpt_import_tasks(dpt, release_date, bulk_launch_uuid)
        chains.append(dpt_chain)

    return chord(
        chains,
        Signature(
            "batid.tasks.report_bdtopo_import",
            kwargs={
                "bulk_launch_uuid": str(bulk_launch_uuid),
                "release_date": release_date,
            },
        ),
    )


def bdtopo_created_candidates(bulk_launch_uuid: str) -> int:
    """Candidates created by a BD Topo launch, counted once per department even when
    a department was replayed."""
    return (
        BuildingImport.objects.filter(
            import_source="bdtopo", bulk_launch_uuid=bulk_launch_uuid
        ).aggregate(total=Sum("candidate_created_count"))["total"]
        or 0
    )


def bdtopo_empty_departments(bulk_launch_uuid: str) -> list[str]:
    """Departments of a BD Topo launch that ended without any candidate."""
    departments = (
        BuildingImport.objects.filter(
            import_source="bdtopo",
            bulk_launch_uuid=bulk_launch_uuid,
            candidate_created_count=0,
        )
        .order_by("departement")
        .values_list("departement", flat=True)
    )
    return [dpt for dpt in departments if dpt]


def create_bdtopo_dpt_import_tasks(dpt: str, release_date: str, bulk_launch_id=None):

    src_params = bdtopo_src_params(dpt, release_date)

    dl_task = Signature(  # type: ignore[var-annotated]
        "batid.tasks.dl_source",
        args=["bdtopo", src_params],  # type: ignore[arg-type]
        immutable=True,
    )
    dl_task.set(priority=1)

    convert_task = Signature(  # type: ignore[var-annotated]
        "batid.tasks.convert_bdtopo",
        args=[src_params, bulk_launch_id],  # type: ignore[arg-type]
        immutable=True,
    )
    convert_task.set(priority=5)

    return chain(dl_task, convert_task)


def create_candidate_from_bdtopo(src_params, bulk_launch_uuid=None) -> int:
    """Create the candidates of one department and return the count of features
    skipped because of an error."""

    src = Source("bdtopo")
    src.set_params(src_params)

    building_import = building_import_history.insert_building_import(
        "bdtopo", bulk_launch_uuid, src_params["dpt"]
    )
    if (building_import.candidate_created_count or 0) > 0:
        # A replay of a run that already committed: its source folder may be gone
        print("-- candidates already created for this launch, skipped --")
        src.remove_uncompressed_folder()
        return 0

    path = src.find(src.filename)

    # Some IGN dates are invalid (60 seconds): reading them would skip the building
    with fiona.open(
        path, layer="batiment", include_fields=["cleabs", "construction_legere"]
    ) as layer:

        srid = int(layer.crs["init"].split(":")[1])

        candidates = []
        skipped_count = 0

        iterator = iter(layer)

        while True:
            try:
                feature = next(iterator)

                # Skip light constructions
                if feature["properties"]["construction_legere"] == True:
                    continue

                # Skip already known buildings
                if _known_bdtopo_id(feature["properties"]["cleabs"]):
                    continue

                candidate = _transform_bdtopo_feature(feature, srid)
                candidate = _add_import_info(candidate, building_import)
                candidate["source_version"] = src_params["date"]
                candidates.append(candidate)

            except StopIteration:
                break
            except DatabaseError:
                # A database failure would skip every following feature: fail the task
                raise
            except Exception as e:
                print(f"An unexpected error occurred: {e}")
                skipped_count += 1

    if candidates:
        _save_candidates(candidates=candidates, building_import=building_import)
    else:
        # Every building of the department is already known
        print("-- no new candidate --")

    print(f"- remove {src.uncompress_folder} folder")
    src.remove_uncompressed_folder()

    return skipped_count


def _save_candidates(*, candidates: list, building_import: BuildingImport) -> None:
    buffer = BufferToCopy()
    buffer.write_data(candidates)

    with open(buffer.path, "r") as f:
        with transaction.atomic():
            if _candidates_already_created(building_import):
                print("-- candidates already created for this launch, skipped --")
            else:
                print("-- transfer buffer to db --")
                _copy_candidates(
                    file=f,
                    columns=candidates[0].keys(),
                    candidates_count=len(candidates),
                    building_import=building_import,
                )

    print("- remove buffer")
    os.remove(buffer.path)


def _candidates_already_created(building_import: BuildingImport) -> bool:
    """Tell whether another run of this department already committed its candidates.
    Celery may replay convert_bdtopo after its COMMIT (acks_late), or run it twice at
    once when the download before it is replayed: both runs share the BuildingImport
    row. Must be called inside the COPY transaction: the lock serializes the runs."""
    building_import_history.lock_building_import(
        source="bdtopo",
        bulk_launch_uuid=building_import.bulk_launch_uuid,
        dpt=building_import.departement,
    )
    building_import.refresh_from_db(fields=["candidate_created_count"])
    return (building_import.candidate_created_count or 0) > 0


def _copy_candidates(
    *, file, columns, candidates_count: int, building_import: BuildingImport
) -> None:
    with connection.cursor() as cursor:

        # Allow for a long COPY operation
        timeout = 5 * 3600 * 1000  # 5 hours in milliseconds
        cursor.execute(f"SET statement_timeout = {timeout};")

        copy_from_file(
            cursor=cursor,
            file=file,
            table=Candidate._meta.db_table,
            columns=columns,
            sep=";",
        )

    building_import_history.increment_created_candidates(
        building_import, candidates_count
    )


def _known_bdtopo_id(bdtopo_id: str) -> bool:

    return Building.objects.filter(
        ext_ids__contains=[{"source": "bdtopo", "id": bdtopo_id}]
    ).exists()


def _transform_bdtopo_feature(feature, from_srid) -> dict:
    geom_wkt = feature_to_wkt(feature, from_srid)

    address_keys = []  # type: ignore[var-annotated]

    candidate_dict = {
        "shape": geom_wkt,
        "is_light": feature["properties"]["construction_legere"],
        "source": "bdtopo",
        "source_id": feature["properties"]["cleabs"],
        "address_keys": f"{{{','.join(address_keys)}}}",
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        # TODO: extract the function
        "random": random.randint(0, 1000000000),
    }

    return candidate_dict


def _add_import_info(candidate, building_import: BuildingImport):
    candidate["created_by"] = json.dumps({"source": "import", "id": building_import.id})
    return candidate


def feature_to_wkt(feature, from_srid):

    geojson = {
        "type": feature["geometry"]["type"],
        "coordinates": drop_z(feature["geometry"]["coordinates"]),
    }

    # From shapely geom to GEOS geometry
    geom = GEOSGeometry(json.dumps(geojson))
    geom.srid = from_srid

    # From local SRID to WGS84
    geom.transform(4326)

    # Eventually, fix nested shells
    if not geom.valid and "Nested shells" in geom.valid_reason:
        geom = fix_nested_shells(geom)

    return geom.wkt


def bdtopo_src_params(dpt: str, date: str) -> dict:

    dpt = dpt.zfill(3)
    projection = _bdtopo_dpt_projection(dpt)

    return {
        "dpt": dpt,
        "projection": projection,
        "date": date,
    }


def _bdtopo_dpt_projection(dpt: str) -> str:

    default_proj = "LAMB93"

    projs = {
        "971": "RGAF09UTM20",
        "972": "RGAF09UTM20",
        "973": "UTM22RGFG95",
        "974": "RGR92UTM40S",
        "975": "RGSPM06U21",
        "976": "RGM04UTM38S",
        "977": "RGAF09UTM20",
        "978": "RGAF09UTM20",
    }

    return projs.get(dpt, default_proj)


def bdtopo_recente_release_date(before: Optional[date] = None) -> str:  # type: ignore[return]

    # If no date is provided, we use the current date
    if before is None:
        before = datetime.now().date()

    # First we get an ordred list of all release dates
    release_dates = sorted(
        [datetime.strptime(date, "%Y-%m-%d").date() for date in _bdtopo_release_dates()]
    )

    for idx, date in enumerate(release_dates):
        if date >= before:

            # Return the previous release date
            return release_dates[idx - 1].strftime("%Y-%m-%d")


def _bdtopo_release_dates() -> list:

    # Those are official IGN **internal** release dates.
    # They are made public 3 to 4 weeks later to the public. This delay is not fixed and can vary.

    return [
        #
        "2024-03-15",
        "2024-06-15",
        "2024-09-15",
        "2024-12-15",
        #
        "2025-03-15",
        "2025-06-15",
        "2025-09-15",
        "2025-12-15",
        #
        "2026-03-15",
        "2026-06-15",
        "2026-09-15",
        "2026-12-15",
        #
        "2027-03-15",
        "2027-06-15",
        "2027-09-15",
        "2027-12-15",
        #
        "2028-03-15",
        "2028-06-15",
        "2028-09-15",
        "2028-12-15",
        #
        "2029-03-15",
        "2029-06-15",
        "2029-09-15",
        "2029-12-15",
        #
        "2030-03-15",
        "2030-06-15",
        "2030-09-15",
        "2030-12-15",
    ]


def bdtopo_dpts_list(dpt_start: str = None, dpt_end: str = None):  # type: ignore[assignment]

    # Terres australes et antarctiques françaises (984),
    # Wallis-et-Futuna (986),
    # Polynésie française (987),
    # Nouvelle-Calédonie (988),
    # Île Clipperton (989),
    # are not available in BD Topo

    all_dpts = dpts_list(dpt_start, dpt_end)
    return [dpt for dpt in all_dpts if dpt not in ["986", "987", "984", "988", "989"]]
