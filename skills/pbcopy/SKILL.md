---
name: pbcopy
description: Identify the part of Claude's previous output that the user wants to paste somewhere else (a command, code block, PR/MR description draft, Slack message, SQL, etc.) and copy it to the macOS clipboard with pbcopy. Use this proactively for requests like "copy that", "put it in the clipboard", "pbcopy it", "let me paste that", "give me that command again", "I want to paste that" (e.g. 「コピーして」「クリップボードに入れて」「pbcopy して」「コピペできるようにして」「さっきのコマンドちょうだい」「それ貼りたい」), even when the word pbcopy is not mentioned. Do not use it for requests that only want a file saved to disk, or for copying git commits/branches (cherry-pick, etc.).
---

# pbcopy

Extract only "what the user wants to paste elsewhere" from the previous output and put it on the clipboard. The user will use it as-is at the destination (terminal, browser form, Slack, etc.), so every stray character becomes something they have to delete by hand. Avoiding that is the whole point of this skill.

## 1. Decide what to copy

If the user specified a target ("the second command", "the PR description"), follow that. Otherwise, think about where the user is likely to go next and what they will do there, based on your previous output and the flow of the conversation, and pick one item.

- If you asked them to run a command, that command (e.g. after "please run `! gcloud auth login`", copy that command)
- If you wrote a draft they asked for (PR description, Slack post, email text), the entire body of that draft
- If there is exactly one code block, that block
- If there are several candidates, pick the one closest to the purpose of the conversation. Do not ask back; state in your report what you chose, and let the user correct you if it was wrong

Extract it in a form that works as-is at the destination.

- Do not include the code fence (```) or its language tag. Keep the contents unchanged, including indentation
- Do not include surrounding explanation such as "Run the following"
- Strip a leading prompt symbol such as `$ ` or `% ` (pasted, it breaks the command)
- Even if the command was presented in the conversation with a `! ` prefix, drop the `!` when it is meant to be pasted into a terminal
- Keep drafts in whatever markup the destination interprets (a PR description written in Markdown stays Markdown)

## 2. Write to a temporary file

Use the **Write tool** to write exactly the content to copy into a temporary file (the scratchpad, for example).

Do not use a heredoc (`cat <<EOF | pbcopy`) or `echo`: content containing `$`, backticks, `\`, or a line that is just `EOF` gets interpreted by the shell and corrupted. The Write tool writes it without changing a single byte.

Trailing newline:
- **One-line command**: do not add a trailing newline. Otherwise it runs the moment it is pasted into a terminal, leaving no chance to review or edit it
- **Multi-line text or code**: keep the original content as it is

## 3. Copy to the clipboard and verify

```bash
bash <this skill's directory>/scripts/copy.sh <path to the temporary file>
```

The script runs pbcopy with UTF-8 specified (without it, Japanese text gets garbled in some environments), then reads the clipboard back with `pbpaste` and checks that it matches the temporary file byte for byte. If it fails, pass the printed error on to the user as-is. If pbcopy is missing (non-macOS), the script says so and exits.

## 4. Report

Keep the report short, and include the following so the user can see at a glance what was copied.

- What was copied (e.g. "the PR description draft", "the second `kubectl` command")
- The number of lines
- The first few lines (omit the rest if long; do not repeat the whole text)
- If there were several candidates and you chose by guess, mention the others in a word (e.g. "Let me know if you wanted a different command")
