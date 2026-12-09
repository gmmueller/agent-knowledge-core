# Example: reviewing a group of proposals

This walkthrough reviews a queue of eight proposals in a copy of the [plain-writing example brain](../examples/workspace/plain-writing/brain.md). Every command and result below is real output from `wiki_edits.py`, run from an owner folder outside the brain. Versions and times differ on each run.

The tool prints complete commands: they name the Python interpreter, the tool and the brain by absolute path, so they work when pasted into any folder. The lines starting with `$` ran exactly as printed. To keep lines short, this page writes the interpreter as `python`, this repository as `<framework>` and the workspace folder as `<workspace>`. For command details, see [reviewing a group of proposals](agent-reference.md#reviewing-a-group-of-proposals).

## The queue

After an agent pass, the queue holds one proposal in each state, plus two proposals for the same page:

| Proposal | What happened | State |
|---|---|---|
| `wiki/rules/rule-omit-needless-words.md` | The owner had added a note, so the page is protected. An agent captured the page `version`, added Strunk's worked example and filed the draft with `--base`. | `ready` |
| `wiki/glossary/padding.md` | An agent drafted a new glossary page (`--base none`). | `ready`, new page |
| `ingest/proposals/circumlocution.md` | An older proposal without version lines, left by an earlier run. | `unverified` |
| `wiki/methods/jargon-audit.md` | An agent proposed wording that the owner had already saved by hand. | `identical` |
| `wiki/topics/clear-prose.md` | An agent captured the version and drafted; the owner edited the page before the draft was filed. | `stale` |
| `ingest/proposals/wiki/principles/reader-attention.md` | A worker was stopped while filing, leaving a header without content. | `invalid` |
| `wiki/debates/debate-economy-and-beauty.md` (two files) | Worker A and worker B each proposed a change to the same debate page. | blocked: same page |

## 1. Plan the whole queue

`plan` with no arguments covers every open proposal. It saves the plan and prints one line per proposal:

```text
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing plan
plan: ingest/review-plans/20261206-232606.md
  1. wiki/glossary/circumlocution.md: unverified
  2. wiki/debates/debate-economy-and-beauty.md: unverified; blocked: wiki/debates/debate-economy-and-beauty.md is also the target of ingest/proposals/wiki/debates/debate-economy-and-beauty.md
  3. wiki/debates/debate-economy-and-beauty.md: ready; blocked: wiki/debates/debate-economy-and-beauty.md is also the target of ingest/proposals/debate-economy-and-beauty.md
  4. wiki/glossary/padding.md: ready
  5. wiki/methods/jargon-audit.md: identical
  6. ingest/proposals/wiki/principles/reader-attention.md: invalid; blocked: cannot be read: ingest/proposals/wiki/principles/reader-attention.md: no '---' line separating the header from the proposed page
  7. wiki/rules/rule-omit-needless-words.md: ready
  8. wiki/topics/clear-prose.md: stale; blocked: stale: the page changed while the proposal was being drafted; approving would overwrite the newer changes
This plan cannot be approved: 4 of 8 proposals are blocked.
To plan only the others: python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing plan ingest/proposals/circumlocution.md ingest/proposals/wiki/glossary/padding.md ingest/proposals/wiki/methods/jargon-audit.md ingest/proposals/wiki/rules/rule-omit-needless-words.md
```

The saved plan shows the target page, versions, state, blockers, notes and diff for each proposal. The data block at the end is what `approve-plan` checks:

````markdown
# Proposal review plan

Created: 2026-12-06T23:26:06
Proposals: 8 selected; 3 would publish a page, 1 would close without writing, 4 blocked
Approval: blocked. Leave out or resolve the blocked proposals, then create a new plan.

| # | Page | State | Blocks approval | Proposal |
|---|---|---|---|---|
| 1 | `wiki/glossary/circumlocution.md` | unverified | no | `ingest/proposals/circumlocution.md` |
| 2 | `wiki/debates/debate-economy-and-beauty.md` | unverified | yes | `ingest/proposals/debate-economy-and-beauty.md` |
| 3 | `wiki/debates/debate-economy-and-beauty.md` | ready | yes | `ingest/proposals/wiki/debates/debate-economy-and-beauty.md` |
| 4 | `wiki/glossary/padding.md` | ready | no | `ingest/proposals/wiki/glossary/padding.md` |
| 5 | `wiki/methods/jargon-audit.md` | identical | no | `ingest/proposals/wiki/methods/jargon-audit.md` |
| 6 | unreadable | invalid | yes | `ingest/proposals/wiki/principles/reader-attention.md` |
| 7 | `wiki/rules/rule-omit-needless-words.md` | ready | no | `ingest/proposals/wiki/rules/rule-omit-needless-words.md` |
| 8 | `wiki/topics/clear-prose.md` | stale | yes | `ingest/proposals/wiki/topics/clear-prose.md` |

## 1. wiki/glossary/circumlocution.md

- Proposal: `ingest/proposals/circumlocution.md` (version c25cfa7489e8)
- Target page: `wiki/glossary/circumlocution.md` (version 7604eb21a8c8)
- Why: Link the familiar-words rule
- Drafted from: unknown; filed against: unknown
- State: unverified: the proposal does not record which page version its draft started from
- Blocks approval: nothing
- Note: the draft's starting version is unknown; check the diff for newer page changes it would undo

```diff
--- wiki/glossary/circumlocution.md (current)
+++ ingest/proposals/circumlocution.md (proposed)
@@ -34,6 +34,7 @@
 
 - [[jargon-audit]]
 - [[rule-omit-needless-words]]
+- [[rule-prefer-familiar-words]]
 
 ## Sources
 
```

## 2. wiki/debates/debate-economy-and-beauty.md

- Proposal: `ingest/proposals/debate-economy-and-beauty.md` (version c0bb554dabda)
- Target page: `wiki/debates/debate-economy-and-beauty.md` (version 77feb248a514)
- Why: Worker B: add a related link
- Drafted from: unknown; filed against: unknown
- State: unverified: the proposal does not record which page version its draft started from
- Blocks approval: wiki/debates/debate-economy-and-beauty.md is also the target of ingest/proposals/wiki/debates/debate-economy-and-beauty.md
- Note: the draft's starting version is unknown; check the diff for newer page changes it would undo

```diff
--- wiki/debates/debate-economy-and-beauty.md (current)
+++ ingest/proposals/debate-economy-and-beauty.md (proposed)
@@ -47,6 +47,7 @@
 
 - [[economy-without-compression]]
 - [[rule-omit-needless-words]]
+- [[rule-prefer-familiar-words]]
 - [[reader-attention]]
 
 ## Sources
```

## 3. wiki/debates/debate-economy-and-beauty.md

- Proposal: `ingest/proposals/wiki/debates/debate-economy-and-beauty.md` (version f03da349f7ff)
- Target page: `wiki/debates/debate-economy-and-beauty.md` (version 77feb248a514)
- Why: Worker A: add an open question
- Drafted from: 77feb248a514; filed against: 77feb248a514
- State: ready: the page is unchanged since the draft was started
- Blocks approval: wiki/debates/debate-economy-and-beauty.md is also the target of ingest/proposals/debate-economy-and-beauty.md

```diff
--- wiki/debates/debate-economy-and-beauty.md (current)
+++ ingest/proposals/wiki/debates/debate-economy-and-beauty.md (proposed)
@@ -49,6 +49,10 @@
 - [[rule-omit-needless-words]]
 - [[reader-attention]]
 
+## Open questions
+
+- **Inference:** Does the economy rule change for spoken prose?
+
 ## Sources
 
 - [[strunk-concision]]
```

## 4. wiki/glossary/padding.md

- Proposal: `ingest/proposals/wiki/glossary/padding.md` (version 3543082aa621)
- Target page: `wiki/glossary/padding.md` (does not exist yet)
- Why: New glossary term used by two rule pages
- Drafted from: none; filed against: none
- State: ready: the page is unchanged since the draft was started
- Blocks approval: nothing
- Note: creates a new page

```diff
--- wiki/glossary/padding.md (new page)
+++ ingest/proposals/wiki/glossary/padding.md (proposed)
@@ -0,0 +1,18 @@
+---
+type: glossary
+sources:
+- library/quiller-couch/raw/book/on-the-art-of-writing-selected.md
+- library/strunk/raw/web/00000000-the-elements-of-style-principles-wikisource-the-free-online.md
+updated: '2026-11-21'
+evidence: practitioner
+freshness: evergreen
+---
+
+# Padding
+
+Words that add length without adding meaning. ([[library/strunk/raw/web/00000000-the-elements-of-style-principles-wikisource-the-free-online]] @ ¶136; [[library/quiller-couch/raw/book/on-the-art-of-writing-selected]] @ p. 121)
+
+## Related
+
+- [[rule-omit-needless-words]]
+- [[circumlocution]]
```

## 5. wiki/methods/jargon-audit.md

- Proposal: `ingest/proposals/wiki/methods/jargon-audit.md` (version e34e6c091360)
- Target page: `wiki/methods/jargon-audit.md` (version ba05f5c26ca1)
- Why: Adopt the release checklist wording
- Drafted from: ba05f5c26ca1; filed against: ba05f5c26ca1
- State: identical: the page already has the proposed content
- Blocks approval: nothing
- Note: the page already has this text; approval closes the proposal without writing

No differences.

## 6. unreadable proposal

- Proposal: `ingest/proposals/wiki/principles/reader-attention.md` (version 042425d42e1a)
- Blocks approval: cannot be read: ingest/proposals/wiki/principles/reader-attention.md: no '---' line separating the header from the proposed page

## 7. wiki/rules/rule-omit-needless-words.md

- Proposal: `ingest/proposals/wiki/rules/rule-omit-needless-words.md` (version 967b42a8b8ff)
- Target page: `wiki/rules/rule-omit-needless-words.md` (version f48ecbb15372)
- Why: Add Strunk's worked example from the misuse list
- Drafted from: f48ecbb15372; filed against: f48ecbb15372
- State: ready: the page is unchanged since the draft was started
- Blocks approval: nothing

```diff
--- wiki/rules/rule-omit-needless-words.md (current)
+++ ingest/proposals/wiki/rules/rule-omit-needless-words.md (proposed)
@@ -20,6 +20,7 @@
 - All three voices target padding: Strunk’s unnecessary parts, Quiller-Couch’s circumlocution and repeated thought, and the Fowlers’ preference for a single word. ([[library/strunk/raw/web/00000000-the-elements-of-style-principles-wikisource-the-free-online]] @ ¶136; [[library/quiller-couch/raw/book/on-the-art-of-writing-selected]] @ p. 121; [[library/quiller-couch/raw/book/on-the-art-of-writing-selected]] @ p. 131; [[library/fowler/raw/web/00000000-the-king-s-english-part-1-chapter-1-wikisource-the-free-onli-recapture-20261120]] @ ¶6)
 - Strunk explicitly preserves necessary detail; the Fowlers preserve meaning and appropriate register. ([[library/strunk/raw/web/00000000-the-elements-of-style-principles-wikisource-the-free-online]] @ ¶136; [[library/fowler/raw/web/00000000-the-king-s-english-part-1-chapter-1-wikisource-the-free-onli-recapture-20261120]] @ ¶47)
 - Quiller-Couch’s instruction to delete a darling targets extraneous fine writing in its immediate context. ([[library/quiller-couch/raw/book/on-the-art-of-writing-selected]] @ p. 297)
+- Strunk's own example of padding is "the question as to whether", which he reduces to "whether". ([[library/strunk/raw/web/00000000-the-elements-of-style-misuse-wikisource-the-free-online-libr]] @ ¶10)
 
 ## Why
 
```

## 8. wiki/topics/clear-prose.md

- Proposal: `ingest/proposals/wiki/topics/clear-prose.md` (version 3015c13aa5f1)
- Target page: `wiki/topics/clear-prose.md` (version 2040d7809b76)
- Why: Point readers at the revision method
- Drafted from: 71eec7589b92; filed against: 2040d7809b76
- State: stale: the page changed while the proposal was being drafted
- Blocks approval: stale: the page changed while the proposal was being drafted; approving would overwrite the newer changes

```diff
--- wiki/topics/clear-prose.md (current)
+++ ingest/proposals/wiki/topics/clear-prose.md (proposed)
@@ -12,7 +12,7 @@
 
 # Clear prose
 
-**Owner:** Start new writers with [[paragraph-plan]].
+See also [[revision-pass]].
 
 Practical clarity is a teachable aim, bounded by purpose and genre. ([[library/strunk/raw/web/00000000-the-elements-of-style-introduction-wikisource-the-free-onlin]] @ ¶2; [[library/fowler/raw/web/00000000-the-king-s-english-part-1-chapter-1-wikisource-the-free-onli-recapture-20261120]] @ ¶4; [[library/quiller-couch/raw/book/on-the-art-of-writing-selected]] @ p. 52)
 
```

## Plan data

```json
{
  "version": 1,
  "created": "2026-12-06T23:26:06",
  "entries": [
    {
      "proposal": "ingest/proposals/circumlocution.md",
      "proposal_version": "c25cfa7489e812446111b4a1d2471811188cf3b671bad1d70c9f413f3222bd97",
      "page": "glossary/circumlocution.md",
      "page_version": "7604eb21a8c8c80279e567e2f831666b2b94416baf32cfc729d4f55f6a9161e7",
      "state": "unverified",
      "blockers": []
    },
    {
      "proposal": "ingest/proposals/debate-economy-and-beauty.md",
      "proposal_version": "c0bb554dabda35cf179fa6aa9d54a0df1db12a5c8cf73e94feb4b9fe85644f6d",
      "page": "debates/debate-economy-and-beauty.md",
      "page_version": "77feb248a5140415204f856795459cb812db656ddff98044da4b78384c83986b",
      "state": "unverified",
      "blockers": [
        "wiki/debates/debate-economy-and-beauty.md is also the target of ingest/proposals/wiki/debates/debate-economy-and-beauty.md"
      ]
    },
    {
      "proposal": "ingest/proposals/wiki/debates/debate-economy-and-beauty.md",
      "proposal_version": "f03da349f7ff29bd39ba9012ab50681e6e43f0a7308c259eb239c8d098f1d780",
      "page": "debates/debate-economy-and-beauty.md",
      "page_version": "77feb248a5140415204f856795459cb812db656ddff98044da4b78384c83986b",
      "state": "ready",
      "blockers": [
        "wiki/debates/debate-economy-and-beauty.md is also the target of ingest/proposals/debate-economy-and-beauty.md"
      ]
    },
    {
      "proposal": "ingest/proposals/wiki/glossary/padding.md",
      "proposal_version": "3543082aa6211c0e74af2007c09ca66d29f883178db86fd4acd9dc95b73bc14f",
      "page": "glossary/padding.md",
      "page_version": null,
      "state": "ready",
      "blockers": []
    },
    {
      "proposal": "ingest/proposals/wiki/methods/jargon-audit.md",
      "proposal_version": "e34e6c091360597f90e85d56c8480bab2bcf315627531164b0b58f38633c5613",
      "page": "methods/jargon-audit.md",
      "page_version": "ba05f5c26ca138d707519c067da6dce2283463482acc98c4f8b60892c8224bf0",
      "state": "identical",
      "blockers": []
    },
    {
      "proposal": "ingest/proposals/wiki/principles/reader-attention.md",
      "proposal_version": "042425d42e1a13174ab630792a84ab38493ec62b439d2ce4c674f88b6e5beb2e",
      "page": null,
      "page_version": null,
      "state": "invalid",
      "blockers": [
        "cannot be read: ingest/proposals/wiki/principles/reader-attention.md: no '---' line separating the header from the proposed page"
      ]
    },
    {
      "proposal": "ingest/proposals/wiki/rules/rule-omit-needless-words.md",
      "proposal_version": "967b42a8b8ffa749be977b05273eb1a2e610dfaae10f9972b7b130691ec68647",
      "page": "rules/rule-omit-needless-words.md",
      "page_version": "f48ecbb153720096a54d49340843e9fbe37712465bc7d8853777d720e90ad4dd",
      "state": "ready",
      "blockers": []
    },
    {
      "proposal": "ingest/proposals/wiki/topics/clear-prose.md",
      "proposal_version": "3015c13aa5f1501cc6618e0c4d1418254aa8d6fb1de9059408c4b0a2c31d59a3",
      "page": "topics/clear-prose.md",
      "page_version": "2040d7809b763152a0064a136165ed4705177d2d78185a4cee19eeb82ca97d5a",
      "state": "stale",
      "blockers": [
        "stale: the page changed while the proposal was being drafted; approving would overwrite the newer changes"
      ]
    }
  ]
}
```
````

This plan cannot be approved. The stale proposal would remove the owner's newer line (see its diff). The unreadable file has no content, and the two debate proposals would overwrite each other.

## 2. Plan the proposals that can be approved

`plan` printed a command for the proposals without blockers. Running it saves a plan that can be approved and prints the command that approves exactly that file:

```text
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing plan ingest/proposals/circumlocution.md ingest/proposals/wiki/glossary/padding.md ingest/proposals/wiki/methods/jargon-audit.md ingest/proposals/wiki/rules/rule-omit-needless-words.md
plan: ingest/review-plans/20261206-232607.md
  1. wiki/glossary/circumlocution.md: unverified
  2. wiki/glossary/padding.md: ready
  3. wiki/methods/jargon-audit.md: identical
  4. wiki/rules/rule-omit-needless-words.md: ready
Approve this exact plan: python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing approve-plan ingest/review-plans/20261206-232607.md --plan-version 53b76028fd46
```

## 3. A change after planning stops the approval

Before the owner approves, an agent re-files `padding.md` with different wording. `approve-plan` checks every proposal and page against the plan and publishes nothing:

```text
# (an agent re-files padding.md with different wording after the plan was made)
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing approve-plan ingest/review-plans/20261206-232607.md --plan-version 53b76028fd46
Stopped before publishing anything: ingest/proposals/wiki/glossary/padding.md changed since the plan was made. Review the proposals and create a new plan.
```

## 4. Plan again, approve, and inspect the result

The owner runs the narrower `plan` command again, reads the new plan (it shows the new wording) and runs the `approve-plan` command it prints:

```text
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing plan ingest/proposals/circumlocution.md ingest/proposals/wiki/glossary/padding.md ingest/proposals/wiki/methods/jargon-audit.md ingest/proposals/wiki/rules/rule-omit-needless-words.md
plan: ingest/review-plans/20261206-232607-2.md
  1. wiki/glossary/circumlocution.md: unverified
  2. wiki/glossary/padding.md: ready
  3. wiki/methods/jargon-audit.md: identical
  4. wiki/rules/rule-omit-needless-words.md: ready
Approve this exact plan: python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing approve-plan ingest/review-plans/20261206-232607-2.md --plan-version fa0a2dd4e674
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing approve-plan ingest/review-plans/20261206-232607-2.md --plan-version fa0a2dd4e674
approved: wrote wiki/glossary/circumlocution.md; record: ingest/proposals-closed/circumlocution.20261206-232608.approved.md
approved: wrote wiki/glossary/padding.md; record: ingest/proposals-closed/wiki/glossary/padding.20261206-232608.approved.md
approved: page already matched wiki/methods/jargon-audit.md; record: ingest/proposals-closed/wiki/methods/jargon-audit.20261206-232608.approved.md
approved: wrote wiki/rules/rule-omit-needless-words.md; record: ingest/proposals-closed/wiki/rules/rule-omit-needless-words.20261206-232608.approved.md
approved 4 proposals from ingest/review-plans/20261206-232607-2.md
3 approved pages keep owner protection.
To let agents edit them directly: python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing accept glossary/circumlocution.md glossary/padding.md rules/rule-omit-needless-words.md
```

Each approved proposal is moved to `ingest/proposals-closed/` with a decision record. The record names the page version that was published and the plan, followed by the approved proposal exactly as reviewed:

```text
Decision: approved
Decided: 2026-12-06T23:26:08
Page: wiki/rules/rule-omit-needless-words.md version 2340700cf6cf
Plan: ingest/review-plans/20261206-232607-2.md (version fa0a2dd4e674)

# Proposed wiki change

Date: 2026-12-06
Page: wiki/rules/rule-omit-needless-words.md
Drafted-from: f48ecbb153720096a54d49340843e9fbe37712465bc7d8853777d720e90ad4dd
Filed-against: f48ecbb153720096a54d49340843e9fbe37712465bc7d8853777d720e90ad4dd
Why: Add Strunk's worked example from the misuse list
...
```

Approved pages keep owner protection, so `status` lists them (with `clear-prose.md`, which the owner edited). The owner can release them with the printed `accept` command:

```text
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing status
changed: wiki/glossary/circumlocution.md
added: wiki/glossary/padding.md
changed: wiki/rules/rule-omit-needless-words.md
changed: wiki/topics/clear-prose.md
4 pages differ from the baseline
agent pass: closed (4 protected pages)
```

## 5. A single proposal

The stale `clear-prose.md` proposal is rejected, and the agent drafts again from the current page. One proposal does not need a plan: `review` prints the approve command for what was reviewed:

```text
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing reject topics/clear-prose.md --why "owner edited the page while the agent drafted"
rejected; record: ingest/proposals-closed/wiki/topics/clear-prose.20261206-232608.rejected.md
# (the agent captures the version, redrafts and files again with --base)
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing review topics/clear-prose.md
Proposal: ingest/proposals/wiki/topics/clear-prose.md
Page: wiki/topics/clear-prose.md
Date: 2026-12-06
Why: Point readers at the revision method
Drafted from: 2040d7809b76; filed against: 2040d7809b76; page now: 2040d7809b76; proposal version: 197ed618926e
State: ready: the page is unchanged since the draft was started; `approve` will apply it
Approve what you reviewed: python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing approve ingest/proposals/wiki/topics/clear-prose.md --page-version 2040d7809b76 --proposal-version 197ed618926e

--- wiki/topics/clear-prose.md (current)
+++ ingest/proposals/wiki/topics/clear-prose.md (proposed)
@@ -13,6 +13,8 @@
 # Clear prose
 
 **Owner:** Start new writers with [[paragraph-plan]].
+
+See also [[revision-pass]].
 
 Practical clarity is a teachable aim, bounded by purpose and genre. ([[library/strunk/raw/web/00000000-the-elements-of-style-introduction-wikisource-the-free-onlin]] @ ¶2; [[library/fowler/raw/web/00000000-the-king-s-english-part-1-chapter-1-wikisource-the-free-onli-recapture-20261120]] @ ¶4; [[library/quiller-couch/raw/book/on-the-art-of-writing-selected]] @ p. 52)
 
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing approve ingest/proposals/wiki/topics/clear-prose.md --page-version 2040d7809b76 --proposal-version 197ed618926e
approved: wrote wiki/topics/clear-prose.md; record: ingest/proposals-closed/wiki/topics/clear-prose.20261206-232610.approved.md
wiki/topics/clear-prose.md stays protected as an owner edit.
To let agents edit it directly: python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing accept topics/clear-prose.md
```

## 6. An interrupted approval

In a second copy of the same queue, the `approve-plan` process was killed after it published the second page. `review` shows what each proposal's page holds, and every decision waits for `recover`:

```text
# (the approve-plan process was killed after publishing the second page)
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing review
Interrupted approval of 4 proposals from plan ingest/review-plans/20261206-232614-2.md (started 2026-12-06T23:26:14):
  1. ingest/proposals/circumlocution.md for wiki/glossary/circumlocution.md: Published: yes. wiki/glossary/circumlocution.md has the approved text (version 2db1d1b974e4).
  2. ingest/proposals/wiki/glossary/padding.md for wiki/glossary/padding.md: Published: yes. wiki/glossary/padding.md has the approved text (version 2a5af44200ee).
  3. ingest/proposals/wiki/methods/jargon-audit.md for wiki/methods/jargon-audit.md: Published: yes. wiki/methods/jargon-audit.md has the approved text (version ba05f5c26ca1).
  4. ingest/proposals/wiki/rules/rule-omit-needless-words.md for wiki/rules/rule-omit-needless-words.md: Published: no. wiki/rules/rule-omit-needless-words.md still has the version from before the approval (f48ecbb15372). The proposal stays open.
  Finish it: python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing recover
...
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing approve-plan ingest/review-plans/20261206-232614-2.md --plan-version fdc33741fba0
An approval of 4 proposals was interrupted. See what was published with: python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing review
Then finish it before deciding other proposals: python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing recover
```

Running the printed `recover` command finishes the published proposals without writing any page again and leaves the rest open:

```text
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing recover
Interrupted approval of 4 proposals from plan ingest/review-plans/20261206-232614-2.md (started 2026-12-06T23:26:14):
  1. ingest/proposals/circumlocution.md for wiki/glossary/circumlocution.md: Published: yes. wiki/glossary/circumlocution.md has the approved text (version 2db1d1b974e4).
  2. ingest/proposals/wiki/glossary/padding.md for wiki/glossary/padding.md: Published: yes. wiki/glossary/padding.md has the approved text (version 2a5af44200ee).
  3. ingest/proposals/wiki/methods/jargon-audit.md for wiki/methods/jargon-audit.md: Published: yes. wiki/methods/jargon-audit.md has the approved text (version ba05f5c26ca1).
  4. ingest/proposals/wiki/rules/rule-omit-needless-words.md for wiki/rules/rule-omit-needless-words.md: Published: no. wiki/rules/rule-omit-needless-words.md still has the version from before the approval (f48ecbb15372). The proposal stays open.
wiki/glossary/circumlocution.md: approval finished; the proposal was closed.
  wiki/glossary/circumlocution.md keeps owner protection.
  To let agents edit it directly: python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing accept glossary/circumlocution.md
  record: ingest/proposals-closed/circumlocution.20261206-232614.approved.md
wiki/glossary/padding.md: approval finished; the proposal was closed.
  wiki/glossary/padding.md keeps owner protection.
  To let agents edit it directly: python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing accept glossary/padding.md
  record: ingest/proposals-closed/wiki/glossary/padding.20261206-232614.approved.md
wiki/methods/jargon-audit.md: approval finished; the proposal was closed.
  record: ingest/proposals-closed/wiki/methods/jargon-audit.20261206-232614.approved.md
wiki/rules/rule-omit-needless-words.md: nothing was approved; review the proposal again and approve or reject it.
$ python -X utf8 -I <framework>/tools/wiki_edits.py --brain <workspace>/plain-writing proposals
ingest/proposals/debate-economy-and-beauty.md
ingest/proposals/wiki/debates/debate-economy-and-beauty.md
ingest/proposals/wiki/principles/reader-attention.md
ingest/proposals/wiki/rules/rule-omit-needless-words.md
ingest/proposals/wiki/topics/clear-prose.md
```

The rule proposal is open again with its original versions, so it can be planned and approved again.

## 7. The remaining blocked proposals

- **Invalid** (`reader-attention.md`): reject it by path. The record in `ingest/proposals-closed/` keeps the partial file. Ask the agent to file it again.
- **Same page** (`debate-economy-and-beauty.md`): decide which change to keep. Reject the other, then plan and approve the one you keep. If both changes are wanted, ask an agent to combine them into one proposal.
