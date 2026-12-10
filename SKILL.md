---
name: papercuts
description: Use when you hit concrete, avoidable workflow friction that is likely to recur (a failed or repeated operation, an avoidable rerun, a wrong mode or resource, a blocked handoff, lost state, or wasted time or context), when the user asks to record one, or when the user asks to review recorded papercuts.
---

# Papercuts

A papercut is concrete, avoidable workflow friction that is likely to recur. Records let the user fix the source later or, when no source fix fits, add a standing instruction to their agent instructions. Only friction that recurs, or that is marked high severity, asks for the user's attention; other records seen once expire on their own.

The CLI is scripts/papercuts.py in this skill's directory; --help lists commands and flags. Change records only through it.

## Capture

Capture friction you hit yourself, or when the user asks. Preferences, hypothetical risks and one-off confusion are not papercuts. First run list --all --match <keyword>: if an open record already covers the friction, run recur <id> with a short note instead of adding a new record. A new record states what happened, what it cost, the evidence (command, error, path) and, if known, the likely remedy. Capturing never authorizes implementing the remedy.

## Review

list shows the records that are due: seen at least twice, or marked high severity. A record seen once that is not marked high expires after 30 days unless it recurs.

Close a record only on the user's instruction naming it and the outcome:
- fixed: the source was fixed.
- dismissed: not worth acting on.
- instruction: the user wants a standing rule. Add the approved text to the instruction file the user names, such as their global AGENTS.md or CLAUDE.md, then close the record with --target <file> and the text as the note.

Present candidates as title, times seen, cost and proposed outcome; for an instruction, the exact text.
