# skill-crib

Serve a skill library you own, so that a skill costs context only when one is
actually asked for. `serve` reads the library without writing into it, and
`build` imports declared sources into their destinations; an agent asks for a
skill by name or by search.

Version `0.2.0` is available from PyPI. Run it with `uvx skill-crib ...`,
install it as a tool with `uv tool install skill-crib`, or add it as a Python
dependency with `uv add skill-crib` / `pip install skill-crib`. The tool provides
`build` to import declared sources, `check` to look for upstream drift, `index`
to build a search index, `serve` to expose the library through MCP, `eval` to
measure search quality, `doctor` to inspect local state, and `install` to
register a library with a client. The behavior of these commands is specified in
`docs/contracts.md`.

## Building a library from declared sources

```
skill-crib build --library <library> --sources <sources.json> [--no-review] [--keep]
skill-crib build --library <library> --sources <sources.json> --dry-run
skill-crib build --library <library> --sources <sources.json> --approve <manifest-id> [--by <label>]
```

The review workflow is `build --dry-run`, then `build --approve <manifest-id>`
with an optional `--by <label>`, then `build`. The dry run fetches the pinned
revision, writes its review material and live manifest under the tool's state
root, and reports the manifest id without changing the library or ownership
lock. Approval records the label (or `local`) in that manifest. A later plain
`build` applies the approved bytes. Use `--no-review` to apply the live manifest
without approval (fetching and importing directly when no live manifest exists
yet); use `--keep` to retain review material after a successful import. `build`
does not rebuild the search index: run `skill-crib index` after changing the
library.

Both `build` and `check` run Git with an isolated configuration: system and
global `gitconfig` files are ignored and `credential.helper` is not inherited.
Public `https://` repositories work directly; private repositories
require SSH (`ssh://` or `git@host:path`) with the host already present in
`~/.ssh/known_hosts` and a non-interactive key or agent (`ssh -oBatchMode=yes`).

## Checking declared sources for drift

```
skill-crib check --library <library> --sources <sources.json>
```

`check` only reads the library, state, and declared remote revisions. It reports
`up-to-date`, `drift`, `not-imported`, `refused-policy`, `remote-error`, or
`local-state-error` for each source. With no refusal or failure it exits 0 when
everything is up to date and 3 when drift or a missing import is found; drift is
a finding, not an error.

The shared exit codes are 0 for success, 1 for invalid input, 2 for a policy
refusal, 3 for drift found by `check`, 4 for a remote or host failure, 5 for
unusable local state, 6 for partial success across sources, 7 for an internal
error, and 130 for interruption. `docs/contracts.md` defines their precedence.

## Building a search index

```
skill-crib index --library <library> [--lexicon <tag-or-json-path>] [--allow-unavailable]
```

The index stores search terms from skill names, descriptions, aliases, and
bodies in the tool's local state. Rebuild it after changing skills, aliases,
or language packs.
Repeat `--lexicon` to select language packs by tag or JSON file path. Use the
same selections for `index`, `serve`, and `eval` so they agree on index freshness.
By default, unavailable skills or other discovery errors stop index publication.
`--allow-unavailable` lets the build proceed and reports the omissions.

## Running the server

```
skill-crib serve --library <library> [--expose-skill-root] [--lexicon <tag-or-json-path>]
```

The PyPI distribution is the default way to run the server. The direct command
is:

```
uvx skill-crib==0.2.0 serve --library <absolute path to the library>
```

The client starts the server from a working directory of its own choosing, so
the library path must be absolute. Client configurations run the same command,
split into the shape each client expects.

**OpenCode.** Add this to OpenCode's configuration (`mcp` is OpenCode's own
shape; `command` is one array, program first):

```json
{
  "mcp": {
    "skills": {
      "type": "local",
      "command": [
        "uvx", "skill-crib==0.2.0",
        "serve", "--library", "<absolute path to the library>"
      ],
      "enabled": true
    }
  }
}
```

**Clients that use the `mcpServers` shape** (for example Claude Code and Claude
Desktop) take the same command split into `command` and `args`:

```json
{
  "mcpServers": {
    "skills": {
      "command": "uvx",
      "args": [
        "skill-crib==0.2.0",
        "serve", "--library", "<absolute path to the library>"
      ]
    }
  }
}
```

**Codex.** Add this to your Codex `config.toml` (usually
`~/.codex/config.toml`). Keep each path in a single argument, including when it
contains spaces. [Codex MCP configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

```toml
[mcp_servers.skill_crib]
command = "uvx"
args = [
  "skill-crib==0.2.0", "serve", "--library",
  "/absolute/path/to/skill library",
]
startup_timeout_sec = 30
```

You can register the same server from the command line with the default startup
timeout.

```sh
codex mcp add skill_crib -- uvx skill-crib==0.2.0 serve --library "/absolute/path/to/skill library"
```

On Windows, use absolute paths such as `C:/path with spaces/skill library`.
Check the registration with `codex mcp get skill_crib`. For launch failures,
check that Codex can find `uvx`, that the library path is accessible, and look
for the server's stderr diagnostics in the Codex log.

`<library>` is a directory whose subdirectories hold a `SKILL.md` each. The
server speaks MCP over standard input and output, offers three tools
(`search_skills`, `read_skill`, `read_skill_resource`), and ends when its
standard input closes. It reads the library and never writes into it, uses no
network, and serves a trusted local tree. Search uses names, descriptions,
aliases, and body content from current index entries. With a missing index or
stale entries, search falls back to live names and descriptions for affected
skills. The server reports unavailable skills and a missing index on standard
error at startup. It reports staleness on the first search that detects it.

The start-up lines the server writes to standard error appear in the client's
MCP or server log. For example, if a skill is unavailable and the library has
yet to be indexed, the log includes these lines.

```
skill-crib: unavailable: <skill id>: <error code>: <message>
skill-crib: search: there is no index; search matches skill names and descriptions only
```

The server's MCP bootstrap describes the order of use. Call `search_skills`
for a relevant skill, `read_skill` for its instructions, and
`read_skill_resource` for any files needed from its resource list. Native
Codex `$skill` invocation uses Codex's own skill discovery.

To get absolute skill paths for scripts, append `--expose-skill-root` to the
server arguments. Successful `read_skill` results then include `skill_root`,
the absolute path of the skill directory on the server's machine. The client
resolves a script's relative path from that directory and runs it separately
under its own sandbox and approval rules. The flag is off by default.

### Trying a local build

For local development, build a wheel from the repository root:

```
uv build --wheel
```

The wheel lands in `dist/` and is named `skill_crib-<version>-py3-none-any.whl`.
Run it with the wheel path as an absolute path:

```
uvx --from "<absolute path to the built wheel>" skill-crib serve --library "<absolute path to the library>"
```

In the client configurations above, replace the `skill-crib==0.2.0` argument
with the three arguments `--from`, `<absolute path to the built wheel>`,
`skill-crib`.

Exit codes: 0 when standard input closes, 1 for a bad argument, 4 when the
client stops reading the server's output, 7 for a defect in the tool, 130 when
interrupted.

## Embedding in Python

Add the package to a Python project with `uv add skill-crib` or install it with
`pip install skill-crib`. `skill_crib.embed` exposes the same three read-only
tools to a host process without MCP, subprocesses, or writes to the library. In
its default `index_mode="memory"` it builds the search records in memory and
does not use the tool's local state registry.

```python
from skill_crib.embed import SkillLibrary

library = SkillLibrary("/absolute/path/to/skill library", immutable=True)
for tool in library.tool_specs():
    print(tool.name, tool.input_schema)

found = library.call_tool("search_skills", {"query": "release checklist"})
if not found.is_error:
    print(found.payload["skills"])
```

Pass `immutable=False` to follow live edits in the library, or
`index_mode="state"` with an explicit `state_root` to use a persisted index.
`refresh()` drops the in-memory caches. The embedding facade contract is in
`docs/contracts.md`.

## Evaluating search

```
skill-crib eval --library <library> --queries <file> [--no-index] [--lexicon <tag-or-json-path>]
```

The JSON file contains evaluation cases with queries and expected skill IDs.
The command reports recall, false answers, and mean rank. By default, `eval`
requires a usable index and exits with code 5 if it is missing, unusable, or
entirely stale. Pass `--no-index` to evaluate live name and description search.
The file format is defined in the [evaluation cases schema](contracts/eval-queries.schema.json).

## Checking local state

```
skill-crib doctor [--library <library>] [--lexicon <tag-or-json-path>]... [--prune]
```

With `--library`, doctor checks skill discovery, index freshness, language
packs and local state. Without it, doctor checks registered libraries and
reports orphaned or unregistered state. The default is read-only. Add
`--prune` to remove eligible residue under the state root, such as abandoned
fetches and completed journals. Doctor keeps active transactions and their
recovery material. An unresolved state problem exits 5.

## Registering a library with an MCP client

```
skill-crib install --client <claude-code|codex|opencode> --library <library>
    [--name <server-name>] [--config <file>] [--from <wheel-or-spec>]
    [--expose-skill-root] [--lexicon <tag-or-json-path>]... [--dry-run]
```

Install registers one server entry with `uvx`. Use `--from skill-crib==0.2.0`
to pin that published version, or `--from <path to a locally built wheel>` for
local development. Set `--name` to a distinct value for each additional library.
The command discovers the client's user config,
which `--config` can override, and backs up existing bytes to
`<file>.skill-crib.bak`. Add `--dry-run` to preview the entry without writing.
Use the same `--lexicon` selections as when building the index. The optional
`--expose-skill-root` flag lets clients resolve script paths from the skill's
absolute directory.

## Licence

MIT. The state this tool generates — the lock, the index, the aliases — is
yours. An assembled library holds other people's work under their own licences,
and this tool relicenses nothing.
