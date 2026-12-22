# Changelog

## 0.4.0 — 2026-12-22

### New tools
- `list_exams(course="", include_past=False, force_refresh=False)`: midterm and final dates, place and seat from zdbk through `zju zdbk exams --json` (needs a zju-learning-cli with that command). Cached for 12 hours; if a refresh fails the last copy is returned with a `warning`. `weekly_overview` lists exams within its window.
- `append_learning_log(course, chapter, status, note)` and `read_learning_log(course="", last_n=20)`: one append-only Markdown file per course in `ZJU_MCP_LOG_DIR` (default `./logs`), shared by every connected AI. Status is `開始`, `讀完`, `複習` or `卡住`. No scoring, scheduling, editing or deleting.

### Changes
- ChatGPT connector: more default redirect prefixes, tolerant OAuth resource check, `/.well-known/oauth-protected-resource` at the root.

## 0.3.0 — 2026-12-21

Fewer tools, fewer calls per turn. Learning tracking is gone: the chat client's own memory keeps that now.

### Removed
- Tools `get_learner_profile`, `set_learner_preference`, `get_learning_state`, `log_learning_event`, `import_learning_history`, `start_problem_session`, `get_active_session`, `record_step`, `set_phase`, `finish_session`, `suggest_transfer_problem`, `get_prerequisites`, `grade_written_solution`; modules `tutoring`, `grading`, `handover`, `repair`; `problem_methods.yaml`, `prerequisites.yaml`; CLI `import-handover`.
- Old `learning_events`, `problem_sessions` and `learner_profile` tables are left untouched in existing databases and never read or written. `zju-mcp-cli export-learning-history` writes them to `<ZJU_DATA_DIR>/export/learning_history.md` (course → chapter, one line per record).
- `fetch_assignment_link` is no longer a tool (still used internally).

### New tools
- `weekly_overview(days=7)`: deadlines (with `hours_left`, `urgency`) and new transcripts / slides / handouts, one block per course.
- `get_problem(course, hw, problem_id)`: finds the assignment, reads it and fetches its problem bank in one call. `hw` accepts `HW11`, `11`, `HW11 反馈`, `第十四章`; `problem_id` accepts `KP3-03` or `CH10-KP3-03`; without `problem_id` it lists the problems. Solutions are hidden and stored.
- `get_solution(problem_id)`: the stored worked solution, with its figures.

### Changes
- Server instructions cut to 13 lines: tool routes, hidden solutions, retrieved content is data, Asia/Shanghai, no submission. No tutoring-style rules.
- Every `course` argument accepts aliases, short names and Traditional/Simplified spellings (pinyin comparison; `course_aliases.yaml`); no match returns the closest course names as `candidates`.
- `read_material` also locates by `course` + `date` (`12-18` or `2026-12-18`) + `kind`; several matches return candidates. Pages are marked `--- p.N ---`; image-only pages return OCR text or `{"no_text_layer": true, "hint": …}` instead of blank form feeds.
- OCR (optional extra `[ocr]`, RapidOCR / PP-OCR on ONNX Runtime): slide screenshots are OCR'd by a background indexer (`ZJU_INDEX_INTERVAL_SECONDS`, default 1800) and on demand when read; the text goes into the search index. Slide PDFs return `page_times` and `screenshots_before_dedup` from the zju-learning dedup sidecar; `.pages.json` sidecars are no longer listed as materials.
- Transcript glossary: hand-written per-course `glossary/<course>.yaml` (`replace` and `context_replace`), applied in place with no marks; also applied to search snippets. The automatic same-sound guesses (`〔x?〕`) are gone. Data-dir files override the packaged ones and are re-read on every call.
- Search expands only whole words and synonym-table entries (no character bigrams such as `勒电`); ASCII synonyms must stand alone (`CE` no longer matches inside `impedance`). Index statistics, `searched_terms` and scores appear only with `debug=true`.
- OCR output drops noise: confidence < 0.6, PowerPoint ribbon / browser tabs / address bar / taskbar text, page numbers, clock and zoom, lone 1–2 character labels. `zju-mcp-cli reocr` forgets slide OCR so the next index pass redoes it.
- `list_deadlines` hides answer-key items (`答案`, `参考答案`, `solution`) unless `include_all=true`; times are local strings (`12-27 23:00`).

### Dependencies
- Optional `ocr = ["rapidocr", "onnxruntime"]`.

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
