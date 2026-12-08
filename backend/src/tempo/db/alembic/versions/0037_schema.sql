-- Tempo's schema at revision 0037 (migration 0037_schema.py): the 37 former migrations
-- squashed. Written by pg_dump --schema-only (its checks « x IN (...) » as the migrations wrote
-- them, which PostgreSQL stores as the dump shows them), then the rows the migrations added (UMONS
-- places and aliases, the night condition « Nuit » of the default activity hours).

CREATE TABLE public.activity (
    id uuid NOT NULL,
    kind character varying(10) NOT NULL,
    title character varying(300) NOT NULL,
    notes text DEFAULT ''::text NOT NULL,
    duration_minutes integer,
    earliest_start_at timestamp with time zone NOT NULL,
    latest_end_at timestamp with time zone,
    place_id character varying(50),
    status character varying(20) DEFAULT 'active'::character varying NOT NULL,
    source character varying(20) DEFAULT 'manual'::character varying NOT NULL,
    source_ref character varying(700),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    user_modified boolean DEFAULT false NOT NULL,
    scheduling character varying(10) DEFAULT 'flexible'::character varying NOT NULL,
    all_day boolean DEFAULT false NOT NULL,
    busy boolean DEFAULT true NOT NULL,
    series_id uuid,
    occurrence_key character varying(40),
    indoor boolean DEFAULT false NOT NULL,
    late_allowed boolean DEFAULT true,
    session_min integer,
    session_max integer,
    travel_to boolean DEFAULT true NOT NULL,
    travel_back boolean DEFAULT true NOT NULL,
    depart_place_id character varying(50),
    received jsonb,
    CONSTRAINT ck_activity_duration_known CHECK (((duration_minutes IS NOT NULL) OR ((status)::text = 'to_confirm'::text))),
    CONSTRAINT ck_activity_fixed_end CHECK (((latest_end_at IS NOT NULL) OR ((scheduling)::text = 'flexible'::text))),
    CONSTRAINT ck_activity_kind CHECK ((kind IN ('study', 'task', 'training', 'race', 'personal', 'class'))),
    CONSTRAINT ck_activity_positive_duration CHECK (((duration_minutes IS NULL) OR (duration_minutes > 0))),
    CONSTRAINT ck_activity_race_fixed CHECK ((((kind)::text <> 'race'::text) OR ((scheduling)::text = 'fixed'::text))),
    CONSTRAINT ck_activity_scheduling CHECK ((scheduling IN ('fixed', 'flexible'))),
    CONSTRAINT ck_activity_session_bounds CHECK ((((session_min IS NULL) = (session_max IS NULL)) AND ((session_min IS NULL) OR ((0 < session_min) AND (session_min <= session_max))))),
    CONSTRAINT ck_activity_window CHECK (((latest_end_at IS NULL) OR (latest_end_at > earliest_start_at)))
);

CREATE TABLE public.app_setting (
    key character varying(100) NOT NULL,
    value jsonb NOT NULL
);

CREATE TABLE public.audit_entry (
    id uuid NOT NULL,
    at timestamp with time zone NOT NULL,
    actor character varying(50) NOT NULL,
    action character varying(50) NOT NULL,
    entity character varying(50) NOT NULL,
    entity_id character varying(64) NOT NULL,
    details jsonb NOT NULL
);

CREATE TABLE public.base_location (
    id uuid NOT NULL,
    place_id character varying(50) NOT NULL,
    start_day date NOT NULL,
    length_days integer NOT NULL,
    every_days integer NOT NULL,
    CONSTRAINT ck_base_location_length_positive CHECK ((length_days >= 1)),
    CONSTRAINT ck_base_location_within_cycle CHECK ((every_days >= length_days))
);

CREATE TABLE public.class_attendance (
    activity_id uuid NOT NULL,
    absent boolean NOT NULL,
    arrive_at timestamp with time zone,
    leave_at timestamp with time zone,
    CONSTRAINT ck_class_attendance_shape CHECK ((absent = ((arrive_at IS NULL) AND (leave_at IS NULL))))
);

CREATE TABLE public.conversation_turn (
    id uuid NOT NULL,
    conversation_id character varying(100) NOT NULL,
    role character varying(10) NOT NULL,
    content text NOT NULL,
    created_at timestamp with time zone NOT NULL
);

CREATE TABLE public.job_run (
    name character varying(50) NOT NULL,
    last_started_at timestamp with time zone,
    last_finished_at timestamp with time zone,
    last_status character varying(20) DEFAULT 'never'::character varying NOT NULL,
    last_error text,
    last_success_at timestamp with time zone
);

CREATE TABLE public.notification (
    id uuid NOT NULL,
    kind character varying(40) NOT NULL,
    title character varying(300) NOT NULL,
    message text NOT NULL,
    dedupe_key character varying(300) NOT NULL,
    created_at timestamp with time zone NOT NULL,
    acknowledged_at timestamp with time zone,
    due_at timestamp with time zone,
    resolved_at timestamp with time zone
);

CREATE TABLE public.phone_position (
    entity_id character varying(255) NOT NULL,
    latitude double precision NOT NULL,
    longitude double precision NOT NULL,
    accuracy_m double precision NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    received_at timestamp with time zone NOT NULL,
    CONSTRAINT ck_phone_position_accuracy_non_negative CHECK ((accuracy_m >= (0)::double precision)),
    CONSTRAINT ck_phone_position_latitude_range CHECK (((latitude >= ('-90'::integer)::double precision) AND (latitude <= (90)::double precision))),
    CONSTRAINT ck_phone_position_longitude_range CHECK (((longitude >= ('-180'::integer)::double precision) AND (longitude <= (180)::double precision)))
);

CREATE TABLE public.place (
    id character varying(50) NOT NULL,
    name character varying(200) NOT NULL,
    latitude double precision NOT NULL,
    longitude double precision NOT NULL,
    motis_stop_id character varying(300),
    CONSTRAINT ck_place_latitude_range CHECK (((latitude >= ('-90'::integer)::double precision) AND (latitude <= (90)::double precision))),
    CONSTRAINT ck_place_longitude_range CHECK (((longitude >= ('-180'::integer)::double precision) AND (longitude <= (180)::double precision)))
);

CREATE TABLE public.place_access (
    id uuid NOT NULL,
    place_id character varying(50) NOT NULL,
    access_place_id character varying(50) NOT NULL,
    access_minutes integer NOT NULL,
    start_at timestamp with time zone,
    end_at timestamp with time zone,
    CONSTRAINT ck_place_access_access_minutes_positive CHECK ((access_minutes > 0)),
    CONSTRAINT ck_place_access_access_other CHECK (((access_place_id)::text <> (place_id)::text)),
    CONSTRAINT ck_place_access_period_complete CHECK (((start_at IS NULL) = (end_at IS NULL))),
    CONSTRAINT ck_place_access_positive_duration CHECK ((end_at > start_at))
);

CREATE TABLE public.place_alias (
    alias character varying(500) NOT NULL,
    place_id character varying(50) NOT NULL
);

CREATE TABLE public.plan_item (
    id uuid NOT NULL,
    kind character varying(10) NOT NULL,
    activity_id uuid,
    anchor character varying(200),
    start_at timestamp with time zone NOT NULL,
    end_at timestamp with time zone NOT NULL,
    state character varying(20),
    locked boolean DEFAULT false NOT NULL,
    origin_id character varying(50),
    destination_id character varying(50),
    journey jsonb,
    observed jsonb,
    version_id uuid,
    CONSTRAINT ck_plan_item_activity_ref CHECK ((((kind)::text = 'session'::text) = (activity_id IS NOT NULL))),
    CONSTRAINT ck_plan_item_kind CHECK ((kind IN ('session', 'travel'))),
    CONSTRAINT ck_plan_item_lock_only_session CHECK ((((kind)::text = 'session'::text) OR (NOT locked))),
    CONSTRAINT ck_plan_item_positive_duration CHECK ((((kind)::text = 'travel'::text) OR (end_at > start_at)))
);

CREATE TABLE public.planned_location (
    id uuid NOT NULL,
    place_id character varying(50) NOT NULL,
    start_at timestamp with time zone NOT NULL,
    end_at timestamp with time zone NOT NULL,
    travel_to boolean DEFAULT true NOT NULL,
    travel_back boolean DEFAULT true NOT NULL,
    CONSTRAINT ck_planned_location_positive_duration CHECK ((end_at > start_at))
);

CREATE TABLE public.proposal (
    id uuid NOT NULL,
    kind character varying(40) NOT NULL,
    title character varying(300) NOT NULL,
    details jsonb NOT NULL,
    dedupe_key character varying(300) NOT NULL,
    status character varying(20) DEFAULT 'pending'::character varying NOT NULL,
    created_at timestamp with time zone NOT NULL,
    decided_at timestamp with time zone,
    input_revision character varying(64),
    user_id character varying(100),
    conversation_id character varying(100),
    expires_at timestamp with time zone,
    CONSTRAINT ck_proposal_status CHECK ((status IN ('pending', 'approved', 'rejected', 'obsolete')))
);

CREATE TABLE public.recurrence_series (
    id uuid NOT NULL,
    rrule character varying(500) NOT NULL,
    dtstart timestamp with time zone NOT NULL,
    timezone character varying(64) NOT NULL,
    template jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    ended_at timestamp with time zone
);

CREATE TABLE public.reminder (
    id uuid NOT NULL,
    message character varying(300) NOT NULL,
    target_type character varying(10) NOT NULL,
    target_id character varying(64),
    offset_minutes integer DEFAULT 0 NOT NULL,
    remind_at timestamp with time zone,
    rrule character varying(300),
    status character varying(10) DEFAULT 'active'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_reminder_status CHECK ((status IN ('active', 'cancelled', 'done'))),
    CONSTRAINT ck_reminder_target_type CHECK ((target_type IN ('time', 'activity')))
);

CREATE TABLE public.replan_state (
    singleton boolean DEFAULT true NOT NULL,
    revision uuid,
    requested_at timestamp with time zone,
    attempt_at timestamp with time zone,
    attempt_revision uuid,
    CONSTRAINT ck_replan_state_one_row CHECK (singleton),
    CONSTRAINT ck_replan_state_request_complete CHECK (((revision IS NULL) = (requested_at IS NULL)))
);

CREATE TABLE public.schedule_version (
    id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    state character varying(20) NOT NULL,
    solver_status character varying(20) NOT NULL,
    summary jsonb NOT NULL
);

CREATE TABLE public.slot (
    id uuid NOT NULL,
    wanted boolean NOT NULL,
    weight integer,
    category character varying(10),
    activity_id uuid,
    trips boolean DEFAULT false NOT NULL,
    criteria jsonb,
    ranges jsonb NOT NULL,
    source character varying(10) DEFAULT 'user'::character varying NOT NULL,
    note text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_slot_category CHECK (((category IS NULL) OR (category IN ('study', 'training', 'personal', 'task')))),
    CONSTRAINT ck_slot_criteria CHECK (((criteria IS NULL) = (NOT trips))),
    CONSTRAINT ck_slot_one_scope CHECK (((category IS NULL) OR (activity_id IS NULL))),
    CONSTRAINT ck_slot_ranges CHECK ((trips OR (jsonb_array_length(ranges) > 0))),
    CONSTRAINT ck_slot_source CHECK ((source IN ('user', 'coach', 'daylight'))),
    CONSTRAINT ck_slot_trips_scope CHECK (((NOT trips) OR (category IS NULL))),
    CONSTRAINT ck_slot_weight CHECK (((weight IS NULL) OR (weight >= 0)))
);

CREATE TABLE public.sync_run (
    id uuid NOT NULL,
    started_at timestamp with time zone NOT NULL,
    window_start timestamp with time zone NOT NULL,
    window_end timestamp with time zone NOT NULL,
    status character varying(20) NOT NULL,
    added integer NOT NULL,
    removed integer NOT NULL,
    changed integer NOT NULL,
    restored integer NOT NULL,
    skipped jsonb NOT NULL,
    source character varying(100) NOT NULL
);

CREATE TABLE public.travel_profile (
    feed_version character varying(64) NOT NULL,
    origin_place_id character varying(50) NOT NULL,
    destination_place_id character varying(50) NOT NULL,
    service_date date NOT NULL,
    context_hash character varying(64) NOT NULL,
    journeys jsonb NOT NULL,
    computed_at timestamp with time zone NOT NULL
);

CREATE TABLE public.work_log (
    id uuid NOT NULL,
    block_id uuid,
    minutes integer NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    note text DEFAULT ''::text NOT NULL,
    idempotency_key character varying(200),
    activity_id uuid NOT NULL
);

ALTER TABLE ONLY public.activity
    ADD CONSTRAINT pk_activity PRIMARY KEY (id);

ALTER TABLE ONLY public.app_setting
    ADD CONSTRAINT pk_app_setting PRIMARY KEY (key);

ALTER TABLE ONLY public.audit_entry
    ADD CONSTRAINT pk_audit_entry PRIMARY KEY (id);

ALTER TABLE ONLY public.base_location
    ADD CONSTRAINT pk_base_location PRIMARY KEY (id);

ALTER TABLE ONLY public.class_attendance
    ADD CONSTRAINT pk_class_attendance PRIMARY KEY (activity_id);

ALTER TABLE ONLY public.conversation_turn
    ADD CONSTRAINT pk_conversation_turn PRIMARY KEY (id);

ALTER TABLE ONLY public.job_run
    ADD CONSTRAINT pk_job_run PRIMARY KEY (name);

ALTER TABLE ONLY public.notification
    ADD CONSTRAINT pk_notification PRIMARY KEY (id);

ALTER TABLE ONLY public.phone_position
    ADD CONSTRAINT pk_phone_position PRIMARY KEY (entity_id);

ALTER TABLE ONLY public.place
    ADD CONSTRAINT pk_place PRIMARY KEY (id);

ALTER TABLE ONLY public.place_access
    ADD CONSTRAINT pk_place_access PRIMARY KEY (id);

ALTER TABLE ONLY public.place_alias
    ADD CONSTRAINT pk_place_alias PRIMARY KEY (alias);

ALTER TABLE ONLY public.plan_item
    ADD CONSTRAINT pk_plan_item PRIMARY KEY (id);

ALTER TABLE ONLY public.planned_location
    ADD CONSTRAINT pk_planned_location PRIMARY KEY (id);

ALTER TABLE ONLY public.proposal
    ADD CONSTRAINT pk_proposal PRIMARY KEY (id);

ALTER TABLE ONLY public.recurrence_series
    ADD CONSTRAINT pk_recurrence_series PRIMARY KEY (id);

ALTER TABLE ONLY public.reminder
    ADD CONSTRAINT pk_reminder PRIMARY KEY (id);

ALTER TABLE ONLY public.replan_state
    ADD CONSTRAINT pk_replan_state PRIMARY KEY (singleton);

ALTER TABLE ONLY public.schedule_version
    ADD CONSTRAINT pk_schedule_version PRIMARY KEY (id);

ALTER TABLE ONLY public.slot
    ADD CONSTRAINT pk_slot PRIMARY KEY (id);

ALTER TABLE ONLY public.sync_run
    ADD CONSTRAINT pk_sync_run PRIMARY KEY (id);

ALTER TABLE ONLY public.travel_profile
    ADD CONSTRAINT pk_travel_profile PRIMARY KEY (feed_version, origin_place_id, destination_place_id, service_date, context_hash);

ALTER TABLE ONLY public.work_log
    ADD CONSTRAINT pk_work_log PRIMARY KEY (id);

ALTER TABLE ONLY public.activity
    ADD CONSTRAINT series_occurrence UNIQUE (series_id, occurrence_key);

ALTER TABLE ONLY public.activity
    ADD CONSTRAINT source_ref UNIQUE (source, source_ref);

ALTER TABLE ONLY public.notification
    ADD CONSTRAINT uq_notification_dedupe_key UNIQUE (dedupe_key);

ALTER TABLE ONLY public.proposal
    ADD CONSTRAINT uq_proposal_dedupe_key UNIQUE (dedupe_key);

ALTER TABLE ONLY public.work_log
    ADD CONSTRAINT uq_work_log_idempotency_key UNIQUE (idempotency_key);

CREATE INDEX ix_conversation_turn_conv ON public.conversation_turn USING btree (conversation_id, created_at);

CREATE UNIQUE INDEX ix_place_access_permanent ON public.place_access USING btree (place_id) WHERE (start_at IS NULL);

CREATE INDEX ix_plan_item_activity_id ON public.plan_item USING btree (activity_id);

CREATE UNIQUE INDEX ix_plan_item_anchor ON public.plan_item USING btree (anchor) WHERE (anchor IS NOT NULL);

CREATE INDEX ix_proposal_pending ON public.proposal USING btree (created_at) WHERE ((status)::text = 'pending'::text);

CREATE INDEX ix_slot_activity_id ON public.slot USING btree (activity_id);

ALTER TABLE ONLY public.activity
    ADD CONSTRAINT fk_activity_depart_place_id_place FOREIGN KEY (depart_place_id) REFERENCES public.place(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.activity
    ADD CONSTRAINT fk_activity_place_id_place FOREIGN KEY (place_id) REFERENCES public.place(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.activity
    ADD CONSTRAINT fk_activity_series_id_recurrence_series FOREIGN KEY (series_id) REFERENCES public.recurrence_series(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.base_location
    ADD CONSTRAINT fk_base_location_place_id_place FOREIGN KEY (place_id) REFERENCES public.place(id) ON DELETE RESTRICT;

ALTER TABLE ONLY public.class_attendance
    ADD CONSTRAINT fk_class_attendance_activity_id_activity FOREIGN KEY (activity_id) REFERENCES public.activity(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.place_access
    ADD CONSTRAINT fk_place_access_access_place_id_place FOREIGN KEY (access_place_id) REFERENCES public.place(id) ON DELETE RESTRICT;

ALTER TABLE ONLY public.place_access
    ADD CONSTRAINT fk_place_access_place_id_place FOREIGN KEY (place_id) REFERENCES public.place(id) ON DELETE RESTRICT;

ALTER TABLE ONLY public.place_alias
    ADD CONSTRAINT fk_place_alias_place_id_place FOREIGN KEY (place_id) REFERENCES public.place(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.plan_item
    ADD CONSTRAINT fk_plan_item_activity_id_activity FOREIGN KEY (activity_id) REFERENCES public.activity(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.plan_item
    ADD CONSTRAINT fk_plan_item_version_id_schedule_version FOREIGN KEY (version_id) REFERENCES public.schedule_version(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.planned_location
    ADD CONSTRAINT fk_planned_location_place_id_place FOREIGN KEY (place_id) REFERENCES public.place(id) ON DELETE RESTRICT;

ALTER TABLE ONLY public.slot
    ADD CONSTRAINT fk_slot_activity_id_activity FOREIGN KEY (activity_id) REFERENCES public.activity(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.travel_profile
    ADD CONSTRAINT fk_travel_profile_destination_place_id_place FOREIGN KEY (destination_place_id) REFERENCES public.place(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.travel_profile
    ADD CONSTRAINT fk_travel_profile_origin_place_id_place FOREIGN KEY (origin_place_id) REFERENCES public.place(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.work_log
    ADD CONSTRAINT fk_work_log_activity_id_activity FOREIGN KEY (activity_id) REFERENCES public.activity(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.work_log
    ADD CONSTRAINT fk_work_log_block_id_plan_item FOREIGN KEY (block_id) REFERENCES public.plan_item(id) ON DELETE SET NULL;

INSERT INTO public.place VALUES ('umons_nimy_pentagone', 'UMONS Plaine de Nimy - Pentagone (bât. 1)', 50.463314, 3.955341, NULL);
INSERT INTO public.place VALUES ('umons_nimy_fti_eii', 'UMONS Plaine de Nimy - FTI-EII (bât. 2)', 50.463102, 3.955841, NULL);
INSERT INTO public.place VALUES ('umons_nimy_mendeleiev', 'UMONS Plaine de Nimy - Mendeleïev (bât. 3)', 50.464801, 3.957308, NULL);
INSERT INTO public.place VALUES ('umons_nimy_b4', 'UMONS Plaine de Nimy - Bâtiment 4', 50.464867, 3.956113, NULL);
INSERT INTO public.place VALUES ('umons_nimy_b5', 'UMONS Plaine de Nimy - Bâtiment 5', 50.465186, 3.95675, NULL);
INSERT INTO public.place VALUES ('umons_nimy_b6', 'UMONS Plaine de Nimy - Bâtiment 6', 50.464372, 3.955346, NULL);
INSERT INTO public.place VALUES ('umons_nimy_grands_amphis', 'UMONS Plaine de Nimy - Grands Amphithéâtres (bât. 7)', 50.463768, 3.954596, NULL);
INSERT INTO public.place VALUES ('umons_nimy_vesale', 'UMONS Plaine de Nimy - Centre Vésale (bât. 8)', 50.46298, 3.954508, NULL);
INSERT INTO public.place VALUES ('umons_nimy_restaurant', 'UMONS Plaine de Nimy - Restaurant de la Plaine (bât. 9)', 50.463589, 3.954232, NULL);
INSERT INTO public.place VALUES ('umons_nimy_de_vinci', 'UMONS Plaine de Nimy - De Vinci (bât. 10)', 50.465082, 3.957178, NULL);
INSERT INTO public.place VALUES ('umons_nimy_bsm', 'UMONS Plaine de Nimy - BSM (bât. 11)', 50.464662, 3.955689, NULL);
INSERT INTO public.place VALUES ('umons_warocque', 'UMONS - Bâtiment Warocqué', 50.459165, 3.950305, NULL);
INSERT INTO public.place VALUES ('umons_parc_18', 'UMONS - Place du Parc 18', 50.458661, 3.951614, NULL);
INSERT INTO public.place VALUES ('umons_parc_20', 'UMONS - Place du Parc 20 (siège social)', 50.458712, 3.952145, NULL);
INSERT INTO public.place VALUES ('umons_parc_22', 'UMONS - Place du Parc 22', 50.458821, 3.952665, NULL);
INSERT INTO public.place VALUES ('umons_parc_23_rectorat', 'UMONS - Place du Parc 23 (Rectorat)', 50.458379, 3.95313, NULL);
INSERT INTO public.place VALUES ('umons_parc_autres', 'UMONS - Site Place du Parc (autres locaux)', 50.458845, 3.952158, NULL);
INSERT INTO public.place VALUES ('umons_rossignol', 'UMONS - Rue du Rossignol (Bibliothèque du Parc, Verlaine)', 50.458718, 3.953641, NULL);
INSERT INTO public.place VALUES ('umons_houdain', 'UMONS - Site Houdain (Polytech)', 50.452149, 3.953137, NULL);
INSERT INTO public.place VALUES ('umons_havre_archi', 'UMONS - Site Archi (rue d''Havré)', 50.453803, 3.956478, NULL);
INSERT INTO public.place VALUES ('umons_rosa_parks', 'UMONS - Bâtiment Rosa Parks', 50.450756, 3.956478, NULL);
INSERT INTO public.place VALUES ('umons_joncquois', 'UMONS - Site Joncquois (Polytech)', 50.446128, 3.956748, NULL);
INSERT INTO public.place VALUES ('umons_epargne', 'UMONS - Site Épargne (Polytech)', 50.447508, 3.95648, NULL);
INSERT INTO public.place VALUES ('umons_dolez', 'UMONS - Site Dolez (Polytech)', 50.451664, 3.958946, NULL);
INSERT INTO public.place VALUES ('umons_pcm', 'Palais des Congrès de Mons (WCCM)', 50.456986, 3.941451, NULL);
INSERT INTO public.place VALUES ('umons_charleroi', 'CampusUCharleroi - Zénobe Gramme, Solvay, Maçonnerie', 50.416283, 4.447166, NULL);

INSERT INTO public.place_alias VALUES ('nip', 'umons_nimy_pentagone');
INSERT INTO public.place_alias VALUES ('nieii', 'umons_nimy_fti_eii');
INSERT INTO public.place_alias VALUES ('nimen', 'umons_nimy_mendeleiev');
INSERT INTO public.place_alias VALUES ('nib4', 'umons_nimy_b4');
INSERT INTO public.place_alias VALUES ('nib5', 'umons_nimy_b5');
INSERT INTO public.place_alias VALUES ('nib6', 'umons_nimy_b6');
INSERT INTO public.place_alias VALUES ('niga', 'umons_nimy_grands_amphis');
INSERT INTO public.place_alias VALUES ('nivésale', 'umons_nimy_vesale');
INSERT INTO public.place_alias VALUES ('ni', 'umons_nimy_restaurant');
INSERT INTO public.place_alias VALUES ('nidevinci', 'umons_nimy_de_vinci');
INSERT INTO public.place_alias VALUES ('nibsm', 'umons_nimy_bsm');
INSERT INTO public.place_alias VALUES ('wa', 'umons_warocque');
INSERT INTO public.place_alias VALUES ('pa18', 'umons_parc_18');
INSERT INTO public.place_alias VALUES ('pa20', 'umons_parc_20');
INSERT INTO public.place_alias VALUES ('pa22', 'umons_parc_22');
INSERT INTO public.place_alias VALUES ('pa23', 'umons_parc_23_rectorat');
INSERT INTO public.place_alias VALUES ('pa', 'umons_parc_autres');
INSERT INTO public.place_alias VALUES ('pa19', 'umons_parc_autres');
INSERT INTO public.place_alias VALUES ('pa26', 'umons_parc_autres');
INSERT INTO public.place_alias VALUES ('ro', 'umons_rossignol');
INSERT INTO public.place_alias VALUES ('ho', 'umons_houdain');
INSERT INTO public.place_alias VALUES ('ha', 'umons_havre_archi');
INSERT INTO public.place_alias VALUES ('rosaparks', 'umons_rosa_parks');
INSERT INTO public.place_alias VALUES ('jo', 'umons_joncquois');
INSERT INTO public.place_alias VALUES ('epb01', 'umons_epargne');
INSERT INTO public.place_alias VALUES ('epb02', 'umons_epargne');
INSERT INTO public.place_alias VALUES ('epb03', 'umons_epargne');
INSERT INTO public.place_alias VALUES ('epb04', 'umons_epargne');
INSERT INTO public.place_alias VALUES ('epb05', 'umons_epargne');
INSERT INTO public.place_alias VALUES ('epb06', 'umons_epargne');
INSERT INTO public.place_alias VALUES ('epb07', 'umons_epargne');
INSERT INTO public.place_alias VALUES ('epb10', 'umons_epargne');
INSERT INTO public.place_alias VALUES ('epb12', 'umons_epargne');
INSERT INTO public.place_alias VALUES ('do', 'umons_dolez');
INSERT INTO public.place_alias VALUES ('pcm', 'umons_pcm');
INSERT INTO public.place_alias VALUES ('cha', 'umons_charleroi');

INSERT INTO public.slot VALUES (gen_random_uuid(), false, NULL, NULL, NULL, false, NULL, '[{"end": "06:00"}, {"start": "22:00"}]', 'user', 'Nuit', now());
