from batid.models.building import EventType
from batid.utils.db import dictfetchall
from django.db import connection, transaction

# Event types linking a deactivated RNB ID to the RNB IDs which replaced it.
# - merge / split: the building(s) created by the event
# - revert_merge / revert_split: the original building(s) reactivated by the revert
LINEAGE_EVENT_TYPES = [
    EventType.MERGE.value,
    EventType.SPLIT.value,
    EventType.REVERT_MERGE.value,
    EventType.REVERT_SPLIT.value,
]


def event_origin_json(column: str) -> str:
    """SQL expression describing the origin of an event, from its event_origin column"""
    return f"""json_build_object(
        'type', {column} ->> 'source',
        'id',
        case
            when {column} ->> 'source' = 'contribution'
            then ({column} ->> 'contribution_id')::bigint
            when {column} ->> 'source' in ('import', 'data_fix')
            then ({column} ->> 'id')::bigint
            else null
        end
    )"""


# SQL expression describing the author of an event: needs the user joined as `u` and
# AUTHOR_ORG_JOIN
AUTHOR_JSON = """case
        when u.id is not null
        then json_build_object(
            'id', u.id,
            'username', u.username,
            'organization_name', author_org.name,
            'organization_short_name', author_org.short_name
        ) else null
    end"""

AUTHOR_ORG_JOIN = """LEFT JOIN LATERAL (
        SELECT o.name, o.short_name
        FROM batid_userprofile AS up
        JOIN batid_organization AS o ON up.organization_id = o.id
        WHERE up.user_id = u.id
        LIMIT 1
    ) AS author_org ON TRUE"""


def get_about_id(rnb_id: str) -> dict | None:
    """
    Tell what became of a RNB ID: its current state, the last event it went through,
    the active RNB IDs at the end of its lineage if it is inactive, and the events of
    its whole lineage.
    Returns None if the RNB ID is unknown.
    """

    q = f"""
    SELECT
        bdg.rnb_id,
        bdg.is_active,
        bdg.status,
        bdg.event_type,
        lower(bdg.sys_period) AS updated_at,
        {event_origin_json("bdg.event_origin")} AS event_origin,
        {AUTHOR_JSON} AS author
    FROM batid_building AS bdg
    LEFT JOIN auth_user AS u ON bdg.event_user_id = u.id
    {AUTHOR_ORG_JOIN}
    WHERE bdg.rnb_id = %(rnb_id)s
    """  # nosec B608: only constant SQL fragments are interpolated, user values are query parameters

    # The three queries read one snapshot of the database, so the response stays
    # coherent (eg is_active and lineage_events) if the building is merged or split
    # while they run. Postgres only accepts the isolation level before the first query
    # of a transaction: it is left as is when the caller already opened one.
    opens_transaction = not connection.in_atomic_block
    with transaction.atomic():
        with connection.cursor() as cursor:
            if opens_transaction:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            rows = dictfetchall(cursor, q, {"rnb_id": rnb_id})

        if not rows:
            return None

        about = rows[0]
        # An active RNB ID has not been replaced: it has no active children by
        # definition.
        about["last_active_children"] = (
            [] if about["is_active"] else get_last_active_children(rnb_id)
        )
        about["lineage_events"] = get_lineage_events(rnb_id)

    return about


def get_lineage_events(rnb_id: str) -> list[dict]:
    """
    Describe the lineage of a RNB ID: the merge, split and revert events leading to it
    (its ancestors) and from it (its descendants), intermediate inactive RNB IDs
    included. Events of siblings or co-parents which are neither ancestors nor
    descendants are left out.

    Each event gives the RNB IDs it deactivated (`from`) and the RNB IDs it made
    active (`to`): this holds for merges, splits and their reverts. Events are sorted
    by date. Events made in the same transaction share the same date. The author and
    origin of an event are the same on all its rows: they are read from any of them.
    """

    q = f"""
    -- A version of a building is linked to the event (event_id) which wrote it:
    -- - an active version: the building is in the "to" of the event, so the inactive
    --   buildings of this event (its "from") are its parents
    -- - an inactive version: the building is in the "from" of the event, so the active
    --   buildings of this event (its "to") are its children
    -- Going up follows the active versions only, going down the inactive ones only.
    WITH RECURSIVE lineage(rnb_id, event_id, upward) AS (
        SELECT %(rnb_id)s::varchar, NULL::uuid, direction.upward
        FROM (VALUES (TRUE), (FALSE)) AS direction(upward)

        -- UNION (and not UNION ALL) removes duplicated rows, which stops the recursion
        -- on cycles (eg a reverted merge leads back to the merge parents)
        UNION

        SELECT linked.rnb_id, ev.event_id, l.upward
        FROM lineage AS l
        -- Query both tables instead of the batid_building_with_history view: Postgres
        -- has no statistics on event_id through the UNION ALL view, so it estimates
        -- millions of rows instead of a few, which triggers a costly JIT compilation.
        CROSS JOIN LATERAL (
            SELECT cur.event_id
            FROM batid_building AS cur
            WHERE cur.rnb_id = l.rnb_id
            AND cur.event_type = ANY(%(event_types)s)
            AND cur.is_active = l.upward

            UNION

            SELECT hist.event_id
            FROM batid_building_history AS hist
            WHERE hist.rnb_id = l.rnb_id
            AND hist.event_type = ANY(%(event_types)s)
            AND hist.is_active = l.upward
        ) AS ev
        -- LEFT JOIN keeps an event even when nothing is found on the other side, eg
        -- a merge whose child was rewritten without history (some merges of
        -- 2025-02-25): the event is listed with an empty "to"
        LEFT JOIN LATERAL (
            SELECT cur.rnb_id
            FROM batid_building AS cur
            WHERE cur.event_id = ev.event_id
            AND cur.is_active <> l.upward

            UNION ALL

            SELECT hist.rnb_id
            FROM batid_building_history AS hist
            WHERE hist.event_id = ev.event_id
            AND hist.is_active <> l.upward
        ) AS linked ON TRUE
    ),
    event_rows AS (
        SELECT e.event_id, r.rnb_id, r.is_active, r.event_type, r.updated_at,
            r.event_user_id, r.event_origin
        FROM (
            SELECT DISTINCT event_id FROM lineage WHERE event_id IS NOT NULL
        ) AS e
        CROSS JOIN LATERAL (
            SELECT cur.rnb_id, cur.is_active, cur.event_type,
                lower(cur.sys_period) AS updated_at, cur.event_user_id, cur.event_origin
            FROM batid_building AS cur
            WHERE cur.event_id = e.event_id

            UNION ALL

            SELECT hist.rnb_id, hist.is_active, hist.event_type,
                lower(hist.sys_period) AS updated_at, hist.event_user_id,
                hist.event_origin
            FROM batid_building_history AS hist
            WHERE hist.event_id = e.event_id
        ) AS r
    ),
    events AS (
        SELECT
            event_id,
            min(event_type) AS event_type,
            min(updated_at) AS date,
            coalesce(
                array_agg(DISTINCT rnb_id ORDER BY rnb_id) FILTER (WHERE NOT is_active),
                '{{}}'
            ) AS "from",
            coalesce(
                array_agg(DISTINCT rnb_id ORDER BY rnb_id) FILTER (WHERE is_active),
                '{{}}'
            ) AS "to",
            min(event_user_id) AS event_user_id,
            (array_agg(event_origin))[1] AS event_origin
        FROM event_rows
        GROUP BY event_id
    )
    SELECT
        ev.event_id,
        ev.event_type,
        ev.date,
        ev."from",
        ev."to",
        {event_origin_json("ev.event_origin")} AS event_origin,
        {AUTHOR_JSON} AS author
    FROM events AS ev
    LEFT JOIN auth_user AS u ON ev.event_user_id = u.id
    {AUTHOR_ORG_JOIN}
    ORDER BY ev.date, ev.event_id
    """  # nosec B608: only constant SQL fragments are interpolated, user values are query parameters

    params: dict[str, str | list[str]] = {
        "rnb_id": rnb_id,
        "event_types": LINEAGE_EVENT_TYPES,
    }

    with connection.cursor() as cursor:
        return dictfetchall(cursor, q, params)


def get_last_active_children(rnb_id: str) -> list[str]:
    """
    Follow the lineage of a RNB ID and return the active RNB IDs at the end of it.

    An inactive building is linked to the buildings made active by the event which
    deactivated it (the event_id of its current version):
    - a merge parent leads to the merge child
    - a split parent leads to the split children
    - a reverted merge child leads back to the reactivated merge parents
    - a reverted split child leads back to the reactivated split parent
    Each linked building is then followed in its current state, until active
    buildings (or dead ends, eg a deactivation) are reached.
    """

    q = """
    WITH RECURSIVE lineage AS (
        SELECT bdg.rnb_id, bdg.is_active, bdg.event_id, bdg.event_type
        FROM batid_building AS bdg
        WHERE bdg.rnb_id = %(rnb_id)s

        -- UNION (and not UNION ALL) removes duplicated rows, which stops the recursion
        -- if a building is reached twice
        UNION

        SELECT next_bdg.rnb_id, next_bdg.is_active, next_bdg.event_id, next_bdg.event_type
        FROM lineage AS l
        -- Query both tables instead of the batid_building_with_history view: Postgres
        -- has no statistics on event_id through the UNION ALL view, so it estimates
        -- millions of rows instead of a few, which triggers a costly JIT compilation.
        CROSS JOIN LATERAL (
            SELECT cur.rnb_id
            FROM batid_building AS cur
            WHERE cur.event_id = l.event_id
            AND cur.is_active
            AND cur.rnb_id <> l.rnb_id

            UNION ALL

            SELECT hist.rnb_id
            FROM batid_building_history AS hist
            WHERE hist.event_id = l.event_id
            AND hist.is_active
            AND hist.rnb_id <> l.rnb_id
        ) AS linked
        JOIN batid_building AS next_bdg ON next_bdg.rnb_id = linked.rnb_id
        WHERE NOT l.is_active
        AND l.event_type = ANY(%(event_types)s)
    )
    SELECT DISTINCT rnb_id
    FROM lineage
    WHERE is_active AND rnb_id <> %(rnb_id)s
    ORDER BY rnb_id
    """

    params: dict[str, str | list[str]] = {
        "rnb_id": rnb_id,
        "event_types": LINEAGE_EVENT_TYPES,
    }

    with connection.cursor() as cursor:
        cursor.execute(q, params)
        return [row[0] for row in cursor.fetchall()]
