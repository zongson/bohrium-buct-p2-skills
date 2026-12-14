# Bohrium-BUCT Scientific Agent Skills (Phase 2)

Open-source collection of self-contained, offline-verifiable AI Agent skills across scientific data analysis, scientific figure generation/editing, and academic slide production.

## Included Skills

| Directory | Domain | Highlights |
|---|---|---|
| [`challenge-c0e1e220`](./challenge-c0e1e220) | Scientific Statistical Analysis | One-shot multi-endpoint `suite`, assumption-checked inference, OLS+VIF diagnostics, seeded Bootstrap CIs, report drafting, contract-locked `result.json`, and independent recomputation verification |
| [`challenge-a0e888fa`](./challenge-a0e888fa) | Scientific Table Cleaning | Byte-level encoding/delimiter inspection, `draft-rules` workorder drafting, reversible cell-ledger cleaning (`revision2` zero-imputation guardrails), quarantine & retention auditing |
| [`challenge-9562cc8d`](./challenge-9562cc8d) | Scientific Data Visualization | Customizable publication Matplotlib helpers (Okabe-Ito colorblind-safe/grayscale-redundant), `auto_manifest`, `build-result`, text-bbox collision & anti-misleading baseline auditing |
| [`agent-6aefb2fd`](./agent-6aefb2fd) | Multi-Step Data Analysis Pipeline | Five-stage checkpoint runner with tiered core/presentation SHA-256 caching, SQLite foreign-key/fanout auditing, zero-transcription number provenance binding, and independent lineage verification |
| [`challenge-c6011c12`](./challenge-c6011c12) | Scientific Figure Series Unification (G01) | Tolerant style/asset/term parsing, multi-attribute SVG group matching, self-contained asset embedding, side-by-side comparison contact sheet, quantitative consistency metrics, and image-gen style-lock guidance |
| [`challenge-f2630d48`](./challenge-f2630d48) | Scientific Figure Label Fix & Bilingual Typesetting (G04) | Automatic container OCR text-to-bbox detection with numbered overlay preview, Telea/bilinear gradient background restoration, binary-search bilingual line wrapping, OCR loopback, and zoomed diff crop sheets |
| [`ppt-710fbc72`](./ppt-710fbc72) | Academic PPT Template Adaptation | Compact `deck_markdown.md` & layout recommender, one-shot `--migrate-from` starter-deck adaptation, true OOXML master/layout inheritance, top-level PDF/PNG + `slide_contact_sheet.png` QA |
| [`ppt-6ad93034`](./ppt-6ad93034) | Academic PPT Generation & Editing | Dual-mode master-inheriting generation and non-target-preserving localized editing (`shape_id`, `page+match_text`, `page+role`), before/after diff contact sheet, and 7-root-field `build-result` |
| [`ppt-c7b80f0d`](./ppt-c7b80f0d) | Research Paper to Academic PPT | Multi-backend PDF parser with structured table extraction and automatic `Figure X:` vector-region high-DPI cropping, master-inheriting slide builder, graduated notes deduplication, and contact-sheet QA |

## Design Principles
- **Offline & Self-Contained**: Pure UTF-8 text scripts and references with zero external network requirements or binary assets.
- **Fail-Closed Science, Low-Friction Interface**: Dual-tier `errors` (scientific/contract redlines) vs `warnings` (non-fatal layout guidance) with compact structured JSON CLI summaries.
- **Independent Verification**: Every skill pairs execution scripts with an independent on-disk verifier to check data fidelity, pixel/OOXML preservation, and output contracts.
