# OpenSpec UI Change Title Parsing & Fallback Hierarchy Exploration

- **Date:** 2026-11-03
- **Topic:** Fix OpenSpec UI showing generic "Proposal" as Change Title instead of Exact Change Name
- **Target Project:** `O:/workspaces/oss/hermes-openspec`
- **Reference Change in Evidence:** Sequence `#83` (`os_f2d2f2`) in `O:/workspaces/ai_agents/hermes-agent/openspec`

---

## 1. Problem Statement & User Observation

In the OpenSpec UI (Kanban board, cards, and detail drawer):
- As observed in user screenshot `upload_qql5ron2.png` (Card `#83`, token `os_f2d2f2` in `IN PROGRESS` column):
  The card header prominently displays **"Proposal"** in bold as its title instead of the actual change name (e.g. `radar-ip-evaluation-and-allow-controls` or `unify-openspec-nerve-crew-kanban-dod-gates`).
- Directly underneath the title "Proposal" sits the document links row: `proposal` | `tasks` | `design` | `specs`, creating redundant visual noise and hiding the real identity of the change.
- When an author writes `proposal.md`, many templates or agents start line 1 with `# Proposal` (or `# Proposal: <Title>`), rather than a descriptive heading.
- When `proposal.md` begins with a generic heading like `# Proposal` or `# Proposal\n`, the OpenSpec backend parser (`_title_from_markdown`) strips `# ` and returns `"Proposal"` as the title.
- The UI frontend (`BoardCard` in `desktop/plugin.js` and `dashboard/dist/index.js`) then prefers `item.title || item.name || 'Untitled'`, displaying `"Proposal"`.

---

## 2. Empirical Investigation & Seam Analysis (Matt Pocock diagnosing-bugs)

### Phase 1: Tracing the Code Seam
In `O:/workspaces/oss/hermes-openspec/dashboard/plugin_api.py`:
```python
def _title_from_markdown(path: Path, fallback: str) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        content_start = 0
        if lines and lines[0].strip() == "---":
            # frontmatter parsing...
            if frontmatter_title:
                return frontmatter_title
            content_start = closing_index + 1

        for line in lines[content_start:]:
            stripped = line.strip()
            if stripped.startswith("# "):
                return stripped[2:].strip() or fallback
    except OSError:
        pass
    return fallback
```

When `line = "# Proposal"`, `stripped[2:].strip()` produces `"Proposal"`.
Because `"Proposal"` is non-empty, it returns `"Proposal"`.

### Primary Defect Vector
1. `_title_from_markdown` treats generic artifact headings (`# Proposal`, `# Proposal:`, `# Tasks`, `# Design`, `# Spec`, `# Specification`) as valid change titles instead of recognizing them as boilerplate heading markers.
2. Even when the proposal header is `# Proposal: <Actual Descriptive Title>`, if someone writes only `# Proposal`, the parser has no guard against generic labels.
3. In `desktop/plugin.js` and `dashboard/dist/index.js`:
   `BoardCard` renders `var title = item.title || item.name || 'Untitled'` without checking if `title` is equal to `'Proposal'` or generic keywords, and without showing the canonical change slug / name if the title is generic.

---

## 3. Empirical Verification Across All Active Changes

We executed a live scan of all 10 active changes under `O:/workspaces/ai_agents/hermes-agent/openspec/changes`:
```
Change Slug                                         Resolved Title from _title_from_markdown
----------------------------------------------------------------------------------------------------------------------
brevo-mcp-vaultwarden-integration                  -> Proposal: Brevo MCP & Vaultwarden Autonomous Email Integration
desktop-dynamic-build-versioning                   -> desktop-dynamic-build-versioning
desktop-installer-env-gateway                      -> desktop-installer-env-gateway
fleet-reboot-resilience-and-subnet-healing         -> Proposal (BROKEN)
full-stack-openspec-crew-nerve-kanban-governance   -> Proposal (BROKEN - Card #83 in screenshot)
hermes-security-hardening-p0-p1                    -> hermes-security-hardening-p0-p1
pipeline-template-integration                      -> pipeline-template-integration
radar-ip-evaluation-and-allow-controls             -> Proposal (BROKEN)
unify-openspec-nerve-crew-kanban-dod-gates         -> Proposal (BROKEN)
vaultwarden-send-email-otp-and-brevo-linker        -> Proposal: Vaultwarden Send Email OTP Verification & Hermes Brevo Link Delivery
```

### Key Empirical Findings:
1. **4 out of 10 active changes (40%)** currently resolve to the literal string `"Proposal"`!
   - `full-stack-openspec-crew-nerve-kanban-governance` (Card `#83` in the screenshot)
   - `fleet-reboot-resilience-and-subnet-healing`
   - `radar-ip-evaluation-and-allow-controls`
   - `unify-openspec-nerve-crew-kanban-dod-gates`
   If multiple of these are moved to the same board column, the user sees multiple cards with the identical title `"Proposal"`.
2. **4 out of 10 active changes** have no H1 heading (starting directly with `## Why`), falling back cleanly to their exact directory name (`desktop-dynamic-build-versioning`, `desktop-installer-env-gateway`, `pipeline-template-integration`, `hermes-security-hardening-p0-p1`). These cards appear clean and unambiguous on the board.
3. **2 out of 10 active changes** have `# Proposal: <Descriptive Title>` which preserves the verbose `"Proposal: "` prefix.

---

### Fleet-wide scan (all 20 registered sources in `openspec.db`, 388 changes incl. archive)

```
generic ("Proposal") = 7    proposal-prefixed ("Proposal: X") = 109
fallback-to-name     = 199  descriptive H1                    = 73
```
Generic offenders: hermes-agent-setup x4 (fleet-reboot-resilience-and-subnet-healing,
full-stack-openspec-crew-nerve-kanban-governance, radar-ip-evaluation-and-allow-controls,
unify-openspec-nerve-crew-kanban-dod-gates), weekly-report archive/2026-10-30-fix-bw-session-precedence,
crew fix-crew-open-chat-button, OpenSpec add-version-command.

=> Only 73/388 (19%) changes carry a genuinely descriptive title. The board is a mix of 4 shapes.

### Upstream origin of `# Proposal` (proven)

`openspec instructions proposal --change <name>` (upstream OpenSpec CLI) returns this template:
```
<template>
# Proposal

## Why
...
```
Agents following the official instructions write `# Proposal` verbatim. So the generic H1 is not an
author mistake — it is the upstream template default. The plugin's own scaffold (`tools.py:609`) writes
no H1 at all (`## Why` first), which is why 199 changes fall back to the slug.

## 4. Root Cause Mechanics (Code Seams)

### Seam 1: `dashboard/plugin_api.py::_title_from_markdown` (Lines 265–293)
- Scans for the first line starting with `# `.
- Does `stripped[2:].strip() or fallback`.
- Any heading that contains only `# Proposal` yields `"Proposal"`.
- It performs zero normalization or generic boilerplate rejection.

### Seam 2: `desktop/plugin.js` (BoardCard @ Line 1143 & ChangeDetailDrawer @ Line 1341)
- `BoardCard` uses:
  ```javascript
  var title = item.title || item.name || 'Untitled'
  ```
  It has no awareness of generic titles and completely discards `item.name` whenever `item.title` is present.
- `ChangeDetailDrawer` uses:
  ```javascript
  var title = query.data && query.data.title ? query.data.title : (change.title || change.name || 'Untitled change')
  var secondary = query.data && query.data.name ? query.data.name : (change.name || '')
  ```
  When `title == 'Proposal'`, the drawer displays `"Proposal"` as the primary H2 and the exact change name as small secondary text.
  When `title == change.name`, it displays the change name twice.

### Seam 3: `dashboard/dist/index.js` (Web Dashboard BoardCard @ Line 727)
- Web dashboard uses `it.title || it.name`, mirroring the exact same issue.

---

## 5. Architectural Options & Solutions

### Option A: Enforce Exact Change Name as Primary Board Identifier (Commander's Suggestion)
- **Principle**: The Kanban board card represents the change entity. In Git, OpenSpec CLI, and Crew cards, the change is known by its exact canonical slug (`item.name`).
- **UI Card Rule**:
  - Primary title on `BoardCard` is always `item.name` (exact change name, e.g. `full-stack-openspec-crew-nerve-kanban-governance`).
  - If a genuine descriptive title exists in `proposal.md` AND is not equal to `item.name` (and not a generic label), display it as a secondary title or tooltip.
- **Pros**: 100% consistent across all cards. Eliminates all ambiguity. Matches developer mental model.
- **Cons**: Card titles will be kebab-case strings rather than title-cased sentences if no secondary title is shown.

### Option B: Backend Generic Filtering + Prefix Stripping (`_title_from_markdown`)
- **Principle**: Enhance `_title_from_markdown` so it never emits boilerplate.
  - Blacklist generic strings: `{"proposal", "change", "rfc", "spec", "specification", "design", "tasks", "overview", "untitled"}` (case-insensitive, ignoring trailing colons/whitespace).
  - Strip leading `Proposal:\s*` or `Change:\s*` prefixes from H1 headings (e.g. `# Proposal: Docker Sandbox Dream Image` becomes `Docker Sandbox Dream Image`).
  - If the remaining string is in the blacklist or empty, return `fallback` (`change_dir.name`).
- **Pros**: Cards with good titles (like `Docker Sandbox Dream Image`) show clean titles; cards with `# Proposal` cleanly fall back to `full-stack-openspec-crew-nerve-kanban-governance`.
- **Cons**: If a card has a title, it shows title; if not, it shows kebab-case. Still has some inconsistency across cards.

### Option C: Combined Defense-in-Depth (Option A + Option B) [RECOMMENDED]
1. **Backend (`plugin_api.py::_title_from_markdown`)**:
   - Filter out all generic headings (`proposal`, `change`, `rfc`, etc.).
   - Strip boilerplate prefixes (`Proposal:`, `Change:`).
   - If generic, return `fallback` (`name`).
2. **Frontend Card & Drawer Display (`desktop/plugin.js` & `dashboard/dist/index.js`)**:
   - On `BoardCard`: Display `item.name` prominently as the primary change identifier (or format it cleanly), and if a distinct descriptive title exists (differing from `item.name` and not generic), show it as subtitle or tooltip.
   - On `DetailDrawer`: If `title` equals `name`, do not redundantly repeat `secondary`. If distinct, show `title` as H2 and `item.name` as secondary slug.

