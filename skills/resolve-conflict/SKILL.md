---
name: resolve-conflict
description: Merge the base branch (main, etc.) into the working branch, resolve any conflicts by reading the intent of the changes on both sides, verify the result, and push. Use when a PR/MR shows "conflicts" or "cannot be merged", or when the user wants to catch up with the base branch. Use this proactively for requests like "resolve the conflicts", "fix the conflicts and push", "merge main in", "this is conflicting, sort it out", "the PR can't be merged", "catch up with the latest main" (e.g. 「コンフリクト解決して」「コンフリクト直して push して」「main 取り込んで」「conflict してるから何とかして」「PR がマージできない」「最新の main に追従して」), even without explicit instructions. Do not use it when rebase is explicitly requested, or for requests that only push or create a PR with no conflict involved.
---

# resolve-conflict

Merge the base branch into the working branch with a **merge**, resolve the conflicts, and push.

It uses merge rather than rebase because that avoids rewriting history. The change goes out as a normal push, so it does not break comment positions in a PR/MR under review, or the local copies of collaborators who have the same branch. This skill never force-pushes.

## 1. Pre-checks

```bash
git status --short --branch
```

- **Uncommitted changes exist**: stop and tell the user. Stashing or committing on your own could mix in changes the user did not intend, or make it unclear where their changes went
- **A merge/rebase is already in progress** (`.git/MERGE_HEAD` or `.git/rebase-merge` exists): report the state and ask whether to continue or abort
- **Currently on the base branch itself**: stop, because the target to merge into is wrong

## 2. Identify the base branch

Try the following in order and use the first one that works.

1. GitHub PR: `gh pr view --json baseRefName -q .baseRefName`
2. GitLab MR: `glab mr view -F json | jq -r .target_branch`
3. The remote's default branch: `git symbolic-ref --short refs/remotes/origin/HEAD` (strip the `origin/`)

If the user specified a base branch, that takes priority.

## 3. Merge it in

```bash
git fetch origin
```

If the remote side of your own branch (`origin/<working branch>`) is ahead of the local one, merge that first (`git merge origin/<working branch>`). Otherwise the final push is rejected as non-fast-forward.

```bash
git merge origin/<base>
```

If no conflict occurs, go on to the verification in step 5.

## 4. Resolve the conflicts

```bash
git diff --name-only --diff-filter=U
```

For each file, do not choose mechanically by looking only at the contents between the markers. Resolve it after understanding **what each side was trying to do**. Discarding one side silently drops the other side's fix (a bug fix, a rename, etc.), which can cause problems later even if the tests pass.

To investigate the intent:

```bash
git log --oneline --left-right HEAD...MERGE_HEAD -- <file>   # commits that touched the file on either side
git diff $(git merge-base HEAD MERGE_HEAD) MERGE_HEAD -- <file>  # changes on the base side
git diff $(git merge-base HEAD MERGE_HEAD) HEAD -- <file>        # changes on your side
```

Policy by file type:

| Type | Policy |
|---|---|
| Regular code | Write it so that the intent of both sides holds. Example: one side renamed a function and the other added a call to it → make the added call use the new name too |
| Additions to imports or lists | Keep both additions. Follow any ordering convention (alphabetical, etc.) |
| Lockfiles (package-lock.json, yarn.lock, pnpm-lock.yaml, poetry.lock, Gemfile.lock, go.sum, etc.) | Do not edit by hand. Resolve the conflicts in the source file (package.json, etc.) first, take the base side's lockfile (`git checkout --theirs <lockfile>`), then regenerate it with the package manager (`npm install`, `pnpm install`, `poetry lock --no-update`, etc.) |
| Generated files (code generation output, snapshots, etc.) | Resolve the source first, then regenerate |
| Deleted on one side, modified on the other | Find out the intent of the deleting side (moved, or no longer needed). If moved, apply the changes at the new location. If you cannot decide, go to "When to ask the user" below |

### When to ask the user

Ask the user only about spots where the changes on both sides collide semantically and the code and commit history do not tell you which to keep. Examples: both sides changed the same setting to different values; both sides rewrote the same conditional branch with different logic.

When asking, show the location (file and line), the contents of both sides with the commit messages that introduced each, and the options (your side / base side / a combined proposal). Resolve the other, obvious spots first, and bring only the ones that need a decision.

If the user says they want to call off the merge, restore the original state with `git merge --abort`.

## 5. Verify

```bash
git diff --check                       # leftover markers and whitespace problems
rg -n '^(<<<<<<<|=======|>>>>>>>)( |$)' $(git diff --name-only --cached; git diff --name-only)
```

Then run the build, type check, lint, and tests the repository uses that are **relevant to the conflicted files** (look in the README, Makefile, package.json scripts, and CI config). If the full test suite is too heavy, narrow it to the relevant scope.

If a test fails, work out whether this merge caused it or whether it was already failing on the base branch. If the merge caused it, fix it. If it is a base-side problem, do not fix it and report it instead (it is outside the scope of this change).

## 6. Commit and push

```bash
git add <resolved files>
git commit
```

Follow the user's and the repository's conventions for the commit message's language and format. In the body, briefly note the resolutions that involved a judgment call (which side was taken and why).

```bash
git push
```

If the push is rejected, run `git fetch` and repeat from step 3. Do not overwrite with a force-push. A rejection means someone else pushed in the meantime, and overwriting would erase their changes.

## 7. Report

- The base branch that was merged in, and the merge commit created
- How each conflicted file was resolved (one line each)
- Spots decided by confirming with the user
- The verification that was run and its results (note any pre-existing failures on the base side too)
- The push destination
