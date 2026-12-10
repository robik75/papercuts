# papercuts

An agent skill for recording papercuts: concrete, avoidable workflow friction that is likely to recur. Only friction that recurs, or that is marked high severity, comes up for review, where you fix the source, dismiss it, or add a standing rule to your own agent instructions; other records seen once expire on their own.

## Prerequisites

- Python 3.10 or later. The CLI uses only the standard library.
- Linux or macOS: the CLI locks the store with `fcntl.flock`.

## Install

The repository root is the skill directory. Link it, or copy it, to where your agent looks for skills. Run the commands below once, from the checkout root; if the destination already exists, remove it first, because `ln -s` would otherwise create the link inside it.

Claude Code:

```sh
mkdir -p ~/.claude/skills
ln -s "$PWD" ~/.claude/skills/papercuts
```

Codex:

```sh
mkdir -p ~/.agents/skills
ln -s "$PWD" ~/.agents/skills/papercuts
```

No papercut records load at session start: there is no hook, startup command or generated context file. The agent sees the skill's name and description and reads `SKILL.md` when the skill applies. Standing rules that come out of a review live in your own instruction files, such as `AGENTS.md` or `CLAUDE.md`, which you edit.

## Store

Records live in one store per user, outside the skill directory: `~/.agents/papercuts` by default, or the directory named by `PAPERCUTS_HOME`. The CLI creates it on first use. The skill does not version the store; put it under git yourself if you want history.

Each record is a Markdown file in `open/` or `closed/`, named `<id>-<slug>.md`. Its header, between `---` lines, is a JSON object, which YAML readers also accept. The header holds the id, title, severity, status, creation time and every sighting (`seen`); a closed record adds the closing time, outcome, note and, for an instruction, the instruction file it went to. The body is Markdown with `## Observation`, `## Cost`, `## Evidence`, optional `## Likely remedy` and `## Occurrences` sections. `recur` appends its note at the end of the file, so keep `## Occurrences` last if you edit a record by hand. The observation, cost, evidence, remedy and close note are stored exactly as given.

A record is due when it has been seen at least twice or its severity is `high`. Every command first closes, with outcome `expired`, each open record that was seen once, is not `high`, and whose only sighting is 30 days old or older. `PAPERCUTS_EXPIRE_DAYS` overrides the 30 days.

A close writes the closed copy before it removes the open one. If it is interrupted in between, the next command removes the leftover open copy. If the two copies differ, both stay, and every command warns about them until you remove one.

## Commands

```sh
scripts/papercuts.py add --title T --observation O --cost C --evidence E [--remedy R] [--severity low|medium|high]
scripts/papercuts.py recur ID [--note N]
scripts/papercuts.py list [--all | --closed] [--match TEXT]
scripts/papercuts.py show ID
scripts/papercuts.py close ID --outcome fixed|dismissed|instruction --note N [--target FILE]
```

`scripts/papercuts.py --help` and `<command> --help` describe each one. `list --match` searches each record's title and body, ignoring case. Bad input and malformed records give a one-line error with exit code 2; commands that read several records skip a record file they cannot read or parse with a warning that names it, and a command aimed at that record by id fails with the same message.

## Tests

```sh
python3 -m unittest discover -s tests -q
```

## License

MIT; see `LICENSE`.
