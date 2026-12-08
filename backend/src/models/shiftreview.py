"""班段复核相关表的数据访问。"""
from uuid import uuid4

from psycopg.types.json import Jsonb

ORDER_SUMMARY = (
    "id, name, state, current_basis_version, recheck_threshold_pct, "
    "confirmed_fault_ids, created_at, updated_at, released_at"
)


def insert_order(conn, order_id, name, threshold, fault_ids, actor, request_key):
    return conn.execute(
        """INSERT INTO shift_review_orders
        (id, name, recheck_threshold_pct, confirmed_fault_ids, created_by, request_key)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT(created_by, request_key) DO NOTHING RETURNING id""",
        (order_id, name, threshold, Jsonb(fault_ids), actor, request_key),
    ).fetchone()


def find_by_request_key(conn, actor, request_key):
    return conn.execute(
        f"SELECT {ORDER_SUMMARY} FROM shift_review_orders WHERE created_by=%s AND request_key=%s",
        (actor, request_key),
    ).fetchone()


def lock_order(conn, order_id):
    return conn.execute(
        "SELECT * FROM shift_review_orders WHERE id=%s FOR UPDATE", (order_id,),
    ).fetchone()


def get_order(conn, order_id):
    return conn.execute("SELECT * FROM shift_review_orders WHERE id=%s", (order_id,)).fetchone()


def list_orders(conn, state, limit, offset):
    if state is None:
        where, args = "", ()
    else:
        where, args = " WHERE state=%s", (state,)
    return conn.execute(
        f"SELECT {ORDER_SUMMARY} FROM shift_review_orders{where} "
        "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (*args, limit, offset),
    ).fetchall()


def upsert_segment(conn, order_id, segment_code, meter_changed):
    return conn.execute(
        """INSERT INTO shift_review_segments(id, order_id, segment_code, meter_changed, status, reading_count)
        VALUES (%s,%s,%s,%s,'insufficient',0)
        ON CONFLICT(order_id, segment_code) DO UPDATE
        SET meter_changed=EXCLUDED.meter_changed, updated_at=now()
        RETURNING id""",
        (uuid4(), order_id, segment_code, meter_changed),
    ).fetchone()


def segment_id_map(conn, order_id):
    rows = conn.execute(
        "SELECT id, segment_code FROM shift_review_segments WHERE order_id=%s", (order_id,),
    ).fetchall()
    return {row["segment_code"]: row["id"] for row in rows}


def get_segment(conn, order_id, segment_code, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT * FROM shift_review_segments WHERE order_id=%s AND segment_code=%s{suffix}",
        (order_id, segment_code),
    ).fetchone()


def replace_segment_rows(conn, segment_id, standard_readings, lamps):
    conn.execute("DELETE FROM shift_standard_readings WHERE segment_id=%s", (segment_id,))
    conn.execute("DELETE FROM shift_lamp_readings WHERE segment_id=%s", (segment_id,))
    with conn.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO shift_standard_readings
            (segment_id, reading_index, phase, standard_lux, measured_lux)
            VALUES (%s,%s,%s,%s,%s)""",
            [(segment_id, row["reading_index"], row["phase"], row["standard_lux"], row["measured_lux"])
             for row in standard_readings],
        )
        cursor.executemany(
            "INSERT INTO shift_lamp_readings(segment_id, lamp_id, reference_lux, measured_lux) "
            "VALUES (%s,%s,%s,%s)",
            [(segment_id, row["lamp_id"], row["reference_lux"], row["measured_lux"]) for row in lamps],
        )


def append_standard_readings(conn, segment_id, readings):
    # reading_index 唯一冲突直接报错，由服务层转 409；读数只追加不覆盖。
    with conn.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO shift_standard_readings
            (segment_id, reading_index, phase, standard_lux, measured_lux)
            VALUES (%s,%s,%s,%s,%s)""",
            [(segment_id, row["reading_index"], row["phase"], row["standard_lux"], row["measured_lux"])
             for row in readings],
        )


def load_segments(conn, order_id):
    return conn.execute(
        "SELECT * FROM shift_review_segments WHERE order_id=%s ORDER BY segment_code", (order_id,),
    ).fetchall()


def load_standard_readings(conn, segment_id):
    return conn.execute(
        "SELECT reading_index, phase, standard_lux, measured_lux "
        "FROM shift_standard_readings WHERE segment_id=%s ORDER BY reading_index",
        (segment_id,),
    ).fetchall()


def load_lamps(conn, segment_id):
    return conn.execute(
        "SELECT lamp_id, reference_lux, measured_lux FROM shift_lamp_readings "
        "WHERE segment_id=%s ORDER BY lamp_id",
        (segment_id,),
    ).fetchall()


def update_segment_basis(conn, segment_id, status, reading_count, basis):
    conn.execute(
        "UPDATE shift_review_segments SET status=%s, reading_count=%s, basis=%s, updated_at=now() WHERE id=%s",
        (status, reading_count, Jsonb(basis), segment_id),
    )


def update_order_state(conn, order_id, state, basis_version):
    conn.execute(
        "UPDATE shift_review_orders SET state=%s, current_basis_version=%s, updated_at=now() WHERE id=%s",
        (state, basis_version, order_id),
    )


def insert_basis_event(conn, order_id, version, trigger, state, basis, actor):
    conn.execute(
        """INSERT INTO shift_basis_events
        (shift_order_id, basis_version, trigger, state, basis, actor_id)
        VALUES (%s,%s,%s,%s,%s,%s)""",
        (order_id, version, trigger, state, Jsonb(basis), actor),
    )


def list_basis_events(conn, order_id):
    return conn.execute(
        "SELECT basis_version, trigger, state, created_at FROM shift_basis_events "
        "WHERE shift_order_id=%s ORDER BY basis_version",
        (order_id,),
    ).fetchall()


def dispatch_recheck(conn, order_id, manifest, basis_version, actor):
    """幂等派发：(order_id, lamp_id) 唯一，重试不重复生成复校单。"""
    dispatched, existing = [], 0
    for row in manifest:
        if not row["dispatch_recheck"]:
            continue
        inserted = conn.execute(
            """INSERT INTO lamp_recheck_orders
            (id, shift_order_id, lamp_id, segment_code, basis_version, classification, created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(shift_order_id, lamp_id) DO NOTHING RETURNING id""",
            (uuid4(), order_id, row["lamp_id"], row["segment_code"],
             basis_version, row["classification"], actor),
        ).fetchone()
        if inserted:
            dispatched.append(row["lamp_id"])
        else:
            existing += 1
    return dispatched, existing


def list_recheck_orders(conn, order_id):
    return conn.execute(
        "SELECT * FROM lamp_recheck_orders WHERE shift_order_id=%s ORDER BY lamp_id",
        (order_id,),
    ).fetchall()


def mark_released(conn, order_id, snapshot):
    conn.execute(
        "UPDATE shift_review_orders SET state='released', released_basis=%s, "
        "released_at=now(), updated_at=now() WHERE id=%s",
        (Jsonb(snapshot), order_id),
    )
