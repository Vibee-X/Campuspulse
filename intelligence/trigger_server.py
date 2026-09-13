"""
trigger_server.py — FastAPI sidecar that processes a single newly submitted report
through the full intelligence pipeline without a full batch rebuild.

Called by the Java API (fire-and-forget async POST) immediately after a report is
saved to the database.  The SentenceTransformer model is loaded ONCE at startup so
each per-report call costs only a single .encode() call (~50 ms on CPU) rather than a
full model cold-start.

Endpoints
---------
POST /process-report   body: {"report_id": <int>}
GET  /health           returns {"status": "ok"}

Environment variables (same as the batch scripts)
---------
CAMPUSPULSE_DB_PASSWORD   (required)
CAMPUSPULSE_DB_HOST       (default: localhost)
CAMPUSPULSE_DB_PORT       (default: 5432)
CAMPUSPULSE_DB_NAME       (default: campuspulse)
CAMPUSPULSE_DB_USER       (default: postgres)
INTEL_PORT                (default: 5050)

Locked config (matches persist_cases.py — must stay in sync)
---------
T = 0.26   (cosine similarity threshold)
W = 3 days (recency window)
MODEL = all-MiniLM-L6-v2
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import psycopg2
import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

# Make the campuspulse_intel package importable regardless of cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from campuspulse_intel.explain import render as render_explanation, TEMPLATE_VERSION  # noqa: E402
from campuspulse_intel.scoring import score_case  # noqa: E402

# ---------------------------------------------------------------------------
# Locked constants (mirror persist_cases.py)
# ---------------------------------------------------------------------------
T_LOCKED = 0.26
W_LOCKED_DAYS = 3.0
W_LOCKED_SEC = W_LOCKED_DAYS * 86400.0
MODEL_NAME = "all-MiniLM-L6-v2"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("trigger_server")

# ---------------------------------------------------------------------------
# Model — loaded once at startup
# ---------------------------------------------------------------------------
_model = None


def get_model():
    global _model
    if _model is None:
        from sentence_transformers import SentenceTransformer
        log.info("Loading SentenceTransformer(%s) ...", MODEL_NAME)
        _model = SentenceTransformer(MODEL_NAME)
        log.info("Model loaded.")
    return _model


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _get_conn():
    pwd = os.environ.get("CAMPUSPULSE_DB_PASSWORD")
    if not pwd:
        raise RuntimeError("CAMPUSPULSE_DB_PASSWORD is not set")
    return psycopg2.connect(
        host=os.environ.get("CAMPUSPULSE_DB_HOST", "localhost"),
        port=int(os.environ.get("CAMPUSPULSE_DB_PORT", "5432")),
        dbname=os.environ.get("CAMPUSPULSE_DB_NAME", "campuspulse"),
        user=os.environ.get("CAMPUSPULSE_DB_USER", "postgres"),
        password=pwd,
    )


def _norm(v: np.ndarray) -> np.ndarray:
    """L2-normalise; matches campuspulse_intel.matcher._norm exactly."""
    n = np.linalg.norm(v)
    return v / n if n > 0 else v


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
app = FastAPI(title="CampusPulse Intelligence Trigger", version="1.0")


class ProcessRequest(BaseModel):
    report_id: int


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/process-report")
def process_report(req: ProcessRequest):
    """
    Incremental pipeline for one report:
      1. Idempotency guard (skip if already processed)
      2. Embed report text
      3. Warm-start Matcher state from DB
      4. Decide: attach to existing case OR open new case (+ fault upsert)
      5. Route
      6. Score
      7. Explain
    All writes are in a single DB transaction: either everything commits or nothing does.
    """
    report_id = req.report_id
    log.info("Processing report %d", report_id)

    conn = _get_conn()
    try:
        result = _run_pipeline(conn, report_id)
        log.info("Done: report %d → case %d (%s)", report_id, result["case_id"], result["action"])
        return result
    except Exception:
        conn.rollback()
        log.exception("Pipeline failed for report %d — rolled back", report_id)
        raise HTTPException(status_code=500, detail="Intelligence pipeline failed; report saved but not yet processed")
    finally:
        # Guarantees closure on every exit path: normal return, idempotent early
        # return from _run_pipeline, or any exception including HTTPException above.
        conn.close()


# ---------------------------------------------------------------------------
# Core pipeline (runs inside a single psycopg2 connection/transaction)
# ---------------------------------------------------------------------------

def _run_pipeline(conn, report_id: int) -> dict:
    cur = conn.cursor()

    # --- 1. Idempotency guard: lock the report row; skip if already processed -------
    cur.execute(
        """
        SELECT id, raw_text, category_id, location_id, created_at, case_id
        FROM reports
        WHERE id = %s
        FOR UPDATE
        """,
        (report_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise ValueError(f"Report {report_id} not found")

    _id, raw_text, category_id, location_id, created_at, existing_case_id = row
    if existing_case_id is not None:
        log.info("Report %d already assigned to case %d — skipping", report_id, existing_case_id)
        conn.rollback()
        return {"case_id": existing_case_id, "action": "already_processed"}

    # Ensure created_at is tz-aware (DB stores TIMESTAMPTZ → psycopg2 returns aware)
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    # --- 2. Embed the single report text --------------------------------------------
    model = get_model()
    emb: np.ndarray = model.encode(
        [raw_text], normalize_embeddings=True, convert_to_numpy=True
    ).astype(np.float32)[0]

    # --- 3. Load open-case candidates at the same location (hard filter) ------------
    #    Candidate: same location_id, last report within 3-day recency window,
    #    case not resolved/closed.  We collect member embeddings and compute the
    #    centroid in Python: PostgreSQL has no AVG() aggregate for REAL[] arrays.
    window_cutoff = created_at - timedelta(seconds=W_LOCKED_SEC)
    cur.execute(
        """
        SELECT
            c.id          AS case_id,
            c.location_id,
            c.category_id,
            c.fault_id,
            c.occurrence_seq,
            c.reporter_count,
            c.opened_at,
            MAX(r.created_at) AS last_activity,
            -- Collect all member embeddings; centroid is computed in Python.
            -- PostgreSQL has no AVG() aggregate for REAL[] arrays.
            array_agg(r.embedding) AS all_embeddings
        FROM cases c
        JOIN reports r ON r.case_id = c.id
        WHERE c.location_id = %s
          AND c.status NOT IN ('RESOLVED', 'CLOSED')
          AND r.created_at >= %s
          AND r.embedding IS NOT NULL
        GROUP BY c.id, c.location_id, c.category_id, c.fault_id,
                 c.occurrence_seq, c.reporter_count, c.opened_at
        """,
        (location_id, window_cutoff),
    )
    candidates = cur.fetchall()

    # --- 4. Matcher decision --------------------------------------------------------
    best_case_id: Optional[int] = None
    best_sim = -1.0
    best_case_meta = None

    for (
        c_id, c_loc, c_cat, c_fault_id, c_occ_seq, c_reporter_count,
        c_opened_at, c_last_activity, c_all_embeddings,
    ) in candidates:
        if not c_all_embeddings:
            continue
        # Compute the case centroid from all member embeddings.
        # array_agg from psycopg2 returns a list of REAL[] (list of lists).
        all_embs = np.array(c_all_embeddings, dtype=np.float32)  # shape (n, 384)
        centroid_raw = all_embs.mean(axis=0)                      # (384,)
        centroid = _norm(centroid_raw)
        sim = float(np.dot(emb, centroid))
        if sim > best_sim:
            best_sim = sim
            best_case_id = c_id
            best_case_meta = {
                "fault_id": c_fault_id,
                "occurrence_seq": c_occ_seq,
                "reporter_count": c_reporter_count,
                "opened_at": c_opened_at,
            }

    if best_case_id is not None and best_sim >= T_LOCKED:
        # ATTACH to existing case
        action = "attached"
        case_id = best_case_id
        new_reporter_count = best_case_meta["reporter_count"] + 1
        cur.execute(
            "UPDATE cases SET reporter_count = %s WHERE id = %s",
            (new_reporter_count, case_id),
        )
        cur.execute(
            "UPDATE reports SET case_id = %s, embedding = %s WHERE id = %s",
            (case_id, emb.tolist(), report_id),
        )
        cur.execute(
            """
            INSERT INTO audit_log (actor_id, action, entity_type, entity_id, after_json, reason)
            VALUES (NULL, 'CLUSTER_ASSIGN', 'report', %s, %s, %s)
            """,
            (
                report_id,
                json.dumps({"case_id": case_id, "similarity": round(best_sim, 4)}),
                f"attached to existing case {case_id} (sim={best_sim:.4f})",
            ),
        )
        log.info("Report %d attached to case %d (sim=%.4f)", report_id, case_id, best_sim)

    else:
        # OPEN a new case (and upsert fault)
        action = "new_case"
        fault_id, recurrence_sim = _upsert_fault(cur, emb, location_id, category_id, created_at)
        case_id = _open_case(cur, emb, report_id, raw_text, location_id, category_id,
                             fault_id, created_at)
        # Write the RECURRENCE_LINK audit row here — after case_id is known — so
        # entity_id is correctly populated.  _upsert_fault defers this intentionally.
        if recurrence_sim is not None:
            cur.execute(
                """
                INSERT INTO audit_log (actor_id, action, entity_type, entity_id, after_json, reason)
                VALUES (NULL, 'RECURRENCE_LINK', 'case', %s, %s, %s)
                """,
                (
                    case_id,
                    json.dumps({"fault_id": fault_id, "sim": round(recurrence_sim, 4)}),
                    f"new case {case_id} linked to existing fault {fault_id}",
                ),
            )
        log.info("Report %d opened new case %d (fault %d)", report_id, case_id, fault_id)

    # --- 5. Route -------------------------------------------------------------------
    _route_case(cur, case_id)

    # --- 6. Score -------------------------------------------------------------------
    _score_case(cur, case_id)

    # --- 7. Explain -----------------------------------------------------------------
    _explain_case(cur, case_id)

    conn.commit()
    return {"case_id": case_id, "action": action}


# ---------------------------------------------------------------------------
# Sub-steps
# ---------------------------------------------------------------------------

def _upsert_fault(cur, emb: np.ndarray, location_id: int, category_id: int,
                  report_dt: datetime) -> tuple:
    """
    Link to an existing fault at (location_id, category_id) if the new embedding is
    similar to its centroid (recurrence threshold T, no recency window).
    Otherwise create a new fault.

    Returns (fault_id, recurrence_sim):
      fault_id:       DB id of the matched or newly created fault.
      recurrence_sim: cosine similarity to the matched fault centroid when an existing
                      fault is reused (a recurrence), or None when a new fault is created.
                      The RECURRENCE_LINK audit row is intentionally NOT written here;
                      the caller writes it after case_id is known so entity_id is
                      populated correctly.
    """
    cur.execute(
        """
        SELECT id, occurrence_count, centroid_embedding
        FROM faults
        WHERE location_id = %s AND category_id = %s
        """,
        (location_id, category_id),
    )
    best_fault_id = None
    best_fault_sim = -1.0
    best_fault_count = 0

    for (f_id, f_count, f_centroid_raw) in cur.fetchall():
        if f_centroid_raw is None:
            continue
        f_centroid = _norm(np.array(f_centroid_raw, dtype=np.float32))
        sim = float(np.dot(emb, f_centroid))
        if sim > best_fault_sim:
            best_fault_sim = sim
            best_fault_id = f_id
            best_fault_count = f_count

    if best_fault_id is not None and best_fault_sim >= T_LOCKED:
        # Update centroid: fold the new embedding in, re-normalise.
        # We don't have the old sum_vec directly, but we know count so we can reconstruct:
        #   new_centroid = norm( old_centroid * old_count + emb )
        cur.execute(
            "SELECT centroid_embedding FROM faults WHERE id = %s",
            (best_fault_id,),
        )
        old_centroid_raw = cur.fetchone()[0]
        old_centroid = np.array(old_centroid_raw, dtype=np.float32)
        # Approximate sum_vec from centroid (direction-only; magnitude lost on normalise).
        # Using count as a proxy scale factor preserves the dominant direction.
        new_centroid = _norm(old_centroid * best_fault_count + emb)
        cur.execute(
            """
            UPDATE faults
            SET occurrence_count = occurrence_count + 1,
                centroid_embedding = %s
            WHERE id = %s
            """,
            (new_centroid.tolist(), best_fault_id),
        )
        # RECURRENCE_LINK audit row is written by the caller after case_id is known.
        return best_fault_id, best_fault_sim
    else:
        # New fault — no recurrence link; return None for recurrence_sim.
        cur.execute(
            """
            INSERT INTO faults (location_id, category_id, occurrence_count,
                                first_seen_at, centroid_embedding)
            VALUES (%s, %s, 1, %s, %s)
            RETURNING id
            """,
            (location_id, category_id, report_dt, emb.tolist()),
        )
        return cur.fetchone()[0], None


def _open_case(cur, emb: np.ndarray, report_id: int, raw_text: str,
               location_id: int, category_id: int, fault_id: int,
               opened_at: datetime) -> int:
    """Insert a new case and link the seed report to it."""
    # occurrence_seq = current occurrence_count of the fault (already incremented by _upsert_fault)
    cur.execute("SELECT occurrence_count FROM faults WHERE id = %s", (fault_id,))
    occ_seq = cur.fetchone()[0]  # _upsert_fault already did +1

    title = (raw_text or "")[:120]
    cur.execute(
        """
        INSERT INTO cases (fault_id, occurrence_seq, location_id, category_id,
                           status, title, reporter_count, opened_at)
        VALUES (%s, %s, %s, %s, 'NEW', %s, 1, %s)
        RETURNING id
        """,
        (fault_id, occ_seq, location_id, category_id, title, opened_at),
    )
    case_id = cur.fetchone()[0]

    cur.execute(
        "UPDATE reports SET case_id = %s, embedding = %s WHERE id = %s",
        (case_id, emb.tolist(), report_id),
    )
    cur.execute(
        """
        INSERT INTO audit_log (actor_id, action, entity_type, entity_id, after_json, reason)
        VALUES (NULL, 'CLUSTER_ASSIGN', 'report', %s, %s, %s)
        """,
        (
            report_id,
            json.dumps({"case_id": case_id, "action": "new_case"}),
            f"new case {case_id} opened for report {report_id}",
        ),
    )
    return case_id


def _route_case(cur, case_id: int) -> None:
    """
    Apply routing rules to a single case — identical logic to route_cases.py but
    scoped to one case_id.  Reads routing_rules fresh (no cache), so any rule
    change the department makes takes effect immediately on the next report.
    """
    cur.execute(
        """
        SELECT c.category_id, c.title, c.opened_at, loc.type
        FROM cases c
        JOIN locations loc ON loc.id = c.location_id
        WHERE c.id = %s
        """,
        (case_id,),
    )
    row = cur.fetchone()
    if row is None:
        log.warning("Route: case %d not found", case_id)
        return
    category_id, title, opened_at, loc_type = row
    title_lower = (title or "").lower()

    cur.execute(
        """
        SELECT rule_order, match_category_id, match_location_type,
               match_keyword, target_department_id
        FROM routing_rules
        WHERE active
        ORDER BY rule_order
        """,
    )
    rules = cur.fetchall()

    target = None
    matched_order = None
    for rule_order, m_cat, m_loc_type, m_kw, t_dept in rules:
        if m_cat is not None and m_cat != category_id:
            continue
        if m_loc_type is not None and m_loc_type != loc_type:
            continue
        if m_kw is not None and m_kw.lower() not in title_lower:
            continue
        target = t_dept
        matched_order = rule_order
        break

    if target is None:
        log.warning("Route: no rule matched case %d — department_id stays NULL", case_id)
        return

    cur.execute("SELECT sla_hours FROM departments WHERE id = %s", (target,))
    sla_row = cur.fetchone()
    if sla_row is None:
        log.warning("Route: target department %d not found", target)
        return
    sla_hours = sla_row[0]

    if opened_at.tzinfo is None:
        opened_at = opened_at.replace(tzinfo=timezone.utc)
    sla_due = opened_at + timedelta(hours=sla_hours)

    cur.execute(
        "UPDATE cases SET department_id = %s, sla_due_at = %s WHERE id = %s",
        (target, sla_due, case_id),
    )
    cur.execute(
        """
        INSERT INTO audit_log (actor_id, action, entity_type, entity_id, after_json, reason)
        VALUES (NULL, 'ROUTE_ASSIGNED', 'case', %s, %s, %s)
        """,
        (
            case_id,
            json.dumps({"department_id": target, "matched_rule_order": matched_order}),
            f"matched routing rule #{matched_order}",
        ),
    )
    log.info("Case %d routed to dept %d (rule #%d)", case_id, target, matched_order)


def _score_case(cur, case_id: int) -> None:
    """Score one case and persist the result (append-only, same as score_cases.py)."""
    # Load active weights
    cur.execute(
        """
        SELECT id, w_severity, w_people, w_recurrence, w_age_sla, w_location, norm_params
        FROM scoring_weights
        WHERE active = TRUE
        ORDER BY id DESC LIMIT 1
        """,
    )
    w_row = cur.fetchone()
    if w_row is None:
        log.error("Score: no active scoring_weights row — skipping case %d", case_id)
        return
    weights_id = w_row[0]
    weights = {
        "w_severity": float(w_row[1]), "w_people": float(w_row[2]),
        "w_recurrence": float(w_row[3]), "w_age_sla": float(w_row[4]),
        "w_location": float(w_row[5]),
        "norm_params": w_row[6] if isinstance(w_row[6], dict) else json.loads(w_row[6]),
    }

    # Load case facts
    cur.execute(
        """
        SELECT c.occurrence_seq, c.reporter_count, c.opened_at,
               cat.severity_weight, cat.safety_flag,
               loc.population, loc.criticality_weight,
               COALESCE(dep.sla_hours, ddep.sla_hours) AS sla_hours
        FROM cases c
        JOIN categories cat ON cat.id = c.category_id
        JOIN locations  loc ON loc.id = c.location_id
        LEFT JOIN departments dep  ON dep.id  = c.department_id
        LEFT JOIN departments ddep ON ddep.id = cat.default_department_id
        WHERE c.id = %s
        """,
        (case_id,),
    )
    f_row = cur.fetchone()
    if f_row is None:
        log.error("Score: case %d facts not found", case_id)
        return

    occ_seq, reporter_count, opened_at, sev_w, safety_flag, pop, crit_w, sla_hours = f_row
    if opened_at.tzinfo is None:
        opened_at = opened_at.replace(tzinfo=timezone.utc)

    facts = {
        "case_id": case_id, "occurrence_seq": occ_seq, "reporter_count": reporter_count,
        "opened_at": opened_at, "severity_weight": sev_w, "safety_flag": safety_flag,
        "population": pop, "criticality_weight": crit_w, "sla_hours": sla_hours,
    }
    as_of = datetime.now(timezone.utc)
    res = score_case(facts, weights, as_of)

    cur.execute(
        """
        INSERT INTO scoring_records
            (case_id, weights_version_id, total_score,
             explanation_template_version, computed_at)
        VALUES (%s, %s, %s, %s, %s)
        RETURNING id
        """,
        (case_id, weights_id, res.total_score, "score-v1", as_of),
    )
    record_id = cur.fetchone()[0]

    for c in res.components:
        cur.execute(
            """
            INSERT INTO scoring_components
                (scoring_record_id, input_name, raw_value, normalized_value,
                 weight, contribution)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (record_id, c.input_name, json.dumps(c.raw_value),
             c.normalized_value, c.weight, c.contribution),
        )

    cur.execute(
        """
        UPDATE cases
        SET priority_score = %s, current_scoring_record_id = %s
        WHERE id = %s
        """,
        (res.total_score, record_id, case_id),
    )
    cur.execute(
        """
        INSERT INTO audit_log (actor_id, action, entity_type, entity_id, after_json, reason)
        VALUES (NULL, 'SCORE_COMPUTED', 'case', %s, %s, %s)
        """,
        (
            case_id,
            json.dumps({
                "total_score": res.total_score,
                "scoring_record_id": record_id,
                "weights_version_id": weights_id,
            }),
            f"scored under weights v{weights_id}",
        ),
    )
    log.info("Case %d scored %.2f (record %d)", case_id, res.total_score, record_id)


def _explain_case(cur, case_id: int) -> None:
    """Render and persist the explanation for a case (mirrors explain_cases.py)."""
    cur.execute(
        """
        SELECT c.priority_score, c.current_scoring_record_id
        FROM cases c
        WHERE c.id = %s AND c.current_scoring_record_id IS NOT NULL
        """,
        (case_id,),
    )
    row = cur.fetchone()
    if row is None:
        log.warning("Explain: case %d has no scoring record yet", case_id)
        return
    total_score, record_id = row

    cur.execute(
        """
        SELECT input_name, raw_value, normalized_value, weight, contribution
        FROM scoring_components
        WHERE scoring_record_id = %s
        """,
        (record_id,),
    )
    comps = [
        {
            "input_name": name,
            "raw_value": raw if isinstance(raw, dict) else json.loads(raw),
            "normalized_value": float(norm),
            "weight": float(weight),
            "contribution": float(contrib),
        }
        for name, raw, norm, weight, contrib in cur.fetchall()
    ]

    explanation = render_explanation(float(total_score), comps, "student")
    cur.execute(
        """
        UPDATE scoring_records
        SET explanation_text = %s, explanation_template_version = %s
        WHERE id = %s
        """,
        (explanation, TEMPLATE_VERSION, record_id),
    )
    log.info("Case %d explanation written (record %d): %s", case_id, record_id, explanation[:80])


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    port = int(os.environ.get("INTEL_PORT", "5050"))
    # Eagerly load the model before accepting requests.
    get_model()
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
