# Changelog

## 0.2.0 — 2026-12-19

### Tutoring (socratic by default)
- Server instructions rewritten: read `get_learner_profile` first; socratic mode runs problem sessions in three phases (guided → cold_rewrite → transfer) with a progress line, one question per reply, given values only, one name per concept, SVG drawn on the problem's own circuit, no 👉-style emoji, short voice-typo confirmation. The old "complete lesson + 3–5 practice questions" rule now applies only to `tutoring_style=complete`.
- New tables `learner_profile`, `problem_sessions`, `problem_solutions`; new tools `get_learner_profile`, `set_learner_preference`, `start_problem_session`, `get_active_session`, `record_step`, `set_phase`, `grade_written_solution`, `suggest_transfer_problem`, `finish_session`, `get_prerequisites`.
- Mastery redefined: new statuses `guided_done`, `cold_rewrite_pass`, `transfer_pass` (with highest hint level). A method is verified only after a transfer pass at ≤ L1; `log_learning_event` refuses session statuses and unearned method verification. `get_learning_state` adds profile, per-method summaries, `pending_cold_start` and the active session.
- `fetch_assignment_link(hide_solutions=…)` (default on in socratic mode) returns statements and figures only; worked solutions (blockquote blocks, fail-closed) are stored for grading.
- Knowledge YAML (packaged in `zju_mcp/knowledge/`, overridable from `<ZJU_DATA_DIR>/knowledge/`): `problem_methods.yaml` (HW10 method tags, required flags, KP3-01 givens/routine/checkpoints), `prerequisites.yaml` (chapter 10), `synonyms.yaml`, `glossary/电子电路基础.yaml`.

### Fixes
- Import: dict / dict-string weaknesses split into `weakness` (point) and new `weakness_cause`; "無，答對" items become `verified`; near-duplicate weaknesses in the same course are merged. Schema v2 migration (`PRAGMA user_version`) rebuilds `learning_events` keeping ids and repairs existing rows.
- Search: synonym/variant expansion (米勒=密勒=Miller, 史密斯圓圖=Smith chart…), CJK bigram OR matching with a 50 % coverage floor, case-insensitive English, whitespace-tolerant phrases, results ranked by score with `matched` terms; the ambiguous `indexed` field is gone and `index_note` explains the rest.
- Transcripts: per-course glossary post-processing on read (context-gated replacements, otherwise inline 〔建議?〕 marks; automatic same-sound candidates from frequent slide terms are only marked). Files are never modified.
- `list_materials` dates prefer the platform upload time recorded by the zju CLI manifest (`date_source: platform`), then the filename date, then mtime.
- Slide PDFs: `read_material` returns `page_times` from the `<pdf>.pages.json` sidecar written by zju-learning.

### Dependencies
- Added `pyyaml`, `pypinyin`.
