-- 班段复核：换表零点依据、全批复校清单与幂等复校单
CREATE TABLE shift_review_orders (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE CHECK (char_length(name) BETWEEN 3 AND 120),
    created_by uuid REFERENCES users(id),
    state text NOT NULL DEFAULT 'paused'
        CHECK (state IN ('paused','ready','released')),
    recheck_threshold_pct numeric(10,4) NOT NULL CHECK (recheck_threshold_pct BETWEEN 0.5 AND 50),
    confirmed_fault_ids jsonb NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(confirmed_fault_ids) = 'array'),
    current_basis_version integer NOT NULL DEFAULT 0,
    released_basis jsonb,
    released_at timestamptz,
    request_key text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (created_by, request_key)
);

CREATE TABLE shift_review_segments (
    id uuid PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES shift_review_orders(id) ON DELETE CASCADE,
    segment_code text NOT NULL CHECK (char_length(segment_code) BETWEEN 1 AND 24),
    meter_changed boolean NOT NULL DEFAULT false,
    status text NOT NULL
        CHECK (status IN ('insufficient','single_basis','dual_basis')),
    reading_count integer NOT NULL CHECK (reading_count >= 0),
    basis jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (order_id, segment_code)
);

CREATE TABLE shift_standard_readings (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    segment_id uuid NOT NULL REFERENCES shift_review_segments(id) ON DELETE CASCADE,
    reading_index integer NOT NULL CHECK (reading_index >= 0),
    phase text NOT NULL CHECK (phase IN ('pre','post','unknown')),
    standard_lux numeric(12,4) NOT NULL CHECK (standard_lux BETWEEN 20 AND 1500),
    measured_lux numeric(12,4) NOT NULL CHECK (measured_lux BETWEEN 1 AND 3000),
    UNIQUE (segment_id, reading_index)
);

CREATE TABLE shift_lamp_readings (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    segment_id uuid NOT NULL REFERENCES shift_review_segments(id) ON DELETE CASCADE,
    lamp_id text NOT NULL CHECK (char_length(lamp_id) BETWEEN 1 AND 48),
    reference_lux numeric(12,4) NOT NULL CHECK (reference_lux BETWEEN 20 AND 1500),
    measured_lux numeric(12,4) NOT NULL CHECK (measured_lux BETWEEN 1 AND 3000),
    UNIQUE (segment_id, lamp_id)
);

CREATE TABLE lamp_recheck_orders (
    id uuid PRIMARY KEY,
    shift_order_id uuid NOT NULL REFERENCES shift_review_orders(id) ON DELETE CASCADE,
    lamp_id text NOT NULL CHECK (char_length(lamp_id) BETWEEN 1 AND 48),
    segment_code text NOT NULL,
    basis_version integer NOT NULL,
    classification text NOT NULL CHECK (classification IN
        ('confirmed_fault','dual_basis_outlier','post_change_dimming','pre_change_only')),
    dispatch_status text NOT NULL DEFAULT 'dispatched'
        CHECK (dispatch_status IN ('dispatched','closed','cancelled')),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    -- 重试不重复派发复校单：同一入库单同一盏灯只允许一张复校单
    UNIQUE (shift_order_id, lamp_id)
);

CREATE TABLE shift_basis_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shift_order_id uuid NOT NULL REFERENCES shift_review_orders(id) ON DELETE CASCADE,
    basis_version integer NOT NULL,
    trigger text NOT NULL CHECK (trigger IN ('intake','late_submission')),
    state text NOT NULL CHECK (state IN ('paused','ready','released')),
    basis jsonb NOT NULL,
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (shift_order_id, basis_version)
);

CREATE INDEX shift_orders_recent ON shift_review_orders (created_at DESC, id DESC);
CREATE INDEX shift_orders_state ON shift_review_orders (state, created_at DESC);
CREATE INDEX shift_segments_order ON shift_review_segments (order_id, segment_code);
CREATE INDEX shift_standard_segment ON shift_standard_readings (segment_id, reading_index);
CREATE INDEX shift_lamps_segment ON shift_lamp_readings (segment_id, lamp_id);
CREATE INDEX recheck_dispatch_lookup
    ON lamp_recheck_orders (shift_order_id, lamp_id)
    WHERE dispatch_status = 'dispatched';
CREATE INDEX shift_basis_events_lookup ON shift_basis_events (shift_order_id, basis_version DESC);
