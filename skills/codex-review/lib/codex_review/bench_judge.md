# Judging one task of the review bench

Strictly read-only: never edit, commit, stash or check out anything in the task's repository, never run codex or tests, never connect to production. Reading code with `git show`, `git grep`, `git log`, `rg` and `sed -n` is all you need.

Several reviewers reviewed the same change (a snapshot commit `target` on top of `base`, both in the packet's header). Reviewer `orig` is the stored review: after it the author resolved each finding (`fixed`, `dismissed`, `deferred`, `declined`, with a note) — strong evidence, but it can be wrong. The lettered reviewers are anonymous models. The verdicts score the reviewers on how many real problems they find and how much junk they produce. Judge the content only and do not guess who is who. Never open `~/.claude/codex-review/bench/runs/` or `results.json`: they would un-blind the reviewers.

The packet header gives the paths: what the user asked for (the change is meant to do this), the diff (can be large: grep it, read ranges), the repository, where to write the verdict and the ids file.

- Code at the reviewed state: `git -C <repo> show <target>:<path> | sed -n 'A,Bp'`, `git -C <repo> grep -n <pattern> <target> -- <paths>`; at base the same with `<base>`.
- What happened after the review is evidence that a finding was real: `git -C <repo> log origin/<branch> --since=<review date> --until=<+1 day> --format='%h %ad %s' -- <path>`, then `git show <commit> -- <path>`.

## Steps

1. Cluster: put findings that describe the same root defect into one cluster, even with different wording or lines. Every finding id goes into exactly one cluster; a finding that bundles several defects goes to its main one.
2. Verify each cluster against the code at `target` and decide:
   - `real` — the defect exists at `target` and is worth fixing: a bug, regression, money, ledger, access or data risk, broken UX, a misleading or dead piece of code, a duplication with a concrete better owner;
   - `false` — the claim is wrong (the code does not do that, the scenario cannot happen, it is handled elsewhere), or it fights what the user explicitly asked for;
   - `noise` — technically true but of no practical value: taste, speculation, trivia;
   - `severity` for `real`, by your own judgment rather than the reviewer's label: `high` — breaks a main flow, loses or misbills money, leaks data or access, crashes for users; `medium` — a real bug in a plausible edge case or a noticeable regression; `low` — a minor real issue: cleanup, duplication, dead code, a rare edge case. `null` for `false` and `noise`;
   - `pre_existing` — true when the defect was already at `base` and the change did not make it worse.
3. Be efficient: a few targeted reads per cluster. If a reasonable check leaves you unsure, choose the most likely verdict and set `confidence` to `low`. Aim for ~20 minutes.

When the packet lists already judged clusters, keep them and their verdicts as they are: put each new finding into one of them when it is the same defect, or into a new cluster numbered after the last one, verified the same way.

## Output

Write the verdict file named in the header, with every cluster, old and new:

```json
{"task": "<task>", "clusters": [
  {"id": "C1", "title": "краткое название по-русски", "verdict": "real", "severity": "medium",
   "pre_existing": false, "confidence": "high", "reason": "одно предложение по-русски: почему так",
   "findings": ["orig.F1", "C.F2"]}
]}
```

Then check with a short python snippet that the ids in `clusters[*].findings` are exactly the list in the ids file: none missing, none twice. Reply with one line: the verdict path and the number of clusters per verdict.
