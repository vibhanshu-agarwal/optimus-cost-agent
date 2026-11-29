# Plan 12.15 Task 0: fresh-set sampling proposal

**The problem.** Plan 12.15 needs a sealed fresh set of at least 40 localization requirements (Task 0). Plan 12.14's rule (M1's fresh rule: the
first commit per unconsumed merged PR whose subject starts with fix, fixes, fixed, repair or correct, changing 1 to 6 `src` Python files) finds
only **4 PRs and 11 requirements** on main `e00162d` (14 with later fix commits). Since late November most defect fixes are written as plain
statements ("Recover memory notices after a failed backlog write (#643)"), so the subject test misses them. Census: `m2c-fresh-pool.json`,
`m2c_fresh_census.py`.

**Proposed rule (recommended).** Every merged PR on main `e00162d` that is not in Plan 12.14's pool universe (main `7abbaa2`), that no gold set has
used, and that is a defect fix: an issue it references carries `kind:bug`, or its title starts with a fix word, or it has a fix-subject commit
(the old rule). Excluded as before: every gold-set PR, #475, and now #664 (Plan 12.14's own budget code). The case is the first commit
changing 1 to 6 `src` Python files that keeps a requirement after M1's old-side extraction, unchanged. No count tuning: every eligible PR.

- **Yield:** 25 PRs, 54 requirements (`m2c-bug-census.json`), plus any old-rule PR the label test missed, such as #641.
- **Margin:** Codex verifies each case's gold and can drop a PR without a concrete defect symptom; 14 requirements of headroom over 40.
- **Queries** are drafted by Claude as symptom statements naming no file or identifier, as before, then verified by Codex. The set is sealed
  before Task 2 and opened once, in Task 4.
- **Limit:** historical holdout, not forward-time generalization, as in 12.14.

**Alternatives considered.**
- Keep the old rule: 11 to 14 requirements, below the plan's 40. The plan's qualification gate would rest on too few cases.
- Any commit, defect or not (371 requirements): feature commits make "where would this go" tasks, a different task kind from the earlier sets.
