CREATE TABLE IF NOT EXISTS api_run (
    run_id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
    request_params_json TEXT NOT NULL DEFAULT '{}',
    reported_total INTEGER, fetched_rows INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'started', summary_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS page_review (
    revision INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES api_run(run_id),
    pblanc_id TEXT NOT NULL, decision_json TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS extraction_version (
    sha256 TEXT PRIMARY KEY, fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS derived_archive (
    source_table TEXT NOT NULL, run_id TEXT NOT NULL, row_json TEXT NOT NULL,
    PRIMARY KEY(source_table,run_id,row_json)
);
CREATE TABLE IF NOT EXISTS api_snapshot_delta (
    run_id TEXT PRIMARY KEY REFERENCES api_run(run_id), previous_run_id TEXT,
    same_scope INTEGER NOT NULL DEFAULT 0, snapshot_complete INTEGER NOT NULL DEFAULT 0,
    comparison_json TEXT NOT NULL DEFAULT '{}', saved_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gemini_usage (
    usage_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES api_run(run_id),
    model TEXT NOT NULL, operation TEXT NOT NULL, request_id TEXT,
    input_tokens INTEGER, cached_input_tokens INTEGER, tool_use_tokens INTEGER,
    output_tokens INTEGER, thought_tokens INTEGER, total_tokens INTEGER,
    input_rate_usd_per_million REAL, cached_rate_usd_per_million REAL,
    output_rate_usd_per_million REAL, estimated_cost_usd REAL,
    cost_basis TEXT, usage_json TEXT NOT NULL DEFAULT '{}', recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gemini_usage_run ON gemini_usage(run_id,operation,model);
CREATE TABLE IF NOT EXISTS notice_lifecycle (
    pblanc_id TEXT PRIMARY KEY, display_name TEXT, first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL, last_seen_run TEXT NOT NULL,
    last_checked_run TEXT, scope_key TEXT NOT NULL DEFAULT '{}',
    begin_date TEXT, end_date TEXT, lifecycle_status TEXT NOT NULL DEFAULT 'unknown',
    last_api_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_notice_lifecycle_status ON notice_lifecycle(lifecycle_status,end_date);
CREATE TABLE IF NOT EXISTS api_row (
    row_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES api_run(run_id),
    row_index INTEGER NOT NULL, pblanc_id TEXT, house_sn TEXT,
    raw_json TEXT NOT NULL, row_sha256 TEXT NOT NULL,
    exact_duplicate_count INTEGER NOT NULL DEFAULT 1,
    composite_duplicate_count INTEGER NOT NULL DEFAULT 1,
    composite_variant_count INTEGER NOT NULL DEFAULT 1,
    row_status TEXT NOT NULL DEFAULT 'valid', change_type TEXT NOT NULL DEFAULT 'new',
    UNIQUE(run_id, row_index)
);
CREATE INDEX IF NOT EXISTS idx_api_row_run_pid ON api_row(run_id,pblanc_id);
CREATE INDEX IF NOT EXISTS idx_api_row_composite ON api_row(run_id,pblanc_id,house_sn);
CREATE INDEX IF NOT EXISTS idx_api_row_sha_history ON api_row(row_sha256);
CREATE INDEX IF NOT EXISTS idx_api_row_history_composite ON api_row(pblanc_id,house_sn,run_id);
CREATE TABLE IF NOT EXISTS api_field (
    row_id TEXT NOT NULL REFERENCES api_row(row_id), field_name TEXT NOT NULL,
    raw_value_json TEXT NOT NULL, normalized_text TEXT, normalized_number REAL,
    normalized_date TEXT, validation_status TEXT NOT NULL DEFAULT 'raw_only',
    PRIMARY KEY(row_id, field_name)
);
CREATE TABLE IF NOT EXISTS notice (
    run_id TEXT NOT NULL REFERENCES api_run(run_id), pblanc_id TEXT NOT NULL,
    display_name TEXT, status TEXT, before_pblanc_id TEXT,
    row_count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(run_id,pblanc_id)
);
CREATE TABLE IF NOT EXISTS notice_url (
    run_id TEXT NOT NULL, pblanc_id TEXT NOT NULL, row_id TEXT NOT NULL REFERENCES api_row(row_id),
    url TEXT NOT NULL, source_field TEXT NOT NULL,
    PRIMARY KEY(run_id,pblanc_id,row_id,url,source_field),
    FOREIGN KEY(run_id,pblanc_id) REFERENCES notice(run_id,pblanc_id)
);
CREATE INDEX IF NOT EXISTS idx_notice_url_run_url ON notice_url(run_id,url);
CREATE TABLE IF NOT EXISTS page_inspection (
    run_id TEXT NOT NULL REFERENCES api_run(run_id), url TEXT NOT NULL,
    status TEXT NOT NULL, page_title TEXT, report_json TEXT NOT NULL DEFAULT '{}',
    error TEXT, inspected_at TEXT NOT NULL,
    PRIMARY KEY(run_id,url)
);
CREATE TABLE IF NOT EXISTS attachment_observation (
    observation_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES api_run(run_id),
    pblanc_id TEXT, source_page_url TEXT, file_url TEXT, file_name TEXT,
    label TEXT, context_text TEXT, candidate_role TEXT NOT NULL DEFAULT 'unknown',
    revision_type TEXT NOT NULL DEFAULT 'unclear', element_kind TEXT,
    element_index INTEGER, evidence_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attachment_run_file ON attachment_observation(run_id,file_url);
CREATE TABLE IF NOT EXISTS attachment_cache (
    cache_key TEXT PRIMARY KEY, sha256 TEXT NOT NULL REFERENCES document(sha256),
    source_page_url TEXT, file_url TEXT, file_name TEXT, candidate_role TEXT,
    source_type TEXT, page_count INTEGER NOT NULL, byte_size INTEGER NOT NULL,
    last_seen_run TEXT NOT NULL, evidence_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS document (
    sha256 TEXT PRIMARY KEY, document_id TEXT NOT NULL UNIQUE, file_path TEXT NOT NULL,
    file_name TEXT, byte_size INTEGER NOT NULL, page_count INTEGER NOT NULL,
    verification_status TEXT NOT NULL, first_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS download_observation (
    download_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES api_run(run_id),
    pblanc_id TEXT, observation_id TEXT, source_page_url TEXT, file_url TEXT,
    file_name TEXT, sha256 TEXT REFERENCES document(sha256),
    status TEXT NOT NULL, error TEXT, evidence_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS notice_document (
    run_id TEXT NOT NULL REFERENCES api_run(run_id), pblanc_id TEXT NOT NULL,
    sha256 TEXT NOT NULL REFERENCES document(sha256), role TEXT NOT NULL DEFAULT 'unknown',
    revision_type TEXT NOT NULL DEFAULT 'ordinary', revision_scope TEXT NOT NULL DEFAULT 'unknown',
    current_status TEXT NOT NULL DEFAULT 'review', link_status TEXT NOT NULL DEFAULT 'observed',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(run_id,pblanc_id,sha256,role),
    FOREIGN KEY(run_id,pblanc_id) REFERENCES notice(run_id,pblanc_id)
);
CREATE INDEX IF NOT EXISTS idx_notice_document_current ON notice_document(run_id,pblanc_id,current_status);
CREATE TABLE IF NOT EXISTS correction_relation (
    run_id TEXT NOT NULL REFERENCES api_run(run_id), pblanc_id TEXT NOT NULL,
    predecessor_pblanc_id TEXT, source_url TEXT, correction_url TEXT,
    revision_type TEXT NOT NULL DEFAULT 'unclear', revision_scope TEXT NOT NULL DEFAULT 'unknown',
    current_policy TEXT NOT NULL DEFAULT 'review', evidence_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(run_id,pblanc_id,source_url,correction_url)
);
CREATE TABLE IF NOT EXISTS parsed_page (
    sha256 TEXT NOT NULL REFERENCES document(sha256), page_number INTEGER NOT NULL,
    parser_name TEXT NOT NULL, model_name TEXT NOT NULL, prompt_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL, structured_json TEXT, error TEXT,
    PRIMARY KEY(sha256,page_number,parser_name,model_name,prompt_fingerprint)
);
CREATE TABLE IF NOT EXISTS pdf_option (
    option_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL REFERENCES document(sha256),
    source_page INTEGER NOT NULL, label TEXT, applicability_text TEXT,
    mapping_status TEXT NOT NULL DEFAULT 'unconfirmed', source_element_id TEXT,
    option_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pdf_fact (
    fact_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL REFERENCES document(sha256),
    option_id TEXT REFERENCES pdf_option(option_id), source_page INTEGER NOT NULL,
    subject TEXT, field_name TEXT NOT NULL, raw_value TEXT,
    normalized_number REAL, unit_text TEXT, condition_text TEXT,
    confidence_status TEXT NOT NULL DEFAULT 'unconfirmed', source_element_id TEXT,
    fact_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pdf_fact_hash_field ON pdf_fact(sha256,field_name);
CREATE TABLE IF NOT EXISTS api_pdf_option_match (
    match_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES api_run(run_id),
    pblanc_id TEXT NOT NULL, row_id TEXT NOT NULL REFERENCES api_row(row_id),
    sha256 TEXT NOT NULL REFERENCES document(sha256), option_id TEXT NOT NULL REFERENCES pdf_option(option_id),
    status TEXT NOT NULL, model_name TEXT, evidence_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_api_pdf_match_run_notice ON api_pdf_option_match(run_id,pblanc_id,status);
CREATE TABLE IF NOT EXISTS metadata_candidate (
    run_id TEXT NOT NULL REFERENCES api_run(run_id), candidate_id TEXT NOT NULL,
    pblanc_id TEXT NOT NULL, source_type TEXT NOT NULL, row_id TEXT REFERENCES api_row(row_id),
    sha256 TEXT REFERENCES document(sha256), option_id TEXT REFERENCES pdf_option(option_id),
    condition_text TEXT, mapping_status TEXT, link_status TEXT, metadata_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}', display_name TEXT, file_name TEXT, source_page INTEGER,
    PRIMARY KEY(run_id,candidate_id)
);
CREATE INDEX IF NOT EXISTS idx_metadata_candidate_run_notice ON metadata_candidate(run_id,pblanc_id,source_type);
-- Gemini가 정리한 행은 검색용 자료입니다.
-- 원본 API 행과 파싱 페이지는 이 단계에서 변경하지 않습니다.
CREATE TABLE IF NOT EXISTS canonical_offer (
    run_id TEXT NOT NULL REFERENCES api_run(run_id), offer_id TEXT NOT NULL,
    scope_id TEXT NOT NULL, proposal_key TEXT NOT NULL, operation TEXT NOT NULL,
    status TEXT NOT NULL, search_eligible INTEGER NOT NULL DEFAULT 0,
    display_name TEXT, applicability_scope TEXT NOT NULL DEFAULT 'unknown',
    option_label TEXT, pblanc_ids_json TEXT NOT NULL DEFAULT '[]',
    decision_confidence TEXT NOT NULL DEFAULT 'low', model_name TEXT,
    proposal_json TEXT NOT NULL DEFAULT '{}', validation_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(run_id,offer_id)
);
CREATE INDEX IF NOT EXISTS idx_canonical_offer_filter ON canonical_offer(run_id,search_eligible,status);
CREATE TABLE IF NOT EXISTS canonical_offer_field (
    run_id TEXT NOT NULL, offer_id TEXT NOT NULL, field_index INTEGER NOT NULL,
    field_name TEXT NOT NULL, filter_key TEXT, raw_value TEXT, unit_text TEXT,
    condition_text TEXT, applicability_scope TEXT NOT NULL DEFAULT 'unknown',
    source_type TEXT NOT NULL, source_api_row_id TEXT, api_field_name TEXT,
    sha256 TEXT, page_number INTEGER, option_id TEXT, fact_id TEXT,
    comparison_status TEXT NOT NULL DEFAULT 'unknown', confidence TEXT NOT NULL DEFAULT 'ambiguous',
    validation_status TEXT NOT NULL DEFAULT 'invalid', evidence_quote TEXT,
    field_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(run_id,offer_id,field_index),
    FOREIGN KEY(run_id,offer_id) REFERENCES canonical_offer(run_id,offer_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_canonical_field_filter ON canonical_offer_field(run_id,filter_key);
CREATE TABLE IF NOT EXISTS canonical_offer_source (
    run_id TEXT NOT NULL, offer_id TEXT NOT NULL, source_index INTEGER NOT NULL,
    source_type TEXT NOT NULL, source_ref_id TEXT NOT NULL, row_id TEXT,
    sha256 TEXT, option_id TEXT, fact_id TEXT, page_number INTEGER,
    source_url TEXT, evidence_quote TEXT, validation_status TEXT NOT NULL,
    source_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(run_id,offer_id,source_index),
    FOREIGN KEY(run_id,offer_id) REFERENCES canonical_offer(run_id,offer_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_canonical_source_pdf ON canonical_offer_source(run_id,sha256,offer_id);
CREATE TABLE IF NOT EXISTS canonical_offer_document (
    run_id TEXT NOT NULL, offer_id TEXT NOT NULL, document_id TEXT NOT NULL,
    sha256 TEXT NOT NULL REFERENCES document(sha256), pblanc_id TEXT,
    relation_status TEXT NOT NULL DEFAULT 'current',
    PRIMARY KEY(run_id,offer_id,document_id,pblanc_id),
    FOREIGN KEY(run_id,offer_id) REFERENCES canonical_offer(run_id,offer_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_offer_document_lookup ON canonical_offer_document(run_id,offer_id);
CREATE TABLE IF NOT EXISTS canonical_offer_cache (
    fingerprint TEXT PRIMARY KEY, model_name TEXT NOT NULL,
    response_json TEXT NOT NULL, row_map_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS revision_fact_comparison (
    comparison_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES api_run(run_id),
    pblanc_id TEXT NOT NULL, previous_sha256 TEXT NOT NULL REFERENCES document(sha256),
    correction_sha256 TEXT NOT NULL REFERENCES document(sha256), scope_key TEXT NOT NULL,
    field_name TEXT NOT NULL, previous_values_json TEXT, correction_values_json TEXT,
    comparison_status TEXT NOT NULL, evidence_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_revision_comparison_notice ON revision_fact_comparison(run_id,pblanc_id,comparison_status);
CREATE TABLE IF NOT EXISTS reconciliation (
    reconciliation_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES api_run(run_id),
    row_id TEXT REFERENCES api_row(row_id), pblanc_id TEXT, option_id TEXT REFERENCES pdf_option(option_id),
    sha256 TEXT REFERENCES document(sha256), field_name TEXT NOT NULL,
    api_value_json TEXT, pdf_value_json TEXT, status TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS pipeline_issue (
    issue_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES api_run(run_id),
    entity_type TEXT NOT NULL, entity_id TEXT, severity TEXT NOT NULL DEFAULT 'warning',
    status TEXT NOT NULL DEFAULT 'open', details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
