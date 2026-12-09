# Agent Friday — CREDITS.md
# Acknowledgments and Inspirations

## Architectural Inspirations

### Goose (github.com/aaif-goose/goose)
License: Apache-2.0 | Agentic AI Foundation at the Linux Foundation

The following Agent Friday features were inspired by architectural patterns
observed in the Goose project. All implementations are original Python/Flask
code written specifically for Agent Friday's architecture. No code was copied.

- **Recipe/Workflow System** — Inspired by Goose's YAML-based recipe format
  with parameterization and step sequencing.
- **Declarative Provider Registry** — Inspired by Goose's JSON-file-based
  provider registration enabling zero-code provider addition.
- **Hint System (.fridayhints)** — Inspired by Goose's .goosehints mechanism
  for per-project agent behavior customization.
- **Scoped Subagent Delegation** — Inspired by Goose's isolated agent spawning
  with restricted tool sets.
- **Extension Security Model** — Inspired by Goose's env-var blocklists,
  audit logging, and trust-level gating for MCP extensions.
- **Composable Prompt Manager** — Inspired by Goose's keyed prompt segment
  architecture for modular system prompt construction.
- **Custom Distributions** — Inspired by Goose's distro system for
  preconfigured agent profiles with different tool/workspace/provider defaults.

### Adrian (github.com/secureagentics/adrian)
- **Behavioral Anomaly Detection** — Runtime self-monitoring with 4-score
  anomaly detection (scope drift, privilege escalation, data exfiltration,
  repetition anomaly).

### SkillOpt (github.com/microsoft/SkillOpt)
License: MIT | Microsoft Corporation

Friday's skill optimizer (`skillopt_engine.py`) is inspired by Microsoft's
SkillOpt: a text-space optimizer that trains reusable natural-language skills
against frozen models, with training epochs and regression gates. The
implementation is original; no SkillOpt code is used.

### podcastfy (github.com/souzatharsis/podcastfy)
License: Apache-2.0 | Tharsis T. P. Souza and contributors

Ideas from podcastfy shaped Friday's local podcasts (`services/podcast_engine.py`):
two tagged speakers who alternate, an outline written first, chapters written
one at a time carrying the conversation so far, and a cleaning pass. Only the
idea is borrowed; no code or prompt text is, so no notice is required. The
credit is courtesy.

### jevbox (github.com/extend-hq/jevbox)
No licence published | Extend (CrowdView Inc)

Ideas from jevbox shaped Friday's Library (`services/library/`): searching a
document tree as a chain of small multiple-choice questions with a "none of
these" choice at each step, keeping a few routes alive and parking the weak
ones, keeping page and paragraph positions so answers can cite the exact spot,
building no model-written summaries at index time, and re-checking access
after the model answers. jevbox publishes no licence, so no code, prompt,
wording, icon or asset was used; Friday's implementation was written from a
description of the ideas. jevbox credits TypeSafe's hierarchical
classification, GPT Researcher and PageIndex (MIT) for parts of the design.

### pg-jev (github.com/realZachi/pg-jev)
License: PostgreSQL License | Zachi

Ideas from pg-jev shaped two small parts of the Library: stamping every search
record and every cited answer with the model and question-wording versions that
made it, and a cap on how much document text may leave the machine for one
answer. No pg-jev code, text or asset was used; the Library's own code was
written from a description of the ideas, so no notice is required. The credit
is courtesy.

### Anthropic Research
- **Asimov's cLaws** — Governance framework inspired by Asimov's Laws of
  Robotics, adapted into a formal specification for AI agent constraints.

## Ported code and copied prompts

These are the places where Friday carries another project's code or text, not
only its ideas. Each project's licence notice is reproduced in
THIRD_PARTY_LICENSES.md ("Code and prompts carried in this repository") and
named in NOTICE. A source file that carries such material says so in its
header ("ported from", "vendored from", "port of"); tests/unit/test_source_credits.py
fails when a marker has no entry here.

### career-ops (github.com/career-ops-hq/career-ops)
License: MIT | Copyright (c) 2026 Santiago Fernández de Valderrama

Adapted into `services/career_ops.py`: evidence-grounded evaluation guidance,
location-filter precedence, public Ashby and Lever board compatibility,
and application lifecycle vocabulary. The reference is upstream commit
`24745c5f8a6b2ee56d7c25176d05c4dfe97c5b3b`. Friday runs its own models and
tools; it does not install or execute upstream code for these adaptations.

### obsidian-wiki (github.com/Ar9av/obsidian-wiki)
License: MIT | Copyright (c) 2026 Ar9av

Ported into `services/knowledge_graph/`: community detection, god nodes and
surprising connections (`graph_analysis.py`), question classification and
structural answers (`structural_query.py`), wikilink and frontmatter parsing
(`wiki_graph.py`) and the canonical-path rule for the manifest (`store.py`).
The ports run over Friday's own graph tiers and model calls; the algorithms
and their shape are obsidian-wiki's.

### Microsoft GraphRAG (github.com/microsoft/graphrag), via graphrag-workbench
License: MIT | Copyright (c) Microsoft Corporation

The prompt set under `services/knowledge_graph/prompts/` (extract_graph,
summarize_descriptions, the community report prompts and the local, global
and drift search prompts) is Microsoft GraphRAG's prompt text. The copies
were taken from graphrag-workbench's `prompts/` directory (seven are still
byte-identical to it; Friday's `extract_graph.txt` has since been edited) and
are used as constants; Friday runs them through its own model router and
egress gate.

### graphrag-workbench (github.com/ChristopherLyon/graphrag-workbench)
License: MIT | Copyright (c) 2026 Lyon Industries (Christopher Lyon)

Besides the prompt copies above: the Entity, Relationship and Community
artifact contract Friday's graph store follows (`store.py`, `wiki_graph.py`),
and the force-simulation layout design ported to Python (`layout.py`).

## Generated Art

### Knowledge Galaxy textures (`static/galaxy/`)
Generated with Higgsfield (Google Nano Banana), 2026-09-22, from a written
brief; resized, edge-blended and compressed for the app. No photographs,
logos or third-party artwork.

- `nebula_backdrop.jpg` — equirectangular deep-space backdrop
- `star_glow.png` — star burst sprite (star map, Big Bang flash)
- `gas_giant.jpg` — planet surface (Rings arrangement)
- `ring_profile.png` — radial ring-dust profile (Rings arrangement)
- `shockwave.png` — Big Bang shock ring
- `spiral_haze.png` — face-on galaxy glow (Spiral arrangement)

### Crawl4AI (github.com/unclecode/crawl4ai)
License: Apache-2.0 (with an attribution requirement) | UncleCode (https://x.com/unclecode)

Friday's page reader (`services/page_reader.py`) takes its ideas from
Crawl4AI: scoring page blocks to drop clutter, choosing passages by the
question (BM25) inside a token budget, keeping links as numbered references
beside the text, reading the page's own metadata, and conditional feed
fetches. No Crawl4AI code or dependency is used.

### Headroom (github.com/chopratejas/headroom)
License: Apache-2.0 | Tejas Chopra and the Headroom Contributors

Friday's context compression (`services/context_compressor.py`) uses Headroom
when its compiled core is installed, and passes text through unchanged when it
is not.

### awesome-llm-apps (github.com/Shubhamsaboo/awesome-llm-apps)
License: Apache-2.0 | Shubham Saboo and contributors

Friday's corrective Library search (`services/retrieval_correct.py`) adapts the
corrective-retrieval pattern from its `rag_tutorials/corrective_rag` example:
grade what was retrieved, and when it does not answer, look once more and say
plainly when nothing was found. The grade is Friday's own local evidence check,
the second look is a rule-based keyword search, and there is no web fallback.
The Library's typed answers (`services/library/typed_answer.py`) adapt its
`rag_tutorials/agentic_typed_rag_pydanticai` example: an answer is answered or
refused, each claim carries the passages it cites, a refusal is decided before
any model is asked when the evidence is weak, and quoted words are checked
against the cited passage. Friday's citation check in chat
(`services/citation_heads.py`, when switched on) applies the same idea to chat
replies: a sentence whose cited source does not seem to say it gets one added
line, and the reply's own words and footnotes are left as they are.
All three were written clean-room from the project's READMEs; no code from it is used.

### quantum-safe (github.com/DrCintas/quantum-safe)
License: MIT | DrCintas

Friday's post-quantum migration plan (PQC migration plan, 2026-12-05)
was cross-checked against this agent skill on 2026-12-05. Its read-only
inventory scanner (`pqc_scan.py`, commit 05c80192) was run, unmodified, against
Friday's desktop, phone, tablet, watch, TV and car repositories. It found two
places the first inventory had missed. The proposed rules in
`docs/security/quantum-safe-rules.md` adapt its CLAUDE.md rules block, and
adopt its guidance on algorithm and key IDs, readers-before-writers, capability
checks and TLS group verification. No code from it is included in Friday.

## Works With

### espeak-ng (github.com/espeak-ng/espeak-ng) and phonemizer (github.com/bootphon/phonemizer)
License: GPL-3.0-or-later | the espeak-ng and phonemizer authors

Friday works with espeak-ng to pronounce names Kokoro's dictionary does not
know. It is an optional install, shown with its licence before it is offered,
and it runs as its own helper program (`agent_friday/voice/espeak_helper.py`)
that Friday talks to over a pipe; Friday never imports or loads it, and this
repository contains none of its code or binaries. Without it, Friday spells
such names out.

### Harness² (Google Research, arXiv:2610.14224)
Friday's practice-task trials (try a change to how she works on fixed practice
tasks, old way against new, before the owner decides whether to keep it) were
informed by the idea of probing harness edits in Harness² (Xu et al., 2026). No
code from it is used; the trials, tasks and grader are Friday's own.

## Open Source Dependencies
Every third-party component Friday ships, installs or downloads, with its
version, license and license text, is listed in THIRD_PARTY_LICENSES.md; the
attributions those licenses require are in NOTICE.
