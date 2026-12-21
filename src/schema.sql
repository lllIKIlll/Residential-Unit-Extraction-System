CREATE TABLE IF NOT EXISTS processing_batches (
    batch_id TEXT PRIMARY KEY, command TEXT NOT NULL, input_path TEXT NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT, settings TEXT NOT NULL,
    processing_status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS batch_projects (
    batch_id TEXT PRIMARY KEY REFERENCES processing_batches,
    project_label TEXT NOT NULL CHECK(length(trim(project_label)) > 0)
);
CREATE INDEX IF NOT EXISTS idx_project_label ON batch_projects(project_label);
CREATE TABLE IF NOT EXISTS pdf_files (
    file_id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES processing_batches,
    file_name TEXT NOT NULL, file_path TEXT NOT NULL, file_hash TEXT, file_size INTEGER,
    page_count INTEGER, text_layer_status TEXT NOT NULL, processing_status TEXT NOT NULL,
    processed_at TEXT NOT NULL, error_message TEXT, elapsed_seconds REAL,
    UNIQUE(batch_id, file_hash)
);
CREATE TABLE IF NOT EXISTS file_aliases (
    file_id INTEGER NOT NULL REFERENCES pdf_files, file_path TEXT NOT NULL,
    PRIMARY KEY (file_id, file_path)
);
CREATE TABLE IF NOT EXISTS pdf_pages (
    page_id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES pdf_files,
    page_number INTEGER NOT NULL, page_width REAL, page_height REAL, rotation INTEGER,
    coordinate_system TEXT, rotation_matrix TEXT, pdf_to_page_matrix TEXT,
    building_id TEXT, floor_id TEXT, floor_source TEXT, floor_raw_text TEXT,
    floor_confidence INTEGER, floor_evidence TEXT, review_reasons TEXT,
    text_layer_status TEXT NOT NULL, scale REAL, scale_source TEXT,
    processing_status TEXT NOT NULL, metrics TEXT, reasons TEXT NOT NULL,
    UNIQUE (file_id, page_number), UNIQUE (page_id, file_id)
);
CREATE TABLE IF NOT EXISTS pdf_text_objects (
    text_id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, page_id INTEGER NOT NULL,
    raw_text TEXT NOT NULL, normalized_text TEXT NOT NULL,
    x0 REAL, y0 REAL, x1 REAL, y1 REAL, font_name TEXT, font_size REAL,
    text_direction TEXT, block_id INTEGER, line_id INTEGER, span_id INTEGER,
    character_sources TEXT NOT NULL, visible INTEGER NOT NULL,
    FOREIGN KEY (page_id, file_id) REFERENCES pdf_pages(page_id, file_id),
    UNIQUE (page_id, block_id, line_id, span_id)
);
CREATE TABLE IF NOT EXISTS processing_logs (
    log_id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES processing_batches,
    file_id INTEGER REFERENCES pdf_files, page_id INTEGER REFERENCES pdf_pages,
    module_name TEXT, action TEXT, result TEXT, message TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS text_candidates (
    candidate_id INTEGER PRIMARY KEY, text_id INTEGER NOT NULL REFERENCES pdf_text_objects,
    page_id INTEGER NOT NULL REFERENCES pdf_pages, candidate_type TEXT NOT NULL,
    candidate_value TEXT NOT NULL, candidate_categories TEXT NOT NULL,
    is_unit_candidate INTEGER NOT NULL, is_type_candidate INTEGER NOT NULL,
    is_dimension_risk INTEGER NOT NULL, is_axis_risk INTEGER NOT NULL,
    is_legend_risk INTEGER NOT NULL, is_door_window_risk INTEGER NOT NULL,
    confidence_score REAL, confidence_level TEXT,
    positive_evidence TEXT NOT NULL, negative_evidence TEXT NOT NULL,
    decision_status TEXT NOT NULL CHECK(decision_status IN ('REVIEW','EXCLUDED','CONTEXT')),
    exclusion_reason TEXT, review_notes TEXT NOT NULL,
    normalized_label TEXT NOT NULL, source_bbox TEXT NOT NULL, sources TEXT NOT NULL, details TEXT NOT NULL,
    CHECK(decision_status != 'EXCLUDED' OR exclusion_reason IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_candidates_page ON text_candidates(page_id,decision_status);
CREATE TABLE IF NOT EXISTS candidate_sources (
    candidate_id INTEGER NOT NULL REFERENCES text_candidates,
    source_order INTEGER NOT NULL, text_id INTEGER NOT NULL REFERENCES pdf_text_objects,
    char_start INTEGER NOT NULL, char_end INTEGER NOT NULL CHECK(char_end>char_start),
    PRIMARY KEY(candidate_id,source_order)
);
CREATE TABLE IF NOT EXISTS spatial_pages (
    page_id INTEGER PRIMARY KEY REFERENCES pdf_pages,
    evidence TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS spatial_regions (
    page_id INTEGER NOT NULL REFERENCES spatial_pages,
    region_key TEXT NOT NULL, boundary_status TEXT NOT NULL,
    polygon TEXT NOT NULL, evidence TEXT NOT NULL,
    PRIMARY KEY(page_id,region_key)
);
CREATE TABLE IF NOT EXISTS spatial_labels (
    page_id INTEGER NOT NULL REFERENCES spatial_pages,
    candidate_id INTEGER PRIMARY KEY REFERENCES text_candidates,
    region_key TEXT, assignment TEXT NOT NULL,
    FOREIGN KEY(page_id,region_key) REFERENCES spatial_regions
);
CREATE TABLE IF NOT EXISTS spatial_pairs (
    page_id INTEGER NOT NULL REFERENCES spatial_pages,
    number_id INTEGER NOT NULL REFERENCES text_candidates,
    type_id INTEGER NOT NULL REFERENCES text_candidates,
    decision TEXT NOT NULL, evidence TEXT NOT NULL,
    PRIMARY KEY(number_id,type_id)
);
CREATE TABLE IF NOT EXISTS dwelling_registry (
    dwelling_id TEXT PRIMARY KEY, project TEXT NOT NULL, building TEXT NOT NULL,
    floor TEXT NOT NULL, space_key TEXT NOT NULL,
    UNIQUE(project,building,floor,space_key)
);
CREATE TABLE IF NOT EXISTS dwelling_events (
    dwelling_id TEXT NOT NULL REFERENCES dwelling_registry,
    revision INTEGER NOT NULL, batch_id TEXT NOT NULL REFERENCES processing_batches,
    action TEXT NOT NULL, status TEXT NOT NULL, unit_id TEXT, unit_type TEXT,
    temp_id TEXT, evidence TEXT NOT NULL, recorded_at TEXT NOT NULL,
    PRIMARY KEY(dwelling_id,revision)
);
CREATE TABLE IF NOT EXISTS dwelling_faces (
    project TEXT NOT NULL, source_hash TEXT NOT NULL, page_number INTEGER NOT NULL,
    region_key TEXT NOT NULL, dwelling_id TEXT NOT NULL REFERENCES dwelling_registry,
    PRIMARY KEY(project,source_hash,page_number,region_key)
);
CREATE TABLE IF NOT EXISTS dwelling_temporaries (
    dwelling_id TEXT PRIMARY KEY REFERENCES dwelling_registry,
    project TEXT NOT NULL, building TEXT NOT NULL, floor TEXT NOT NULL,
    sequence INTEGER NOT NULL, temp_id TEXT NOT NULL,
    UNIQUE(project,temp_id), UNIQUE(project,building,floor,sequence)
);
CREATE TABLE IF NOT EXISTS dwelling_imports (
    project TEXT NOT NULL, decision_id TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(project,decision_id)
);
CREATE TABLE IF NOT EXISTS review_packages (
    package_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES processing_batches,
    baseline TEXT NOT NULL, rules TEXT NOT NULL, exported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_scores (
    package_id TEXT NOT NULL REFERENCES review_packages,
    kind TEXT NOT NULL, subject_id TEXT NOT NULL, score INTEGER NOT NULL,
    grade TEXT NOT NULL, evidence TEXT NOT NULL,
    PRIMARY KEY(package_id,kind,subject_id)
);
CREATE TABLE IF NOT EXISTS review_imports (
    package_id TEXT PRIMARY KEY REFERENCES review_packages,
    payload TEXT NOT NULL, imported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_events (
    event_id INTEGER PRIMARY KEY, package_id TEXT NOT NULL REFERENCES review_imports,
    kind TEXT NOT NULL, subject_id INTEGER NOT NULL, action TEXT NOT NULL,
    original TEXT NOT NULL, decision TEXT NOT NULL, reviewer TEXT NOT NULL,
    reason TEXT NOT NULL, reviewed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS review_subject ON review_events(kind,subject_id,event_id);
CREATE TABLE IF NOT EXISTS review_space_status (
    batch_id TEXT NOT NULL REFERENCES processing_batches,
    space_key TEXT NOT NULL, package_id TEXT NOT NULL REFERENCES review_imports,
    status TEXT NOT NULL,
    PRIMARY KEY(batch_id,space_key)
);
CREATE TABLE IF NOT EXISTS batch_jobs (
    batch_id TEXT PRIMARY KEY REFERENCES processing_batches,
    manifest TEXT NOT NULL,
    output_path TEXT NOT NULL,
    exported_path TEXT
);
