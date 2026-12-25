# Contracts: the rules a schema cannot carry

Each file in `contracts/` is a JSON Schema with examples. A schema states what
it can: shapes, types, closed sets, and the conditions between fields of one
document. This file states the rules about the contracts that no schema can
carry, because they concern the contracts themselves, or the running server,
or a comparison between two documents. Tasks that add contracts extend this
file with their own sections.

## The MCP surface

Contract: `contracts/mcp-tools.schema.json`.

**The three tools are the whole surface.** The server exposes `search_skills`,
`read_skill` and `read_skill_resource`, and nothing else. Every client, and
Stage 1, depends on their names, arguments, result fields and error codes.

**Adding a tool is a breaking change to this contract, not a feature.** The
`tool` field of an exchange is a closed set of three names. A schema cannot
say that growing that set is a breaking change; this file does. A fourth tool
needs a decision to break the contract, made in the open, not an edit that
slips in beside other work.

**Argument schemas describe what a caller may send, not what the server will
accept.** A `relative_path` such as `../../etc/passwd` is a well-formed
request whose answer is an error. If the schema refused the request, the error
exchange for it could never be a valid example. Grammar belongs in results,
where the server is the author.

**Messages never carry an absolute path.** An error is `{code, message}`, and
the message must not contain an absolute path. `skill_root` in a `read_skill`
result is the only field in the whole surface that may carry one, and it is
present only when the server was started with the opt-in flag that exposes
absolute paths. A schema cannot reliably detect a path inside prose and does
not try. Stage 1 tests the rule against the server's real messages.

**A tool that cannot answer still answers.** Each tool's own error codes are
closed and cover only what its caller did or asked for. Two failures belong to
no tool and can meet any call, so they are defined once, as `server_error_code`
in `contracts/mcp-tools.schema.json`, and every tool's error accepts them by
reference:

- `library_unavailable` covers a missing, non-directory or unreadable library
  root, an unusable library identity, or a refusal by the library registry.
  In `search_skills` it also covers an unusable index or an invalid language
  pack. A missing index enables search by name and description. An index
  refusal names `skill-crib index`. Messages omit paths.
- `internal_error`: a defect in the server, an exception no listed code
  anticipated, caught at the boundary of the call (the exit 7 category). The
  message says what failed, enough to file an issue, and carries no absolute
  path, so it carries no stack trace.

Both codes use the closed `{code, message}` shape of every tool error.

A tool error is an answer, not a crash. The server keeps running after either
code and handles the next call as if this one had not happened. Neither is a
single skill failing: a skill whose `SKILL.md` cannot be parsed is listed in
`unavailable_skill_ids` of a successful `search_skills` result, which is not an
error, and is answered `unreadable_skill` by `read_skill` and
`read_skill_resource`. That covers every reason a skill cannot be served: the
failures of "The library" (encoding, size, front matter, a blank name or
description) and a collision of identifiers, whose message names every colliding
directory relative to the library root, and an id at or below a directory that
could not be listed ("The library", Finding skills); a file that cannot be read
is `unreadable_resource`. The
two server codes cover these failures of the library, search state or server. A
request whose arguments do not fit the argument schemas (a missing `query`, a
field of the wrong type, an unknown field) is not an exchange of this
contract: it is answered before a tool runs, by the transport, and this
contract describes only well-formed requests. The answer depends on the
protocol version: from `2025-11-25` on it is a tool execution error
(`isError: true`, with the code `invalid_parameters`, which no tool's closed set
contains: it is `transport_error_code` in `contracts/mcp-tools.schema.json`, and
no exchange carries it), and before that the MCP protocol's own invalid-parameters error,
`-32602` ("The stdio transport", Invalid parameters and argument errors). An
unknown tool is `-32602` in every version. `serve` starts when the library is
unusable and answers `library_unavailable` on each call that finds it so
("The library", Start-up). It also starts when the index or a language pack
is invalid. Only search depends on those files. See "Search, index and
language packs".

**When more than one error applies, the tool answers the first in one fixed
order per tool.** The principle: an error is checked before any error whose
check needs what it establishes; where two checks are independent, the order of
the list decides, and the order is the rule. So the steps are, for every tool:
(1) errors decidable from the arguments alone, before the library is touched,
in the order the arguments are listed in that tool's argument schema;
(2) `library_unavailable`; (3) `unknown_skill`, then `unreadable_skill`;
(4) for `read_skill_resource` the checks of the resource, in the order below;
(5) `unknown_section` last, because it needs the content that the steps before
it establish. `internal_error` is not a check: it is whatever escapes, at any
point, including during step 1, and it is listed last only for completeness.
The orders, one per tool, each naming every code of the tool and the two shared
codes exactly once:

*`search_skills`*

1. `limit_out_of_range` (from the arguments alone)
2. `library_unavailable`
3. `internal_error`

*`read_skill`*

1. `outline_with_section` (from the arguments alone)
2. `library_unavailable`
3. `unknown_skill`
4. `unreadable_skill`
5. `unknown_section`
6. `internal_error`

*`read_skill_resource`*

1. `outline_with_section` (from the arguments alone)
2. `library_unavailable`
3. `unknown_skill`
4. `unreadable_skill`
5. `resource_outside_skill`
6. `unknown_resource`
7. `resource_not_a_file`
8. `unreadable_resource`
9. `resource_not_markdown`
10. `unknown_section`
11. `internal_error`

A call with `mode` outline, a `section` and a `relative_path` that escapes the
skill is therefore answered `outline_with_section`. The schema cannot say the
order; Stage 1 tests it, and the contract test that parses these lists makes a
new code impossible to add without placing it.

`unknown_section` also answers a heading carried by more than one section; it
is not a separate check and keeps its place in each order.

**Three fields exist so that a failure cannot be silent.**

- `unavailable_skill_ids` in a `search_skills` result lists the skills whose
  `SKILL.md` could not be parsed. It is required even when empty. Without it, a
  skill that dropped out of the catalog is indistinguishable from a skill that
  was never there.
- `unavailable_paths` in a `read_skill` result lists the paths inside the skill
  that exist but could not be read, and a directory that could not be listed
  (it stands for what it may hold; "Search, outline and resources", Listing).
  Without it, an unreadable file looks like a missing one. It is always
  present, possibly empty.
- `hidden_test_files` in a `read_skill` result counts the test files left out
  of the `resources` listing. It is present whenever `resources` is, even when
  0, because 0 is information and absence would be ambiguous. Without it, a
  caller cannot tell that the listing is not the whole directory. It and
  `resources` are absent together when the call named a `section`.

**What the schema does not check.** These hold for the server and are tested
in Stage 1: a result's `id` is the id that was asked for; a `search_skills`
result has no more skills than the `limit`; a message carries no absolute
path; whether a resource is Markdown is the server's judgment, so the schema
only requires that a `resource_not_markdown` error was raised for a call that
asked for an outline or a section.

### Search, outline and resources

Contract: `contracts/mcp-tools.schema.json`. Stage 1 rules where the sections
above are silent, and the amendments the owner approved on 2026-10-19. The
rules for reading a `SKILL.md`, finding skills and reporting at start are in
"The library".

**Stage 1 search.** Stage 1 searches names and descriptions and reports its
mode once on the error stream at start. Stage 2 activates the index and
language packs under "Search, index and language packs".

- A *term* is a maximal run of characters, in the NFC form of a text, each of
  which is `\w` (Unicode) or of Unicode general category M (Mn, Mc, Me), with
  each run then case-folded with `str.casefold()`. Runs are taken before
  folding, so folding never splits a term. `_` separates terms and is part of
  none. Terms follow the Unicode tables of the running Python.
- A skill *matches* when at least one term of the query is among the terms of
  its name or its description.
- The *score* is 2 for each distinct query term found in the name, plus 1 for
  each distinct query term found only in the description.
- The *order* is score descending, then `id` in code-point order. The result
  holds at most `limit` skills. `unavailable_skill_ids` is in code-point order
  whatever the query.
- There is no stemming, no stopword list and no language handling. A query with
  no terms matches no skill.

**Headings and sections.** The rules apply to the body of a skill and to the
text of a Markdown resource alike. A *line break* is LF, CRLF or a lone CR.

- A *heading* is a line that starts with one to six `#`, then a space, then
  text, and is outside a fenced block. The heading's *level* is its number of
  `#`; its *text* is the rest of the line without surrounding spaces.
- A *fence* is opened by a run of three or more backticks, or of three or more
  tildes, indented by up to three spaces. It is closed only by a run of the
  same character at least as long, with nothing after it but spaces or tabs.
  An unclosed fence
  runs to the end of the text.
- A *section* is a heading line and every line after it, up to but not
  including the next heading of the same or a higher level (the same number of
  `#` or fewer), or up to the end of the text. Nested headings belong to the
  section. Its text runs from the heading line's first byte to the end of its
  last line, without that last line's line break. Every line break inside is
  kept as it is on disk.
- The *outline* is a header line, then one line per heading, joined by LF. The
  header line is `N sections, B B of body. Read one with section="<heading
  text>" instead of the whole text; a size below counts a heading's nested
  sections with it.` with `N` the number of headings and `B` the UTF-8 size of
  the text, written exactly so (`<heading text>` is literal, and there is no
  singular form). Each heading's line is `<heading line> [S B]`, with the
  heading line as on disk without its line break and `S` the UTF-8 size of that
  heading's section.
- A `section` argument *matches* a heading when the two are equal after
  case-folding, with the heading's text on one side and a reading of the
  argument on the other. The readings are tried in this order, and a reading
  is tried only when every earlier one matched no heading:
  1. the argument minus a trailing ` [S B]` (one space, then the size), then
     without surrounding spaces, without one leading run of `#`, and without
     surrounding spaces again, so that an outline line reads its own section;
  2. the same, without removing the price, so that a heading that itself ends
     in ` [12 B]` is read by its own text;
  3. the argument without surrounding spaces only, so that `#hashtag` reads
     the heading `# #hashtag`.

  No match is `unknown_section`. A match of more than one heading, at the first
  reading that matches any, is also `unknown_section`: the message says which
  of the two it is, and for several headings how many carry the text.

**`auto`, and Markdown.** The `auto` threshold is 4096 bytes of body (UTF-8).
Over it, `read_skill` in mode `auto` returns the line `Over 4096 B of body, so
this is the outline; pass mode="full" for the whole text.` (one line, the
backticks not part of it), then LF, then the outline, provided that framed
outline is strictly smaller than the body in UTF-8 bytes; otherwise the body is
returned in full. A body over it with no heading is returned in full, as in mode
`full`. At or under it the body is returned in full. A *Markdown* file is a
file whose name ends in `.md` or `.markdown`, case-insensitively.

**The servable tree.** A path inside a skill is a resource, and may be read,
only when it is inside the servable tree. The tree is the skill's directory
without:

- any path that passes through a dotted component (a component whose name
  starts with `.`), such as `.env` or `.git/config`;
- the skill's own `SKILL.md` (the entry of that name directly in the skill's
  directory as the listing returns it, exactly named `SKILL.md`, and the file a
  link there resolves to; on a file system that does not tell case apart, the
  same file under another spelling of the name is that file): it is read with
  `read_skill`, so `read_skill_resource` answers `resource_outside_skill` for it;
- an inner skill directory and everything below it (a directory below the
  skill's directory that holds a `SKILL.md`, as "The library", Finding skills,
  defines it, whether or not that inner skill is available): they are the inner
  skill's, not the outer skill's. *That they cannot be read through the outer
  skill is settled: the owner confirmed it on 2026-10-20 ("2а"), on top of
  the answer to Q12, which is that they are not listed.*
  They are read through the inner skill's id;
- any path with a name no result can carry. That is a component the grammar of
  `resource_relative_path` refuses, or one holding a code point of category Cs
  (Unicode general category Surrogate, U+D800 to U+DFFF; a lone surrogate is
  not a Unicode scalar value, and can come from an undecodable file name).

Dotted components are judged on the path as resolved, relative to the skill's
directory, so `.` and `..` components are not dotted ones once resolved.

**Listing.** `read_skill` without a `section` lists the skill's files other
than `SKILL.md` in `resources`. The listing is of the servable tree only: no
listed path is one that phase 1 of reading, below, would refuse.

- Test files are left out of `resources` and counted in `hidden_test_files`.
  A *test file* is a file of the servable tree whose case-folded name is
  `conftest.py`, matches `test_*.py` or `*_test.py`, or which has a directory
  named `tests` (case-folded) anywhere between the skill's directory and it.
  A test file stays readable at its exact path.
- The listing never descends through a directory symlink or a junction, and
  does not read file contents. A file that is a link is listed only when it
  resolves inside the servable tree.
- `unavailable_paths` lists, relatively and in code-point order, every file the
  listing found but could not `stat` or open. It never drops such a file
  silently. A directory the listing could not list is listed there itself, as
  a path of `resource_relative_path` grammar, and stands for everything it may
  hold; its subtree is neither listed nor counted. A file that is over the size
  limit or not UTF-8 is listed in `resources`, and reading it is
  `unreadable_resource` (below).
- A name no result can carry is never listed, never counted and never served,
  and is always reported on the error stream ("The library", Start-up): it
  cannot be carried in `unavailable_paths` either, because the grammar forbids
  it there. When it names a directory, the directory and everything below it
  are left out and the report is made once, for the directory. A path a
  dotted component or an inner skill leaves out of the tree is not reported:
  it was never a resource.

**Reading a resource, in two phases.** Containment is by resolution, and the
phases are kept apart.

- *Phase 1, containment.* A `relative_path` is outside the servable tree, with
  no file-system call, when it is absolute (it starts with `/` or `\`, or has a
  drive or UNC prefix, on every platform), or holds a backslash, a control
  character (C0 or DEL) or a code point of category Cs, or, on Windows, holds a
  colon (it would name an alternate data stream, as in `ok.md::$DATA`).
  Otherwise it is joined
  to the skill's directory and resolved with `os.path.realpath(…,
  strict=False)`. Resolution may need metadata of path components, including
  the target of a link that points outside the skill: on POSIX `lstat` and
  `readlink`, on Windows a handle opened for attributes only. Outside the
  skill's directory, metadata is all phase 1 may touch: it never opens a file
  for reading, never lists a directory and never follows a `stat` onto
  content. Inside the skill's directory, phase 1 may also list a directory on
  the resolved path, to decide whether the path passes through an inner skill
  directory by that directory's listed entry: the one definition of "holds a
  `SKILL.md`" of "The library", Finding skills, which the listing and
  discovery use too. A directory that can be entered but not listed holds no
  visible `SKILL.md`. If the
  resolved path is not inside the resolved skill directory, or is inside it
  but outside the servable tree, the answer is `resource_outside_skill` and
  nothing else is examined. A `..` that resolves inside the tree is therefore
  served: `sub/../reference.md` is `reference.md`.
  Resolution of `..` following a link follows the host platform's
  `os.path.realpath` semantics. Containment is checked on the resolved path.
- *Phase 2, the resolved path inside the tree*, in the order of the contract:
  `unknown_resource` when nothing exists there; `resource_not_a_file` when it
  is not a regular file; `unreadable_resource` when it cannot be opened or
  read, **or is over the size limit of "The library" (Size), or is not valid
  UTF-8** — the message says which. Only phase 2 opens or reads a file, and
  only inside the skill.

## The stdio transport

Contracts: `contracts/mcp-tools.schema.json` and
`contracts/mcp-input-schemas.json`. This section is new; its one amendment to
"The MCP surface" is the answer to an argument that fails its schema (below,
"Argument errors"). It states the wire rules that "The MCP surface" leaves to
the transport. The protocol is our own, on the standard library.

The server is **dual-era**, as the MCP specification of 2026-07-28 defines the
word ("Versioning and Compatibility", Terminology): "**Modern**: protocol
versions that convey version, identity, and capabilities as per-request
metadata (revision `2026-07-28` and later). **Legacy**: protocol versions that
establish a session with an `initialize` handshake (`2025-11-25` and
earlier). **Dual-era**: an implementation that supports both modern and legacy
versions." Where this section quotes "the 2026 specification", the pages are
under `https://modelcontextprotocol.io/specification/2026-07-28/`; where it
quotes a legacy revision, the revision is named.

### Framing

Newline-delimited JSON-RPC 2.0, UTF-8, LF, one message per line, on stdin and
stdout. Nothing else is ever written to stdout.

- 2026 specification, stdio: "Messages are delimited by newlines, and **MUST
  NOT** contain embedded newlines." and "The server **MUST NOT** write anything
  to its `stdout` that is not a valid MCP message." The server writes no
  JSON-RPC request to stdout ("The server **MUST NOT** write JSON-RPC
  *requests* to `stdout`").
- Logging goes to stderr, which the specification allows ("The server **MAY**
  write UTF-8 strings to `stderr` for any logging purposes"), and never names
  an absolute path.

### Eras and versions

| Version | Era | Selected by | `structuredContent` | An argument that fails its schema |
|---|---|---|---|---|
| `2026-07-28` | modern | `io.modelcontextprotocol/protocolVersion` in the request's `_meta` | yes | tool error |
| `2025-11-25` | legacy | `initialize` | yes | tool error |
| `2025-06-18` | legacy | `initialize` | yes | `-32602` |
| `2025-03-26` | legacy | `initialize` | no | `-32602` |
| `2024-11-05` | legacy | `initialize` | no | `-32602` |

The supported set is these five. The newest is `2026-07-28`; the newest legacy
version is `2025-11-25`.

**One process serves both eras.** 2026 specification, "Backward Compatibility
with Initialization-Based Versions": "A dual-era server **MAY** serve both eras
concurrently on the same endpoint or process." This server does. The era is
decided by each message, as the next section says, and the only state a process
keeps is the legacy version an `initialize` negotiated.

### Telling the era of a message

2026 specification: "A dual-era **server** selects its behavior from how the
client opens: A request carrying modern per-request `_meta` is served
statelessly according to this revision. An `initialize` request selects legacy
semantics, scoped to the stdio process (stdio) or the session (HTTP), as
specified by the negotiated legacy protocol version." Applied to a request:

1. The method is `initialize`: the legacy handshake, whatever `_meta` says.
2. `params` is an object whose `_meta` is an object holding the key
   `io.modelcontextprotocol/protocolVersion`: **modern**. It is served
   statelessly, whether or not an `initialize` came before it. 2026
   specification, Statelessness: "Servers **MUST NOT** rely on prior requests
   over the same connection to establish context (e.g., capabilities, protocol
   version, client identity). Every request supplies this metadata in its
   `_meta` field."
3. Anything else is **unmarked**. An unmarked request is served under the
   legacy version an earlier `initialize` negotiated, and is refused if none did
   (next sections).

### Modern requests

A modern request carries, in `_meta`, the three per-request fields. 2026
specification, `_meta`: `io.modelcontextprotocol/protocolVersion` (`string`,
required), `io.modelcontextprotocol/clientCapabilities` (`ClientCapabilities`,
required) and `io.modelcontextprotocol/clientInfo` (optional). "A request
missing any required field is malformed; the server **MUST** reject it with
JSON-RPC error code `-32602` (Invalid params)."

A modern request is checked in this order, and the first failure answers it:

1. `io.modelcontextprotocol/protocolVersion` is not a string: `-32602`.
2. The version is not one the server serves per request (only `2026-07-28`; a
   legacy version is selected by `initialize`, never by `_meta`):
   `UnsupportedProtocolVersionError`. 2026 specification, Versioning: "it
   **MUST** respond with an `UnsupportedProtocolVersionError` listing the
   versions it does support", code `-32022`, message `Unsupported protocol
   version`, and `data` holding `supported` (the versions the server serves per
   request: `["2026-07-28"]`) and `requested` (the string the client sent).
3. `io.modelcontextprotocol/clientCapabilities` is absent or is not an object:
   `-32602`.
4. The method is not `server/discover`, `subscriptions/listen`, `tools/list` or
   `tools/call`: `-32601`. That includes `ping`: the 2026 changelog, Major
   changes, item 5, says "Remove `ping`, `logging/setLevel`, and
   `notifications/roots/list_changed`." A modern `ping` is `-32601`. (The legacy
   `ping` stays; see "Methods".)

Every modern result carries `resultType`. 2026 specification, Messages: "The
`result` **MUST** include a `resultType` field", and `"complete"` "indicates the
request completed successfully". Every modern result also carries, in its
`_meta`, `io.modelcontextprotocol/serverInfo` (the specification: servers
"**SHOULD** include the following `io.modelcontextprotocol/*` field in every
result's `_meta`").

### Subscriptions

The 2026 specification has a message pattern this server answers although it has
nothing to notify: Subscribe and Notify. Its stdio page lists, among the
messages the server writes, "*Notifications* delivered for an active
`subscriptions/listen` request", and the Patterns overview says "To receive
change notifications (list changes, resource updates), the client sends a
`subscriptions/listen` request". This server declares no `listChanged`, no
`resources` and no `prompts`, so it never has a notification to send. A modern
`subscriptions/listen` is therefore answered in two steps, and the subscription
ends at once.

1. **Acknowledge.** Subscriptions, Acknowledgment: "The server **MUST** send
   `notifications/subscriptions/acknowledged` as the first message carrying the
   subscription's ID in `_meta` under `io.modelcontextprotocol/subscriptionId`".
   The server writes the notification
   `{"jsonrpc":"2.0","method":"notifications/subscriptions/acknowledged","params":{"_meta":{"io.modelcontextprotocol/subscriptionId":ID},"notifications":{}}}`,
   with ID the request's `id_bytes`. Its `notifications` is empty, because
   "The `notifications` field in the acknowledgment reflects the subset the
   server agreed to honor. Notification types the server does not support are
   omitted." Every type of the filter (`toolsListChanged`,
   `promptsListChanged`, `resourcesListChanged`, `resourceSubscriptions`) is one
   this server does not honor, so none is echoed. The value of the subscription
   id is "the JSON-RPC ID of the `subscriptions/listen` request".
2. **End it.** Subscriptions, Graceful Closure: "When the server ends a
   subscription on its own initiative ... it **SHOULD** respond to the original
   `subscriptions/listen` request with a completion result before closing the
   stream." The server writes the response
   `{"jsonrpc":"2.0","id":ID,"result":{"resultType":"complete","_meta":{"io.modelcontextprotocol/subscriptionId":ID,"io.modelcontextprotocol/serverInfo":SERVER_INFO}}}`,
   with SERVER_INFO the identity of "What the server declares" (like every modern
   result, "Modern requests"), immediately after the acknowledgment, as the
   specification's example shows.
   The two lines are consecutive; the server never leaves a subscription open,
   and keeps no subscription state ("the server holds no subscription state
   across reconnections").

Both lines are built from fixed bytes and the request's `id_bytes` (the identity
is constant at import time, so it is part of the fixed bytes), so they
cannot fail to encode (they are the same kind of line as step 2 of "Encoding is
total"). The request is checked as every modern request is ("Modern requests"),
and then: a `notifications` member that is present and is not an object is
`-32602`. An unmarked `subscriptions/listen` is `-32602` ("Requests before
`initialize`"), in every state, even in a process that has negotiated a legacy
version.

The other patterns of the 2026 specification need nothing more. "Request and
Response" is every method above. The Multi Round-Trip pattern is the server
asking the client for input with an `InputRequiredResult`; this server needs no
client input for any tool, so it never returns one. `notifications/cancelled`
is a notification, which gets no reply; every call is answered before the next
line is read, so there is nothing in flight to stop.

### What the server declares

The same three facts in both eras: the versions, the capabilities and the
identity.

- **Capabilities** are `{"tools": {}}`. There is no `listChanged`, no
  `subscribe`, and no other capability. 2026 specification, Tools: "Servers that
  support tools **MUST** declare the `tools` capability", and "`listChanged`
  indicates whether the server will emit notifications when the list of available
  tools changes"; this server never does, so the member is absent. A host that
  checks capabilities shows no tools from a server that omits `tools`.
- **Identity** is `{"name": "skill-crib", "version": skill_crib.__version__}`.
- **Instructions** are the exact ASCII text (461 characters, single line):
  `skill-crib serves a read-only library of skills. Before a task a skill might cover, call search_skills with a few words about the task. Read the best match with read_skill: a long skill arrives as an outline when that is smaller than the body, so pass section="<heading>" for one part or mode="full" for all of it. The files that belong to a skill are listed under resources; read one with read_skill_resource. Nothing here writes to the library or runs a file.`
  Returned in `instructions` in both legacy and modern handshakes. Without
  `--scope` or `--instructions-note`, the bytes are exactly those above. With
  active scopes, one suffix `Active scopes: <scope>, ....` is appended; with
  `--instructions-note`, its validated stripped text is appended after that.
  An instructions note is nonempty after stripping, at most 300 characters,
  and contains no Unicode control, format, surrogate, line-separator, or
  paragraph-separator character.
- **Legacy**, `initialize`: the result is `{"protocolVersion": V,
  "capabilities": {"tools": {}}, "serverInfo": {...}, "instructions": "..."}`.
  `V` is decided by "Versions" below.
- **Modern**, `server/discover`: 2026 specification, Discovery: "Servers
  **MUST** implement it", and the result holds `supportedVersions` ("Protocol
  versions the server supports"), `capabilities`, `instructions`, and
  `_meta["io.modelcontextprotocol/serverInfo"]` ("Servers **SHOULD** include this
  field"). The result here is `resultType: "complete"`, `supportedVersions:
  ["2026-07-28"]`, the capabilities above, the instructions above, the identity above in `_meta`,
  `ttlMs: 300000` and `cacheScope: "public"`. The last two are required by the
  2026 specification, Caching: "Servers MUST include caching hints on results
  with `resultType: "complete"` returned by the following operations", and the
  list names `server/discover` and `tools/list`; "Servers **MUST** provide a `ttlMs` value
  that is `>= 0`", and `"public"` means "The response does not contain
  user-specific data". The numbers are this contract's choice; the specification
  fixes none. The specification's `supportedVersions` example for a modern-only
  server is `["2026-07-28"]`, and its `-32022` example lists a legacy version
  too; this server lists only the version it serves per request, so that a
  client which picks from the list never has a request refused for a version it
  was offered. The legacy versions are reached through `initialize`.
  `server/discover` needs the modern `_meta` fields like any other modern
  request.

### Versions

The legacy handshake. 2025-11-25 specification, Lifecycle, Version Negotiation:
"If the server supports the requested protocol version, it **MUST** respond
with the same version. Otherwise, the server **MUST** respond with another
protocol version it supports. This **SHOULD** be the *latest* version supported
by the server."

- `initialize` whose `params.protocolVersion` is one of the four legacy
  versions: the result carries that version, and it becomes the process's
  negotiated legacy version.
- `initialize` with any other version, including `2026-07-28`: the result
  carries `2025-11-25`, the newest legacy version, and that becomes the
  negotiated version. An `initialize` never negotiates a modern version,
  because the handshake is the legacy way of opening ("An `initialize` request
  selects legacy semantics").
- `initialize` with no `params`, or whose `params` is an object with a
  `protocolVersion` that is absent or is not a string: `-32602`. An `initialize`
  whose `params` is not an object is answered by "Invalid Request", rule 3, not
  here: `-32602` for an array, `-32600` for a string, a number, a boolean or
  `null`.
- A second `initialize` in the same process is answered as the first was, and
  replaces the negotiated version.

The client then sends `notifications/initialized`; it gets no reply, and
nothing depends on it having been sent.

### Methods

The methods are `initialize`, `notifications/initialized`, `ping` (legacy
only), `server/discover` and `subscriptions/listen` (modern only), `tools/list`
and `tools/call`.

- Any other request is answered `-32601`.
- A line that is not JSON is answered `-32700`, and the next line is still
  served.
- A request that is not an object is answered `-32600` with `id: null`.
- A notification gets no reply.
- `ping` is answered with `{}` in the legacy era. In the modern era it is
  `-32601`, because the 2026 revision removed it ("Modern requests", item 4).

### Requests before `initialize`

Legacy Lifecycle (2025-11-25): "The client **SHOULD NOT** send requests other
than pings before the server has responded to the `initialize` request." The
stdio page of the 2026 specification, Backward Compatibility, warns of the
other side: "some legacy servers do not validate that a request arrives after
`initialize` and would process an era-ambiguous method (such as `tools/call`)
under legacy semantics. Probing yields a deterministic failure instead."

One rule. An **unmarked** request (no modern `_meta`) of the method
`tools/list` or `tools/call`, received while no `initialize`
has been answered in this process, is answered `-32602`, with the fixed message
"send initialize first, or put the protocol version and the client capabilities
in _meta". It is never served under legacy semantics, and never under modern
ones. An unmarked `ping` is answered (`{}`), as the legacy Lifecycle allows. An
unmarked `server/discover` or `subscriptions/listen` is answered `-32602` in
every state, because each needs the modern fields. Any other method is `-32601`, as everywhere.

### Batches

2025-03-26 specification, Base Protocol, Batching: "MCP implementations **MAY**
support sending JSON-RPC batches, but **MUST** support receiving JSON-RPC
batches." The 2025-06-18 changelog: "Remove support for JSON-RPC **batching**".
The 2025-11-25 stdio page: "Messages are individual JSON-RPC requests,
notifications, or responses." The 2026 stdio page: "Each message is a single
JSON-RPC request, notification, or response."

So batches belong to one version only. The rule:

- A line holding a JSON array is a **batch** only in a process whose
  `initialize` negotiated `2025-03-26`. Each element is handled by the rules for
  a single message. The reply is one JSON array holding the replies, in the order
  of the elements, with no reply for a notification. A batch whose elements all
  get no reply gets no reply. An `initialize` element that passes the Invalid Request rules is
  answered `-32600`, since the handshake cannot be batched (one whose `params`
  is an array is `-32602`, as "Versions" says). Each reply is encoded by the ladder below on
  its own, and the line is the encoded replies joined by commas inside brackets.
- In every other state (no `initialize` yet, any other negotiated version, any
  modern request) a line holding an array is answered with one `-32600` object
  with `id: null`, and the next line is served.
- `[]` is `-32600` with `id: null` in every state, as JSON-RPC 2.0 requires for
  an empty array.

### Invalid Request

A message that does not meet JSON-RPC 2.0's shape is answered `-32600`, with the
message's `id` if it has a usable one ("The request id") and `id: null`
otherwise, except the two cases below that get no reply. A message that is not a
valid Request object is not a well-formed notification either. JSON-RPC 2.0's own
example answers `{"jsonrpc": "2.0", "method": 1, "params": "bar"}` with Invalid
Request and `id: null`. The cases, each its own rule:

1. The object lacks `"jsonrpc": "2.0"` (absent, or any other value).
2. `method` is absent or is not a string.
3. `params` is present and is not an object. The 2026 specification types
   `params` as `{[key: string]: unknown}`. Three answers, by what the message is:
   - a well-formed notification (valid `jsonrpc`, a string `method`, no `id`):
     **no reply**, because "The Server MUST NOT reply to a Notification"
     (JSON-RPC 2.0); it is dropped, and one fixed-phrase line goes to stderr: "a
     notification held parameters that are not an object and was ignored";
   - a request (it has a usable `id`) whose `params` is an array: `-32602`,
     Invalid params, with the id echoed;
   - a request whose `params` is any other non-object (a string, a number, a
     boolean, `null`): `-32600`, as above.

   A request whose `id` is not usable is `-32600` with `id: null` before any of
   this.
4. The object is an inbound response: it has no `method` and has a `result` or
   an `error`. 2026 specification, stdio: "The client **MUST NOT** write
   JSON-RPC *responses*." It is **dropped without a reply**: a response answers
   a request, and this server sends none ("The server **MUST NOT** write
   JSON-RPC *requests* to `stdout`"), so there is nothing to answer, and a reply
   to a response would be a reply to a message that is not a request. One
   fixed-phrase line goes to stderr: "a JSON-RPC response was received and was
   ignored". Its members are not walked, and nothing of them is echoed.
5. The method begins `notifications/` and the message has an `id`.
   2026 specification, Messages: "Notifications **MUST NOT** include an ID."
   `notifications/initialized` with an id is the case that matters; the rule
   covers every notification method.

### Text that is not Unicode text, inbound

Decided by the owner as Q19 (a): a string holding a lone surrogate is not text.
After the checks above, except that rule 2 below is applied as soon as
`method` is known to be a string, before rule 3 of "Invalid Request" (so a
message whose `method` holds a surrogate is never dropped as a notification
whatever its `params`), the server walks every string in the decoded message,
keys included (so the whole of `params`, `_meta` and `arguments`), for a code
point in U+D800-U+DFFF. JSON's `\uD800` escape produces one; raw bytes cannot,
because the line is decoded as strict UTF-8 first, and invalid bytes are
already `-32700`. What such a message gets is decided by where the surrogate is,
in this order:

1. The `id` member is a string that holds one: Invalid Request, `-32600`, with
   `id: null`. JSON-RPC 2.0, Response object: the `id` "MUST be the same as the
   value of the id member in the Request Object. If there was an error in
   detecting the id in the Request object (e.g. Parse error/Invalid Request),
   it MUST be Null." An id that cannot be sent back is such an error.
2. The `method` member holds one, whether or not the message has an `id`:
   `-32600`, with the message's `id` if it has a usable one, and `id: null`
   otherwise (including when it has none). A message whose `method` is not a
   valid string is not a valid Request object, so it is not a notification
   either. JSON-RPC 2.0's own example answers `{"jsonrpc": "2.0", "method": 1,
   "params": "bar"}` with Invalid Request and `id: null`.
3. Anything else holds one (`params`, or any other member), and the message has
   a usable `id`: `-32600` with that `id` echoed. The id is usable, so the
   rule above requires it.
4. Anything else holds one, and the message has no `id`, so it is a well-formed
   notification: no reply. JSON-RPC 2.0: "The Server MUST NOT reply to a
   Notification." The notification is dropped, and one fixed-phrase line goes
   to stderr: "a notification held text that is not Unicode and was ignored".
   That line names no value.

None of these answers carries a surrogate, so each always encodes. The client
never receives a surrogate, in a result, an error or an id. The modern `_meta`
is a string carrier like any other member, and the walk covers it.

### The request id

A request's `id` is *usable* only when it is a string or an integer, and not a
boolean. MCP's request rules say requests "MUST include a string or integer ID"
and, "Unlike base JSON-RPC, the ID MUST NOT be null" (MCP specification, Basic
protocol, Messages, Requests; the 2026 revision repeats both sentences). JSON-RPC
2.0 alone would also allow `null` and numbers with fractional parts, so the
narrowing comes from MCP. "Integer" means what `json.loads` decodes as an
`int`. A number written with a fraction or an exponent (`1.5`, `1.0`, `1e2`)
decodes as a `float` and is not usable.

Any other id is Invalid Request, answered `-32600` with `id: null`, and no
`id_bytes` is created for it. That covers a present `"id": null`, a fractional
number, a boolean, an object, an array, and a string holding a surrogate. The
`id: null` of that answer is the *response* id JSON-RPC requires when the
request id cannot be used; it is not a usable request id. The MCP schema types a
response id as `string | number`, but the 2026 specification itself allows the
exception ("Error responses **MUST** include the same ID as the request they
correspond to (except in error cases where the ID could not be read due a
malformed request)"), and JSON-RPC 2.0 says what stands there: "it MUST be
Null". The server therefore sends `id: null`, and does not omit the member.

The id is encoded once, when the request is received. The bytes of a usable id
are encoded at that moment and kept with the request as `id_bytes`:
`json.dumps(id, ensure_ascii=False).encode("utf-8")`. It cannot fail, because
an id holding a surrogate has already been answered by the inbound rule above.
A message the inbound rules answer with `id: null`, and a notification, has no
`id_bytes`. All of this holds in the modern era unchanged: the 2026 revision
states the same id rule, and a modern request carries its id like any other.

### Encoding is total

One ladder. Every reply is encoded completely before anything is written.

1. **Encode the reply.** One attempt:
   `json.dumps(reply, ensure_ascii=False, separators=(",", ":"),
   allow_nan=False).encode("utf-8")`. Any failure, such as a `TypeError` from a
   value JSON cannot represent or a `ValueError` from `NaN` or an infinity, goes
   to step 2.
2. **Encode a minimal error from the stored id.** The line is fixed ASCII
   bytes with the request's `id_bytes` spliced in:
   `{"jsonrpc":"2.0","id":` + `id_bytes` +
   `,"error":{"code":-32603,"message":"internal error"}}` for any method other
   than `tools/call`. For `tools/call`, it is a `CallToolResult` with `isError:
   true` and the fixed `internal_error` object, with the same splice; the fixed
   bytes differ by the request's version only in carrying `resultType`
   (modern) and `structuredContent` (`2025-06-18` and later); a modern one also
   carries the `_meta` of "Modern requests", whose `serverInfo` is constant at
   import time, so that every modern result carries it. Step 2 never
   re-serialises the failed reply or any part of it. Both of its parts were
   encoded before this point, so it cannot fail, and the answer keeps the
   request's id.
3. **The null-id constant**, written once in code and used only when a reply is
   owed but no `id_bytes` exists:

   ```
   {"jsonrpc":"2.0","id":null,"error":{"code":-32603,"message":"internal error"}}
   ```

   It is ASCII. Notifications are excluded, because they get no reply. So is a
   message the inbound rules already answered with `id: null`, because that
   answer is itself a constant. In practice step 3 is a guard against our own
   defect: a request with a usable id never reaches it.

A partial line is never written.

### Listing the tools

`tools/list` returns exactly the three tools of "The MCP surface", with no
`outputSchema`, in the order `search_skills`, `read_skill`,
`read_skill_resource` (2026 specification: "Servers **SHOULD** return tools in a
deterministic order"). The list is one page: no `nextCursor`. A modern result
also carries `ttlMs: 300000` and `cacheScope: "public"` (Caching, as above:
the list is identical for every caller).

- **Annotations and metadata**: Each tool declares `annotations` holding four
  hints: `readOnlyHint` (`true`), `destructiveHint` (`false`), `idempotentHint` (`true`),
  and `openWorldHint` (`false`), together with `title`: `"Search Skills"` for
  `search_skills`, `"Read Skill"` for `read_skill`, and `"Read Skill Resource"`
  for `read_skill_resource`. Hints are recommendations to the client. No top-level
  `title` is added to any tool.
- **Version gating**: For the oldest protocol version `2024-11-05`, `annotations`
  is omitted entirely from each tool definition in the `tools/list` result, matching
  the upstream 2024-11-05 schema. On all other versions (`2025-03-26`, `2025-06-18`,
  `2025-11-25`, and `2026-07-28`), `annotations` is present completely. The active
  tool argument definitions and their input schemas are not the place for wire
  annotations or metadata; `contracts/mcp-tools.schema.json` defines tool arguments
  and exchange envelopes, not protocol wire metadata. Projection of `tools/list`
  is stateless and does not mutate shared tool definitions. When `serve` has
  active scopes, only the `search_skills` description in each projected response
  receives the suffix ` Active scopes: <scope>, ....`; the shared definitions
  and the unscoped wire format are unchanged. This projection rule applies to
  every protocol version, including `2024-11-05` where annotations are omitted.
- Each `inputSchema` is the argument definition from
  `contracts/mcp-tools.schema.json` made self-contained: every `$ref` is
  replaced recursively, so no `$ref` or `$defs` is left. The three are kept in
  `contracts/mcp-input-schemas.json`, keyed by tool name, and generated by
  `tools/generate_advertised_input_schemas.py`; a test re-derives them and
  requires the file to match byte for byte.
- Validation keywords are generated from the repository schema. The
  descriptions are not: each argument carries a description written for the model
  that calls the tool, from one reviewed map in the generator.
- Each states its dialect with
  `"$schema": "https://json-schema.org/draft/2020-12/schema"`, which is the
  default dialect of the specification (2026, Schema Dialect: "When a schema
  does not include a `$schema` field, it defaults to JSON Schema 2020-12").
- A self-contained schema judges every example's `arguments` as the repository
  definition does; a test holds it to that with an empty schema registry.

### Invalid parameters and argument errors

- **An unknown tool** is a protocol error in every version: `-32602`, with the
  fixed message "unknown tool" (the name the caller sent is never echoed).
  2025-11-25 and 2026 specifications, Error Handling: protocol errors are
  "Unknown tool" and "Malformed requests (requests that fail to satisfy
  CallToolRequest schema)", and the example is `-32602`.
- **A malformed `tools/call`** is a protocol error in every version: `-32602`.
  That is `params` without a string `name`, or an `arguments` that is present
  and is not an object. An absent `arguments` is `{}`.
- **Argument errors (the amendment).** A `tools/call` for a known tool whose
  `arguments` is an object that fails the tool's input schema is answered
  according to the version:
  - `2025-11-25` and `2026-07-28`: a **tool execution error**, a result with
    `isError: true`. Both specifications, Error Handling, list among the Tool
    Execution Errors "Reported in tool results with `isError: true`" the item
    "Input validation errors (e.g., date in wrong format, value out of range)",
    and say: "Tool Execution Errors contain actionable feedback that language
    models can use to self-correct and retry with adjusted parameters."
    The result's error object is `{code, message}` with the code
    `invalid_parameters` and the fixed message "the arguments do not fit the
    tool's input schema". The message names no argument and echoes no value.
  - `2025-06-18`, `2025-03-26` and `2024-11-05`: a protocol error, `-32602`,
    with the same fixed message.

  `invalid_parameters` belongs to no tool's closed set of codes and is not a
  member of `server_error_code`: it is a transport code. The schema describes
  well-formed exchanges only and gains no example for it. The check comes before
  any tool runs, so it precedes every error of "The MCP surface".

### Results and errors

- A result is a `CallToolResult` with `isError: false`. The result object goes
  in `structuredContent` from `2025-06-18` on, and its JSON goes in the single
  `text` content item. Before `2025-06-18` there is no `structuredContent`, and
  the `text` item alone carries the result. 2025-11-25 and 2026 specifications,
  Structured Content: "a tool that returns structured content SHOULD also
  return the serialized JSON in a TextContent block."
- The `text` item is `json.dumps(object, ensure_ascii=False,
  separators=(",", ":"), allow_nan=False)` of the same object that goes in
  `structuredContent`: one serialisation, fixed, so the two never differ.
- An error has the same form, with `isError: true` and the `{code, message}`
  object.
- A modern result also carries `resultType: "complete"` and the `_meta` of
  "Modern requests".

## The library

Contract: `contracts/front-matter.schema.json`.

A library is a directory tree; a skill in it is a directory holding a
`SKILL.md`. The schema validates only the parsed front matter of that file.
Everything else about what makes a directory a skill is stated here, and each
rule says which stage enforces it.

**Trusted local library.** Stage 1 serves a trusted local tree under the
user's control. For a stable tree, resource containment is checked by
resolution in "Reading a resource, in two phases", and discovery and listing
follow their rules for links and inner skills. Concurrent substitution of
the root, an ancestor, a directory or a file during discovery, listing or
reading is outside the filesystem guarantees (R1).

**Changes between calls.** Each tool call scans the library afresh. Reading
tools also re-read the requested skill. Changes between calls are reflected
according to the normal discovery and reading rules. Results already returned
remain in the client conversation. A call provides no atomic snapshot, and
`serve` provides no update coordination.

**Encoding.** `SKILL.md` is UTF-8. A byte-order mark is **rejected, not
stripped**: stripping would change a file that the lock calls byte-identical
to upstream. Enforced by the Stage 1 server when it reads the file.

**Size.** `SKILL.md` is at most 1 MiB (1 048 576 bytes). Enforced by the
Stage 1 server.

**Front matter.** It is present, delimited by `---` lines, parsable, and valid
against `front-matter.schema.json`. The schema covers only the last part: the
parsed mapping must carry `name` and `description`, each containing a
visible character (next paragraph). Unknown keys are allowed, because upstreams carry their
own. Presence, delimiters and parsing are enforced by the Stage 1 server; the
schema is applied by it to the parsed result. What each of them means is
defined under "Reading a SKILL.md", below.

**A visible name and description.** The rule is that `name` and `description`
each contain at least one visible character, not merely one that is not
whitespace: a name made only of U+200B, which is whitespace in neither regex
dialect, is as good as no name. A character is not visible when it is
whitespace in either dialect (the union of ECMA-262 `\s` and Python `\s`,
which includes U+FEFF, U+0085 and U+001C to U+001F), a control character
(Unicode general category Cc), or a format character (category Cf: U+200B,
U+200C, U+200D, U+2060, U+FEFF, U+180E, the bidirectional marks and the
rest). Python's `re` has no `\p{Cc}` or `\p{Cf}`, and the two dialects
disagree on `\s`, so the schema writes the class out as explicit ranges,
generated from Python's `unicodedata` at Unicode 15.1.0. Both engines read an
explicit class identically.

*What the schema checks.* Only the Basic Multilingual Plane: 127 code points.
It stops there because one regex class cannot be read the same way by both
dialects beyond it (without the `u` flag ECMA-262 sees an astral character as
two surrogates, and Python sees one character). So the schema accepts a value
made only of format characters outside the BMP, such as the tag characters
U+E0001 to U+E007F.

*What code checks.* The full categories across all planes: whitespace in
either dialect, Cc and Cf, taken from `unicodedata`, not `str.strip()` or
`trim()`. To code, U+E0001 alone is blank. Task 9's rules module enforces this.

*Where they differ,* code is the stricter, and it governs: a value the schema
accepts and code judges blank is refused as an unavailable skill.

*Text is Unicode text.* A `name` or `description` holding a code point of
category Cs (Unicode general category Surrogate, U+D800 to U+DFFF) is not text:
the visible-character rule above is silent about Cs, and a lone surrogate is
not a Unicode scalar value, so a response carrying one could not be encoded.
The skill is unavailable, with `front-matter.name-not-text` or
`front-matter.description-not-text`. Code decides this, as it decides the rest;
the schema does not carry it.

**A skill that fails any of these is reported by name.** Its identifier
appears in `unavailable_skill_ids` of a `search_skills` result. It is never
dropped silently. Enforced by the Stage 1 server, which produces
`unavailable_skill_ids`.

**Identifier.** A skill's identifier is the skill directory's path relative to
the library root, POSIX-separated, NFC-normalised, case preserved. The Stage 1
server's catalog derives identifiers; NFC and collisions, below, stay with
Stage 1's catalog. It has
exactly the grammar of `skill_id` in `contracts/mcp-tools.schema.json`. A
`SKILL.md` at the library root itself is not a skill in a library, so an
identifier is never `"."`. That is the rule the `skill_id` description in the
MCP contract defers to this section; the grammar there refuses `"."` and this
section is where the reason is stated. A path holding a code point of category
Cs (a lone surrogate, which `os.fsdecode` makes of a file name that is not valid
UTF-8 on POSIX) is treated as outside the grammar too; the schema pattern
cannot express it.

**NFC.** An identifier is derived NFC-normalised from whatever form the
directory has on disk, so a non-NFC identifier cannot arise from derivation: a
directory stored in NFD (common on macOS) has an NFC identifier and is served
normally. The check, `unicodedata.is_normalized("NFC", identifier)`, guards the
results, which must carry the derived NFC form; it is not a reason to refuse a
skill. A schema over the MCP result cannot say it: the grammar of `skill_id`
does not mention normalisation. Stage 1's catalog enforces it in code.

**A path outside the grammar is never served and is always reported.** A
directory whose path relative to the library root cannot be an identifier,
because it falls outside the grammar of `skill_id`, is not a skill: no valid id
exists for it, so it never appears in an MCP result. It does not vanish
silently either: `serve` reports it as a diagnostic on its error stream at
start, naming the path relative to the library root, never absolute, with
unprintable characters escaped (Start-up, below, fixes the line and the
escaping).

**Collisions.** Two skill directories that collide under the collision key are
an error. The rule is the one collision key of `src/skill_crib/rules.py`
(`collision_key`: NFC of the case-folded NFC form), applied on every platform
and not only on a case-insensitive file system: directories whose names
differ only by case or by normalisation collide everywhere. The two kinds
differ: names differing only by normalisation derive one identifier outright,
and names differing by case derive two identifiers that share one key.
`Foo` and `foo` collide, even on
a file system that can hold both. The reason is portability: a library must
stay valid when it is moved between file systems, and one that held `Foo` and
`foo` would stop being a library the day it reached a case-insensitive one. The
key is deliberately stricter than any one file system, so a refusal it causes
is a policy error, never data loss. The error names both paths **relative to
the library root**, never absolute, consistent with the MCP rule that messages
carry no absolute path. Stage 1's catalog enforces it in code.

**What the server does about a collision.** A collision makes the colliding
identifiers unavailable; it does not make the library unavailable. It is one
more reason a skill cannot be served, handled like the failures above ("A skill
that fails any of these is reported by name") and as "The MCP surface" says:
`serve` starts and serves every other skill; `search_skills` lists each
colliding identifier once in `unavailable_skill_ids` (directories whose names
differ only by normalisation have one identifier in its NFC form, so it is
listed once; directories that differ by case have two, and both are listed);
`read_skill` and `read_skill_resource` for such an identifier answer
`unreadable_skill`, and the message names every colliding directory by its path
relative to the library root. `library_unavailable` and `internal_error` are
never used for a collision: it is a specified refusal under the library's own
rule, not a failure of the library and not a defect.

A directory stored in NFD is not a failure: it derives its NFC identifier and
is served normally. Two on-disk forms of one name, deriving the same
identifier, collide under the collision key, by the rule above.

### Reading a SKILL.md

Stage 1 rules where the sections above are silent. The checks are made in this
order and the first refusal is the one reported: size, byte-order mark,
UTF-8, the first delimiter, the closing delimiter, read/scan/parse/compose failures of the load,
cyclic merge keys, the merge expansion budget, construction failures of the load, the mapping,
duplicate keys, then `name` and then `description` (each: missing, not a
string, not text, blank).

**Delimiters.** The file's first line is exactly `---`, ending in LF or CRLF
(a lone CR ends no line here); otherwise `skill-md.no-front-matter`. The
closing delimiter is the next line that is exactly `---`, ending in LF, CRLF or
the end of the file; with no such line, `skill-md.unclosed-front-matter`. The
YAML text is the decoded text of the lines between the two delimiters, with
their line breaks as on disk. The file is decoded as a whole with strict
UTF-8, which refuses an encoded surrogate: such a file is `skill-md.not-utf8`.

**The loader.** The YAML text is loaded with PyYAML's pure-Python
`yaml.SafeLoader`, through `yaml.load(text, Loader=<a SafeLoader subclass>)`.
The subclass checks the merge graph before construction, keeps merge precedence
consistent across PyYAML releases and applies the rule on duplicate keys below.
It uses SafeLoader's other constructors, and **the C loader (`CSafeLoader`) is never used**.
Whether libyaml is compiled into a given wheel varies by platform and Python
version, and the two loaders are not guaranteed to agree on every input. One
loader everywhere makes "parsable" the same on every system, at a cost in speed
that is small here, because only the front matter is loaded.

**A load failure.** One rule: **any exception raised by the load call**, which
covers reading, scanning, parsing, composing and constructing, is
`skill-md.not-yaml`. This is not a list of exception types. It covers
`yaml.YAMLError` and every subclass of it, `RecursionError` from deep nesting,
and the `ValueError` that construction raises for `metadata: 2026-02-30` (an
impossible date) or for a 5000-digit integer (Python's integer-conversion
limit). Only exceptions that do not derive from `Exception` (`KeyboardInterrupt`,
`SystemExit`) pass through. The 5000-digit case assumes Python's default
`sys.get_int_max_str_digits()` (4300), which the server never changes; Task 6's
tests pin it, asserting that value before they load that example. The `try`
wraps that one call and nothing else. An
exception raised by any other code (our own checks, the size and encoding
steps, the catalog) is not caught there and keeps its defect treatment:
`internal_error` for a call, exit 7 for the command. An unexpected defect in
our check is recorded by the loader and re-raised outside `yaml.load`, keeping
the whole-call defect treatment distinct from an expected refusal. When an
unexpected defect occurs during scanning, the entire call fails with
`internal_error`. For an expected skill refusal, the skill is unavailable and
reported by name ("The MCP surface" and Start-up, below), and healthy
neighbour skills remain served.

**Merge keys, cycles, and the expansion budget.** The composed node graph is
checked before construction begins. The check traverses mappings iteratively,
inspecting merge keys (`tag:yaml.org,2002:merge`, typically written `<<`).
A sequence used as a merge source is represented once in the graph, even if
referenced by many mappings.

1. **Cycle check**: any cyclic merge key dependency (including direct
   self-merges and mutual cycles) is refused as `skill-md.cyclic-merge` with
   message `The YAML front matter contains a cyclic merge key reference`.
   The cycle check completes for the entire document before any budget is
   counted. Ordinary recursive aliases in values (`m: &m {self: *m}` or
   `s: &s [*s]`) are not merge keys and remain legal.
2. **Merge expansion budget**: across all merge sites in the document, each
   merge source is counted by its flattened key/value pair size after its own
   merges are applied. Repeated sources are charged at each merge site where
   they appear. Own non-merge pairs and scalars do not spend the merge budget.
   The budget bound is 4096 merge-copied pairs per YAML document. A document
   with up to 4096 copied pairs passes; a document requiring 4097 or more copied
   pairs is refused before construction as `skill-md.yaml-budget-exceeded` with
   message `The YAML front matter exceeds the merge expansion budget of 4096 pairs`.
   Counting saturates at 4097. The budget is per-document with fresh counters
   on each parse, with no shared library-wide state.

*Integration and construction*: the check runs inside `construct_document` of
the `SafeLoader` subclass. On an intentional refusal (cycle or budget exceeded)
or an unexpected defect, the loader records the finding and returns `None`
without calling `super().construct_document(node)`, skipping data construction
entirely. The recorded refusal or defect is processed outside `yaml.load`.
Construction failures (such as invalid merge values like a scalar merge source,
unknown tags, or dates) are reached only if cycle and budget checks pass.
Merge construction preserves the precedence used by PyYAML 6.0.3. Within a
merge sequence, earlier sources override later sources. Across multiple merge
directives in one mapping, later directives override earlier ones. Explicit
keys override all merged values. Every source pair is retained through
construction before the mapping resolves equal keys.

*Known limitations*: the budget bounds merge-copied pairs only. It does not
limit unmerged own pairs (a file within the 1 MiB limit may contain many own
pairs without merges), total compose phase CPU/memory, or cumulative copying
across N distinct skills in a library.

**The message of a load failure** is one of our own fixed phrases, chosen by the
class of the exception, plus a location when one is known. **No text from the
input, and no text from PyYAML's `problem`, `context` or `str(error)`, ever
reaches it.** For example, `metadata: !<C:/example/private> value` puts an
absolute path into `ConstructorError.problem`. The phrases, checked in this
order, first match wins:

- `yaml.reader.ReaderError`: "the front matter contains a character YAML does
  not allow"
- `yaml.scanner.ScannerError`: "the front matter could not be read as YAML
  tokens"
- `yaml.parser.ParserError`: "the front matter's YAML structure is malformed or
  incomplete"
- `yaml.composer.ComposerError`: "the front matter uses an anchor or alias that
  YAML cannot resolve"
- `yaml.constructor.ConstructorError`: "the front matter holds a tag or value
  the safe loader does not construct"
- any other `yaml.YAMLError`: "the front matter is not valid YAML"
- `RecursionError`: "the front matter is nested too deeply"
- any other exception: "a value in the front matter could not be constructed
  (for example an impossible date or an oversized number)"

The "any other `yaml.YAMLError`" phrase is believed unreachable from
`SafeLoader` on a `str`: every error it raises there is one of the first five
classes. It is a safety net, and Task 6 need not search for an example.

The location, in this order: the exception's `problem_mark`, if it has one;
otherwise its `context_mark`; otherwise, for `ReaderError`, its `position` (a
character offset into the YAML text), converted to a line and column by
counting, in our own text, the line breaks PyYAML counts (LF, U+0085, U+2028,
U+2029, and a CR not followed by LF). A mark's line is 0-based within the YAML
text, so the file line is that number + 2 (one for the opening delimiter, one
for 1-based counting); the column is `column + 1`. The message ends
`(line L, column C)`. **The fallback, with no mark and no position
(`RecursionError`, construction errors from plain Python):** the message ends
`(in the front matter, lines A–B)`, with A and B the line numbers of the two
delimiters, which are always known. The message is at most 200 characters,
which the fixed phrases guarantee.

**The same rule for every other front-matter message.** They are fixed phrases
and never carry text from the input. A message ends without a full stop. With
`K` for `name` or `description`, and `T` for the type word below:

| Identifier | Message |
|---|---|
| `skill-md.too-large` | `SKILL.md is larger than 1 MiB (1048576 bytes)` |
| `skill-md.bom` | `SKILL.md starts with a byte-order mark; a byte-order mark is rejected, not stripped` |
| `skill-md.not-utf8` | `SKILL.md is not valid UTF-8` |
| `skill-md.no-front-matter` | `SKILL.md has no front matter: its first line is not exactly ---` |
| `skill-md.unclosed-front-matter` | `The front matter is not closed: no later line is exactly ---` |
| `skill-md.not-yaml` | the phrase and the location above |
| `skill-md.cyclic-merge` | `The YAML front matter contains a cyclic merge key reference` |
| `skill-md.yaml-budget-exceeded` | `The YAML front matter exceeds the merge expansion budget of 4096 pairs` |
| `skill-md.not-a-mapping` | `YAML read the front matter as T, not as a mapping of keys to values` |
| `skill-md.duplicate-key` | `The front matter has the key K more than once; keep one` |
| `front-matter.K-missing` | `The front matter has no K key` |
| `front-matter.K-not-string` | `YAML read the value of K as T; put it in quotes to make it text` |
| `front-matter.K-not-text` | `The value of K holds a code point of category Cs, which is not text` |
| `front-matter.K-blank` | `The value of K has no visible character` |

`T` names, in our own words, the Python type the loader produced, never the
value: `bool` "a boolean", `int` "a whole number", `float` "a decimal number",
`None` "an empty value", `datetime.datetime` "a date and time", `datetime.date`
"a date", `list` "a list", `dict` "a mapping", `set` "a set", `bytes` "binary
data", `str` "text", and any other type "a value that is not text". A `bool` is
tested before `int`, and a `datetime.datetime` before a `datetime.date`.

**The result must be a mapping.** Anything else is `skill-md.not-a-mapping`.
That includes `None`, which is what an empty front matter loads as.

**`name` and `description`** are looked up as string keys of that mapping.

- An absent key is `-missing`.
- A value that is not a `str` is `-not-string`. That is what
  `front-matter.schema.json` (`type: string`) says, and it is where **YAML 1.1
  typing** shows. `name: yes` and `name: on` load as `True`, `name: 2026-10-19`
  as a date, `name: 1.0` as a float, and `name: ~` and an empty `name:` as
  `None`. Each makes the skill unavailable. The message says the value is not
  text and suggests quoting it.
- A string holding a code point of category Cs is `-not-text` ("A visible name
  and description", above).
- A string with no visible character is `-blank`, decided by
  `skill_crib.rules` (the code is stricter than the schema, and governs).
- Other keys are not read, as `front-matter.schema.json` says ("every other key
  is ignored, not validated").

**Duplicate keys.** A key repeated in the top-level mapping is
`skill-md.duplicate-key` only when it is `name` or `description`. It is
detected on the explicit keys of the top-level mapping, before merge keys
(`<<`) are applied, so a `name` that a merge supplies and an explicit `name`
beside it are not a duplicate. The `SafeLoader` subclass records the finding
and does not raise, because a raise inside the load call would be
`skill-md.not-yaml`. A duplicated key of any other name is accepted as the
loader does, the last value standing.

**Line endings and the body.** The server never rewrites line endings. The body
is the `content` of a full read: the bytes after the closing delimiter's line
break (none, when the closing delimiter ends the file), decoded, with nothing
stripped. What PyYAML makes of line breaks inside a value is PyYAML's; the body
is never passed through it.

### Finding skills

- A directory *holds a `SKILL.md`* when its entry named exactly `SKILL.md` (the
  name is case-sensitive) is, judged by `lstat` alone, a regular file or a link.
  The entry is taken as the directory's own listing returns it (its entry, as
  listed), never found by looking up the joined path: a directory that cannot be
  listed holds no `SKILL.md` that can be seen, and the rule below on a directory
  that cannot be listed then applies to it, even where the file could be opened
  by name.
  This is the one definition; the servable tree uses it too ("The MCP surface").
  A directory named `SKILL.md` is neither.
- A skill is a directory below the root that holds a `SKILL.md`. Discovery goes
  on below a skill's directory, so a skill may hold another.
- Discovery descends into dotted directories.
- It **never descends through a directory symlink or a junction**. Both are
  tested by explicit checks (`DirEntry.is_symlink()`, `os.path.isjunction`),
  whatever traversal API is used.
- A `SKILL.md` that is a link makes its directory a skill, and is followed only
  when it resolves inside its own skill directory; otherwise the skill is
  unavailable, with the reason `SKILL.md is a link that leaves its skill
  directory`. A `SKILL.md` that cannot be opened or read makes the skill
  unavailable with the reason `SKILL.md could not be read`. Both are fixed
  phrases, carry no identifier and no path.
- **A scan error is never an empty result.** If the root cannot be listed, the
  call answers `library_unavailable`. If a directory below the root cannot be
  listed, a diagnostic names it, and the skills it may hold are reported as
  unknown rather than absent: no id can be given for them, so a `skill_id`
  at or below that directory is answered `unreadable_skill`, never
  `unknown_skill`, with the fixed message `A directory at or above this skill
  could not be listed, so the skill cannot be found or read`, which names no
  path. An entry whose type cannot be determined (its listing entry raises an
  `OSError` when asked whether it is a link or a directory) is a directory that
  cannot be listed; this holds for a `SKILL.md` entry too, which may be a
  directory. This rule wins over a skill that was found:
  an identifier at or below such a directory is not served, even when another
  directory of the same identifier, in another normalisation form, could be
  listed and read (a listable NFC `café` beside an unlistable NFD `café`); it is
  answered `unreadable_skill` with the fixed message, and the skill is not among
  the served skills. A `SKILL.md` entry whose type cannot be determined, or that
  does not open as a regular file (a FIFO, a device), makes its directory a skill
  that is unavailable with the reason `SKILL.md could not be read`; it is never
  waited on.
- Discovery descends through a reparse point that is not a link (a cloud
  placeholder such as OneDrive Files On-Demand, deduplication): it is an
  ordinary directory. A link is what `DirEntry.is_symlink()` or
  `os.path.isjunction` reports, or an entry whose reparse tag has the
  name-surrogate bit set (`tag & 0x20000000`, Microsoft's
  `IsReparseTagNameSurrogate`: the symlink and mount-point tags have it, a cloud
  tag such as `0x9000601A` and the deduplication tag `0x80000013` do not); it
  is not descended. If
  that cannot be decided (the test raises an `OSError`), the entry is a directory
  that cannot be listed.
- A `SKILL.md` at the root itself is not a skill; its directory, `.`, is
  outside the grammar and is reported as such.

### Start-up

`serve` reports on its error stream, in the lines below, and never writes a
message or a diagnostic that carries an absolute path or text taken from an
operating-system error.

**A path line** has the form `skill-crib: <kind>: <relative path escaped>:
<reason>`, one line per finding. The path is relative to the library root. The
*kinds* are:

- `outside-grammar`: a skill directory whose path cannot be an identifier;
- `unavailable`: a skill that cannot be served, whatever the reason except a
  collision; the reason is the refusal identifier, a colon and the message,
  or the message alone when the refusal has no identifier (the two fixed
  phrases of Finding skills, above);
- `collision`: one line for each colliding identifier, with that identifier as
  the path; the reason is the collision message, which names every colliding
  directory, each path escaped;
- `unreadable-directory`: a directory that could not be listed;
- `unrepresentable`: a file or directory inside a skill whose name no result
  can carry ("The MCP surface", Search, outline and resources).

**Every unavailable skill is reported** (it is also in `unavailable_skill_ids`),
by exactly one line: `collision` for a collision, `unavailable` otherwise.

**Escaping** replaces every backslash, and every character for which
`str.isprintable()` is false, with `\xNN`, `\uNNNN` or `\UNNNNNNNN` (the
shortest that holds the code point, lowercase hexadecimal, zero-padded). A lone
surrogate is escaped like any other such character.

**When.** The lines for the scan made at start are written once, at start.
An `unrepresentable` line is written by the call that first finds the name, once
for the same path while the process runs.

**Library unavailability.** `skill-crib: library-unavailable: <reason>` is
written once at start when the library root cannot be used. The reasons are
"the library root is missing", "the library root is not a directory" and
"the library root cannot be read". `serve` starts and answers
`library_unavailable` on each call that finds the library so. Stage 2
also reports a refusal of the identity or registry using this prefix and a
fixed reason. See "The state root and library key".

**Search at start.** Stage 1 writes `skill-crib: search: <reason>` once at
start, with the missing-index reason shown below.
Stage 2 reports search state in the order defined in "Search and index
availability". When both the library root and the index are missing,
`serve` writes `skill-crib: library-unavailable: the library root is missing`
and then `skill-crib: search: there is no index; search matches skill names and descriptions only`,
with any language-pack diagnostics between them.

## The state root and library key

The state root is the first applicable path, in this order.

1. `SKILL_CRIB_HOME`, when set and nonempty.
2. `$XDG_DATA_HOME/skill-crib`, when `XDG_DATA_HOME` is set and nonempty.
3. `~/.skill-crib`, with `~` expanded to the user's home directory.

The root holds `config.json` and `lexicons/`. The sidecars `index.json` and
`aliases.json` live in `<state_root>/libraries/<key>/`.

**State stays outside the library.** Before the first state read or write,
resolve the library root, the state root, and each publication target
using `os.path.realpath(..., strict=False)` and the platform
canonicalization below. Check `<state_root>/config.json`,
`<state_root>/libraries/<key>` and
`<state_root>/libraries/<key>/index.json` individually. Refuse if the
resolved state root or any resolved target equals the library root or lies
inside it. Compare path components, so `/srv/skills-backup` is outside
`/srv/skills`. For example, a state root of `/state` and a library of
`/state/libraries` are refused because the index directory would be in
the library. A symlink or junction can also resolve a target there.

Before creating any file or directory, `index` applies the same check to
all other paths it will create or write, including directories to be
created and the temporary files for the index and registry. If any check
fails, `index` and `eval` exit 5, with no state writes. `serve` reports
`skill-crib: library-unavailable: a state path is inside the library` on
stderr at start-up, and `search_skills` answers `library_unavailable` with
the same reason. The diagnostic and tool message omit paths.
`read_skill` and `read_skill_resource` can still read the library directly.

**Canonical identity.** `library_key(path)` returns `(key, canonical_identity)`.

1. Compute `resolved = os.path.realpath(os.fspath(path), strict=False)`. If
   it contains a code point of category Cs (U+D800–U+DFFF), refuse before
   reading or writing any state. CLI commands exit 5 and `serve` answers
   `library_unavailable`. The diagnostic omits the path.
2. On Windows (`os.name == "nt"`), remove the extended-length prefix from
   drive paths, and convert the extended-length UNC prefix to the ordinary
   UNC prefix. Replace backslashes with `/`. For example,
   `\\?\UNC\server\share\skills` becomes `//server/share/skills`, and
   `\\?\C:\skills` becomes `C:/skills` at this step. POSIX preserves
   backslashes as filename characters.
3. Remove trailing `/`, preserving `/` itself and the separator in a Windows
   drive root such as `C:/` (which becomes `c:/` below).
4. Normalize to Unicode NFC. On Windows and macOS (`sys.platform == "darwin"`
   for macOS), apply `unicodedata.normalize("NFC", s.casefold())` to the
   result. Other POSIX platforms, including Linux, preserve case. This final
   string is the `canonical_identity`.

**Key.** Take the first 16 lowercase hexadecimal digits of
`sha256(canonical_identity.encode("utf-8")).hexdigest()`. For the slug, take
the last nonempty slash-separated component, using the empty string for
`/` and `c` for `c:/`. Apply `.lower()`, replace each run outside
`[a-z0-9]` with one hyphen, trim edge hyphens, truncate to 47 characters,
then trim trailing hyphens again. Join the slug (or `lib` for an empty
slug) to the digest with one hyphen. The result fits
`^[a-z0-9][a-z0-9-]{0,63}$`.

The implementation test covers two spellings of the same directory
producing the same pair. It covers trailing separators, symlinks and
Windows junctions, NFC/NFD, and case variants on Windows and macOS. Linux
preserves case in the identity and digest even when the slugs match.

**Registry.** [`config.schema.json`](../contracts/config.schema.json) defines
`<state_root>/config.json`. The `libraries` object maps each key to its
`canonical_identity` and the original spelling in `original_path`, including
a relative argument as given. New registrations also store `resolved_path`,
the absolute path before canonical normalization.
`canonical_identity` is absolute, with nonempty slash-separated
components and no `.` or `..` component, C0 control (U+0000–U+001F) or
DEL (U+007F). Only `/` and drive roots such as `c:/` end in a slash.
`config.canonical-identity` checks NFC and the absence of lone surrogates.
It treats a drive-letter prefix (`^[A-Za-z]:/`) or UNC prefix (`^//`) as
Windows spelling on every host. Such identities must equal
`unicodedata.normalize("NFC", identity.casefold())` and contain no backslash.
Other POSIX identities can contain backslashes and preserve case where the
platform permits it.
`config.library-key-mismatch` checks the key against the stored identity
using the key projection alone, regardless of the platform reading the file.
An identity that fails the registry contract makes the library unusable
for state access.

A missing registry is empty. Refuse a key that already maps to a different
canonical identity or to a different existing physical directory. Use
filesystem identity to accept alternate spellings of the same directory.
Preserve the existing registry entry and sidecars on refusal. Legacy
records without `resolved_path` use an existing absolute `original_path`
when available. If the recorded path is absent or relative, look for an
existing directory across all canonically equivalent branches. Multiple distinct
matches are a key collision. If an ancestor above the recorded parent cannot
be listed, ordinary library lookup may confirm a match in the recorded
parent. The parent directory of the library path must be listable. If it
cannot be listed, access and registration refuse with exit 5 and
`library_unavailable`. Orphan pruning requires a complete search. A successful registration
stores the resolved path. A recorded `resolved_path` must resolve to the stored canonical
identity and identify the same directory as any existing absolute
`original_path`. A disagreement makes the registry unusable. An unreadable
or invalid registry also refuses access to library state.
Reject duplicate member names while decoding
the registry so that a second record cannot hide the first one. CLI commands
exit 5 and `serve` answers `library_unavailable` for these refusals.
The start-up reasons are "the library path is not Unicode text",
"the library path cannot be recorded in the registry",
"the library key is already registered for a different identity" and
"the library registry cannot be used". Diagnostics omit both paths.

## Search, index and language packs

### Search and index availability

`serve` reads the library and state root without writing to either. It
takes no library lock, makes no retries and performs no rebuilds.
`read_skill` and `read_skill_resource` always read from disk and have no
dependency on `index.json` or the language packs.

`serve`, `eval`, `install`, and `SkillLibrary` may be scoped. A scope is a
nonempty NFC skill-id prefix in the identifier grammar: no empty, `.` or `..`
segment, no leading or trailing slash, no repeated slash, no Windows drive or
backslash, and no Unicode control, format, surrogate, line-separator, or
paragraph-separator character. CLI validation fails before command execution.
A repeated `--scope` is deduplicated in first-use order; an empty list is
invalid rather than exposing nothing. A scope matches the exact skill id or a
whole path segment below it, so `core` does not match `core-extra` and
`shared/tool` does not match `shared/tool-v2`. Search ranking, including IDF,
uses only the scoped snapshot. Scoped read calls answer `unknown_skill` for a
live, unavailable, or unlisted skill outside the scopes, after
`library_unavailable` has had its normal precedence; an in-scope skill under an
unlisted ancestor remains `unreadable_skill`. Staleness is still calculated
against the whole library and one shared index, so scoping never creates a
false `index-stale` finding. Valid aliases for out-of-scope skills are silently
ignored and are not exposed.

Within step 2 of the `search_skills` error order, check in this order.

1. The library root, including the identity, state-path containment and
   registry checks in "The state root and library key".
2. The active language packs.
3. The presence and validity of `index.json`.

In a `search_skills` call the first failure supplies the message for
`library_unavailable`. At start-up, `serve` evaluates all three checks
and emits their diagnostics in the same order. A missing or unreadable
library and an invalid pack each leave the independent index check in
place. If the library identity or a state guard forbids inspection, the
library diagnostic also covers lexicon checks that require the inaccessible
state. Classify a blocked index check as unusable with the reason
`cannot be read`. A missing-index line requires an index check that
establishes absence.

The index is a regular file of at most 64 MiB (67 108 864 bytes) at
`<state_root>/libraries/<key>/index.json`. It must be strict UTF-8 without a
BOM, a JSON object, valid against [`index.schema.json`](../contracts/index.schema.json)
and its cross-rules, and carry the library's derived `library_key`. The
index records SHA-256 of the exact `SKILL.md` bytes and the bytes of each
active JSON language pack used to derive its terms. Skill terms are
stored as frequencies by field. `tool_version` records the producer,
including the version of the built-in English code. `schema_version`
governs format compatibility, including changes to the pipeline that make
previously indexed terms incompatible.

- **Missing index.** If the index file or its containing state directory is
  absent, `serve` starts and writes
  `skill-crib: search: there is no index; search matches skill names and descriptions only`.
  Search uses live names and descriptions through the search lexicon pipeline.
- **Unusable index.** A present but unreadable, non-regular, oversized,
  BOM-prefixed, malformed or schema-invalid index is unusable. An
  unsupported `schema_version` or a `library_key` that differs from the
  requested library's key also makes the index unusable. `serve` starts
  and writes
  `skill-crib: index-unavailable: <fixed reason>; rebuild with skill-crib index`
  to stderr. Fixed reasons are `not a regular file`, `cannot be read`,
  `exceeds the size limit`, `has a byte-order mark`, `is not valid UTF-8`,
  `is not valid JSON`, `is not a JSON object`, `unsupported schema version`,
  `fails the index contract` or `library key mismatch`, as applicable.
  The line excludes paths and OS error text. `search_skills` answers
  `library_unavailable` at step 2 of its error order, after the limit check.
  Its message names `skill-crib index` and omits paths. The next search
  can use a repaired index after the CLI replaces it.

**Index freshness.** Compare the index's `lexicons` with the active, valid
JSON packs as sets of `(language.lower(), sha256)` pairs. The hash covers the
exact bytes the lexicon pipeline uses. Adding or removing a pack, changing
its tag beyond case, or changing its bytes makes the entire index stale.
Array order, tag case in the recorded pairs and `tool_version` alone do not
make an index stale. A mismatch with a recorded `aliases_sha256` also makes
the entire index stale (see "Aliases and persisted skill IDs"). With an
entirely stale index, `serve` uses live `name` and `description` for each
available skill through the active lexicon pipeline, and `eval` without
`--no-index` exits 5 and names `skill-crib index` in its diagnostic.

With a valid index and matching recorded inputs, each search compares it
with a live library scan.
An entry whose skill was deleted or is unavailable is ignored. Unavailable
skills appear in `unavailable_skill_ids` under the discovery rules. For a
live, available skill whose hash differs, or whose ID is absent from the
index, search uses that skill's current `name` and `description` through
the same tokenization and lexicon pipeline. Skills whose hashes match
use their indexed fields. Results use the live catalog's metadata.

When search first detects any index staleness, `serve` writes this
line to stderr once per process:

```text
skill-crib: index-stale: <N> skill(s) differ from the index; rebuild with skill-crib index
```

`N` counts distinct skill IDs that are new, changed, deleted or unavailable
in that comparison (an unavailable ID counts if it had an index entry).
When the entire index is stale, count the union of indexed and live
available IDs, even if that count is zero.
The closed search result has only `skills` and `unavailable_skill_ids`.

### Language packs

English (`en`) is part of the search code and always active. Shipped JSON
packs, including `ru.json`, live in `src/skill_crib/lexicons/` and are
loaded as package resources. User packs live in
`<state_root>/lexicons/*.json`. A user pack overrides a shipped JSON pack
with the same `language.lower()`. Two distinct user files with the same
lowercased language tag are a duplicate error.

`serve`, `index` and `eval` accept a repeatable `--lexicon <tag-or-path>`.
By default they load the shipped and user packs. With explicit selections,
tags are resolved case-insensitively with user packs taking precedence, and
paths designate user pack files. The selected JSON packs are used alongside
the English core. A path selection includes a filename ending in `.json`.

Validate each loaded pack using only the standard library. Require a regular
file of at most 1 MiB (1 048 576 bytes), strict UTF-8 without a BOM, a JSON
object, full validation against
[`language-pack.schema.json`](../contracts/language-pack.schema.json), and
the rules `language-pack.script-unknown` and
`language-pack.synonyms-key-script` from `src/skill_crib/rules.py`. Check
user tag uniqueness across the selected files, including explicit paths.

When a pack is invalid, `serve` starts and reports each invalid pack on
stderr as `skill-crib: lexicon-invalid: <basename>: <reason>`. Escape the
basename using the start-up path escaping rule and use a fixed reason or
stable rule ID. Neither the line nor the tool message carries an absolute
path or OS error text. `search_skills` answers `library_unavailable` at
step 2 of its error order, including when no index exists. The next search
can recover after the file is corrected, with no process restart. Each new
call evaluates current search state, independently of any failed earlier call.

For `index` and `eval`, an invalid user pack is exit 1 and an invalid
shipped pack is exit 7. Validate packs before publishing an index or
reporting evaluation results.

### Index and eval commands

`eval --scope` applies the scoped snapshot defined above after loading and
checking the whole-library index. `eval --aliases` validates the explicit file
even when `--no-index` is present. A legacy index without `aliases_sha256`
makes no aliases freshness claim for the state-root file, but cannot prove
freshness when an explicit aliases file is selected.


`skill-crib index --library <dir>` rebuilds a missing, stale or unusable
index. It updates the library registry, preserving other libraries, and
publishes the index with a temporary file in the target directory followed
by `os.replace`. A registry update also replaces the individual file
atomically. The command acquires `library.lock` before any `config.lock`,
as specified under "Importer commands and library locking". Each replacement
publishes a complete file. Measure the exact
serialized index bytes before replacing it. If the size exceeds 64 MiB
(67 108 864 bytes), exit 5 and leave the previous index untouched. With
`--allow-unavailable`, the index can omit unavailable skills and the
command reports those omissions. Without the opt-in, it refuses before
publishing an index. The refusal also covers discovery findings that would
silently hide skills, such as an unreadable subdirectory or an unservable
skill ID.

`skill-crib eval --library <dir> --queries <file>` requires both flags. The
library is the given directory. The registry does not select a default.
`--no-index` bypasses the index and evaluates live search by name and
description. With an index, per-skill changes use the same live fallback
as `search_skills`.

For each case in [`eval-queries.schema.json`](../contracts/eval-queries.schema.json),
use the ordered results of the search pipeline with the default result
limit `L = 10`. Each case counts once, even if its query text occurs
elsewhere in the file. A case is positive when its `expected_skill_ids`
array is nonempty, and negative otherwise.

- **Recall** is the mean of per-positive-case recall. For one case, divide
  the number of distinct expected IDs found in the results by the number
  of expected IDs. A complete miss contributes zero.
- **False answers** is the number of negative cases with at least one
  result. Each such case contributes one.
- **Mean rank** is the mean over positive cases of the first expected
  result's one-based rank. A positive case with no expected result
  contributes `L + 1` (11), regardless of the number of results returned.

For example, if two IDs are expected and the only expected hit comes
third, the case contributes recall `1/2` and rank `3`. With neither hit,
it contributes recall `0` and rank `11`. With no positive cases, report
recall and mean rank as `n/a`; the false-answer count is still defined.

| Exit | `index` | `eval` |
|---|---|---|
| 0 | Index built and registry updated | Evaluation completed |
| 1 | Bad arguments, invalid user language pack or invalid `aliases.json` | Bad arguments, invalid `--queries` file, invalid user language pack, or invalid `aliases.json` |
| 4 | — | The report could not be written to stdout |
| 5 | Unusable library or registry (including key collision), forbidden state path or unwritable state root, library lock unavailable, serialized index exceeds 64 MiB, or unavailable skills without `--allow-unavailable` | Unusable library or registry (including key collision), forbidden state path, or a missing, unusable or entirely stale index when `--no-index` is absent |
| 7 | Internal defect, including an invalid shipped pack | Internal defect, including an invalid shipped pack |
| 130 | Ctrl-C | Ctrl-C |

After successful argument parsing, `serve` exits only with 0 (EOF), 4
(output reader gone), 7 (internal defect), or 130 (Ctrl-C). Library, index
and language-pack refusals are tool responses while the process runs. Bad
CLI arguments still exit 1 before start-up.

### Aliases and persisted skill IDs

[`aliases.schema.json`](../contracts/aliases.schema.json) describes curated
search phrases keyed by skill ID. The same file is carried as an `aliases`
artefact in exports at `libraries/<key>/aliases.json`. `skill-crib index`
reads the file before publishing an index. An absent file supplies no
aliases. An unreadable, malformed or otherwise invalid aliases file is
user input and makes `index` exit 1, leaving the previous index untouched.
Edits supply new alias terms only after a successful rebuild.

An index writer records `aliases_sha256` as the SHA-256 of the exact
aliases file bytes used for the build, or as `null` when the file was
absent. If an index omits this optional field, it makes no freshness
claim about aliases. If the field is present, compare it to the current
file's digest or `null` for absence. Creation, removal or a byte change
that makes the values differ, or inability to read the file as a regular
file, makes the entire index stale. `serve` and `eval` check the bytes for
freshness. The index builder consumes the alias phrases.

Indexed skill IDs, alias keys and expected IDs in evaluation queries use
the MCP result ID grammar and must be NFC Unicode text
(`library.skill-id-not-canonical`). Alias phrases and evaluation queries
must be free of lone surrogates (`aliases.phrase-not-text` and
`eval-queries.query-not-text`).

## Listing a library

`skill-crib list --library <dir> [--scope <prefix>]... [--json]` is a read-only
catalog listing. It scans only the library: it does not read or create the
state root, the registry, a library lock, a search index, or any other local
state. An unavailable library is reported on stderr and exits 5.

Without `--json`, stdout is one available skill identifier per line, sorted by
identifier, each ending in LF. An empty library or empty scope selection
produces no stdout. Repeated `--scope` uses the same exact-id or whole-segment
filtering as `serve`; an invalid scope exits 1 before scanning.

With `--json`, stdout is exactly one compact UTF-8 JSON line ending in LF. The
object is:

```json
{"schema_version":1,"skills":[],"unavailable_skill_ids":[],"scope_prefixes":[]}
```

`skills` is sorted by `id`. Each entry contains exactly `id`, `name`,
`description`, and `skill_bytes` (the exact byte length of that skill's
`SKILL.md`). `unavailable_skill_ids` is sorted and contains unavailable
identifiers in the active scopes. `scope_prefixes` is the sorted list of
unique proper, non-leaf path prefixes of the identifiers in `skills`: for
example `core/ui/forms` contributes `core` and `core/ui`, while a root-level
`alpha` contributes none. Out-of-scope and unavailable skills contribute no
prefix.

A loss of stdout exits 4. An internal defect exits 7 and interruption exits
130. `list` does not use exits 2, 3, or 6.

## `doctor` and `doctor --prune`

`skill-crib doctor [--library <dir>] [--lexicon <tag-or-path>]... [--prune] [--json]`
reports findings and a summary on stdout. Diagnostics escape untrusted names
as under "The library", Start-up. Fatal input diagnostics go to stderr.

With `--json`, stdout is exactly one compact UTF-8 JSON line ending in LF:
`schema_version` is 1, `healthy` is false when input errors or findings make
doctor unhealthy, `findings` is the report's finding lines without the human
summary, and `input_errors` is the stderr input diagnostics. Diagnostics still
go to stderr unchanged. A user language-pack input error produces
`{"schema_version":1,"healthy":false,"findings":[],"input_errors":[...]}` and
exits 1. `doctor --aliases` without `--library` remains a plain usage error
with no stdout. A shipped-pack defect remains an internal error with no JSON
result. Plain output is unchanged when `--json` is absent.

`doctor` alone is read-only in both the library and the state root. With
`--library`, it checks registry ownership and state path overlap, scans the
library with skill digests, validates language packs and aliases, and checks
the index against the same inputs and skill digests as search. A missing index,
unavailable skill, collision, outside-grammar skill directory or unlisted
directory is a finding. Without `--library`, it checks the registry (absence
is healthy), custom packs and any selected packs, and the state of every
registered library. Doctor first checks the canonical identity and any
absolute original path. It also searches for the on-disk spelling of the
canonical identity by matching each component under the platform's
canonicalization rules. An inaccessible path is an issue. An absent library is reported as
orphaned. Unregistered state directories are reported and kept.

`doctor --aliases` requires `--library`. With both, doctor validates the
explicit aliases file as required input, reports an invalid or missing file in
input errors, and uses that file's exact-byte digest for index freshness. It
does not apply state-path containment to the explicit file. Without
`--library`, the option itself is invalid input.

**U10 — journal and review inspection.** A held OS library lock is
`in-progress`, even if an unfinished journal exists. Doctor holds the existing
free outer and inner locks read-only while inspecting journals and review material. It checks
again if it finds unfinished work after observing an absent lock. With a free
or absent lock an unfinished entry is `interrupted`. Each such journal diagnostic names the
source, operation and phase. The interrupted diagnostic notes that recovery
will check the tree and ownership state (Named Case 1). For each before-image
of an unfinished journal (`phase != "completed"`), doctor checks the regular
non-link file `journal/src-<source>.before/<sha256>`
against its recorded digest. A missing, unreadable or mismatched image is
reported as `before-image damaged` (Named Case 2). Doctor performs no recovery.
An unreadable or invalid journal is unusable state. Completed journals are
reported as leftovers. Doctor also reports interrupted or failed fetches,
unreferenced or superseded complete review directories, damaged manifests,
and backup residue with or without a verified complete sibling. Review
diagnostics give the directory size in bytes when readable and the start and
completion timestamps available in a valid fetch record.

**U11 — pruning.** Plain doctor reports material eligible for cleanup without
writing or prompting. `--prune` is the explicit noninteractive request and
confirmation to remove eligible material. Prune writes only in the state root. It takes each
library's writer lock with command `doctor` and rechecks journals, manifests
and review material before removing items. A held or unusable lock refuses
cleanup for that library. Eligible items are:

- `.fetch-*` directories and `<source>@<revision>` directories with a
  `fetching`, `failed`, missing or corrupt fetch record.
- Complete review directories with no reference from a live manifest. A live
  manifest protects its revision regardless of fetch record status. A damaged
  or unreadable manifest protects all its source's revisions. An inaccessible
  fetch record keeps the directory and produces a finding.
- `.previous-*` directories whose valid fetch record identifies a complete
  sibling for the same source and revision, provided there are no unfinished
  or unusable journals. Require a real `blobs/` directory, including for
  gitlink-only manifests, and verify every blob's size and SHA-256 against
  the matching live manifest. A missing or unusable directory, manifest, or
  blob keeps the backup and reports exit 5. A sibling
  needed to verify a retained backup is kept as well. An unidentified backup
  protects every complete review directory. Cleanup removes the fetch record
  last so any earlier failure preserves the backup's identity.
- Completed journals and their before-images, through journal cleanup.
- In global mode, orphaned registered state with no unfinished or unreadable
  journals and no remaining protected material. Doctor confirms that all
  canonically equivalent branches lack the library. Inaccessible branches
  refuse cleanup. Doctor rechecks eligibility
  under the writer lock and `config.lock`. It records the planned rename in
  `libraries/.prune-pending.json` under `config.lock` before isolating the
  directory at `libraries/.prune-<uuid>`. On Windows it closes and unlinks the
  inner `library.lock` before the rename while retaining the outer per-key lock
  through registry publication and cleanup. Failure to unlink or rename leaves
  the index and registry entry in place and rolls back the pending entry.
  If the key's state directory is already absent, only the registry lock is
  needed to remove the record.

The pending file is a regular non-link JSON file containing a list of records
with a unique detached directory `name` and the corresponding library `key`.
A later global prune reviews the registry before retrying pending cleanup.
Under `config.lock`, it first checks whether each detached directory exists.
A missing directory clears its pending entry. An inaccessible directory
keeps the entry and produces a finding with exit 5. For an existing directory,
prune rechecks the key and keeps the detached state for recovery if the registry
record or live state directory exists. This also gives exit 5. An invalid
pending file refuses cleanup with exit 5. Successful cleanup removes the
pending entry and deletes the file when the list is empty. Global prune also removes an unused empty
outer lock matching a generated library key when both its library directory
and registry record are absent. A linked, non-regular or nonempty outer lock
is reported and kept.

Unfinished journals and their before-images, protected review material and
unregistered directories are kept. Cleanup refuses links, junctions and mount
points, including Linux bind mounts, in the target tree and along its path
below the state root. Doctor and library lock acquisition also check both
lock files for mount points before lock metadata can be written. Cleanup can clear Windows
read-only attributes on safe entries. A failed
deletion is reported and cleanup continues on independent eligible items.

Doctor exits 0 when healthy after any requested cleanup, 1 for invalid
arguments, a user pack or aliases, 4 if the host cannot receive required stdout,
5 for stale or unusable state, remaining
residue or a failed deletion, 7 for an internal error including a shipped pack
defect, and 130 on interruption. Pack errors take precedence over registry
errors. Input errors take precedence over findings and stdout failures.

## `install`

`skill-crib install --client <claude-code|codex|opencode> --library <dir>`
registers `uvx skill-crib serve --library <absolute-dir>` as a local MCP server.
It validates a readable library, language packs and the target config before
any writes. `--name` selects the entry, so distinct names register multiple
libraries. Names match `[A-Za-z0-9][A-Za-z0-9_-]{0,63}`. The default is
`skill_crib` for Codex and `skill-crib` for Claude Code and OpenCode.

`--config <file>` overrides discovery. Otherwise the command uses:

| Client | Config path in precedence order |
|---|---|
| Claude Code | `~/.claude.json` |
| Codex | `$CODEX_HOME/config.toml`, then `~/.codex/config.toml` |
| OpenCode | `$OPENCODE_CONFIG`, then `$XDG_CONFIG_HOME/opencode/opencode.json`, then `~/.config/opencode/opencode.json` |

`--project <dir>` is mutually exclusive with `--config` and selects the
conventional project-local target: `<project>/.mcp.json` for Claude Code,
`<project>/opencode.json` for OpenCode, and `<project>/.codex/config.toml`
for Codex. The project must be an existing directory; a nonexistent path or a
regular file is invalid input. The resulting target then follows the same
normalization, containment, backup, lock, dry-run, and atomic replacement
rules as any other config path. For OpenCode, if `opencode.jsonc` exists and
`opencode.json` does not, install refuses to create a shadowing JSON file,
including in a dry run; if both exist the explicit JSON target is allowed.
`--project` covers only these three clients; other MCP clients remain manual
configuration.

Repeated `--scope` values, `--aliases`, and `--instructions-note` are validated
before any write and are passed through in that order after lexicon selections
in the generated server argv. A scope uses the validation above. The aliases
file is read as required input and recorded by realpath. The note follows the
MCP instructions-note validation above.

Discovery ignores empty overrides. `--from <wheel-or-spec>` inserts
`--from <value>` immediately after `uvx`. An existing path, a value ending in
`.whl` regardless of case, or a value containing a path separator is treated
as a local path. It must exist and is stored as an absolute path. A wheel
must be a file. Install resolves the library and existing file arguments
through the filesystem before recording their paths. `--expose-skill-root` adds the corresponding server flag and
defaults to off. Each `--lexicon <tag-or-path>` adds the selection to the
server arguments, with file paths made absolute and tags kept as supplied.

Claude Code writes only the named entry under `mcpServers` as `command` and
`args`. OpenCode writes the named entry under `mcp` with `type = "local"`,
an array `command` and `enabled = true`. Both JSON containers must be
objects. JSON numbers must be finite and survive the rewrite without loss of
precision. Codex adds or replaces a standard `[mcp_servers.<name>]` table with
`command`, `args` and `startup_timeout_sec = 30`, preserving surrounding
comments and other tables. Inline `mcp_servers`, dotted-key definitions of
the target entry, duplicate tables and conflicting subtables are refused.
The generated TOML is parsed again to verify the entry and every unrelated
value before writing.

`--dry-run` performs the same validation and prints the path and planned
entry without writing or creating directories. Install refuses a config,
backup or lock inside the library, a link or junction in any ancestor, or a
link, junction or non-regular file at any target. On macOS, the system root
aliases `/var`, `/tmp` and `/etc` may resolve to their counterparts under
`/private`. Before creating parent directories, install resolves existing
parent traversals and refuses `..` through a missing or non-directory component.
Install serializes concurrent updates with a transient, zero-byte
`<config>.skill-crib.lock` and rereads the config under that lock. A nonempty
lock is refused and preserved. For an existing config it atomically
replaces `<config>.skill-crib.bak` with the exact prior bytes before atomically
replacing the config. New config bytes are UTF-8 with LF line endings.

Install exits 0 on success, 1 for invalid arguments, a user pack or a
malformed or unsupported config, 4 if the host cannot receive required stdout,
5 for an unusable library, unsafe config or
backup path or local I/O failure, 7 for an internal error including a shipped
pack defect, and 130 on interruption.

## Embedding with `skill_crib.embed`

The embedding API is the versioned contract `EMBED_API_VERSION = 1`. Its public
exports are `SkillLibrary`, `ToolSpec`, `ToolCallResult` and
`EmbedInvalidParams`. `SkillLibrary` serves the same three tools and the same
result and error payloads as `serve`, without MCP, subprocesses or writes to
the library. It does not use the network. `tool_specs()` returns defensive
copies; mutating them does not mutate the library.

`ToolSpec` carries `canonical_name`, public `name`, `title`, `description`,
`input_schema` and MCP-shaped annotations. With `tool_names`, cross-references
to canonical tool names in descriptions and input schemas are replaced exactly
once by the public names. `tool_titles` and `tool_descriptions` override their
fields verbatim. Custom descriptions may be multiline: LF and TAB are accepted,
while empty or whitespace-only values, surrogates and every other Unicode
control or format character are constructor errors. Titles and names remain
single-line; titles may not be empty or whitespace-only, and names may not
contain whitespace. Unknown `tool_names` keys and colliding or invalid values
are constructor errors; invalid values are empty or contain whitespace,
control, format, line- or paragraph-separator, or surrogate characters.

`aliases` is accepted only in memory indexing mode. Keys are NFC-normalized,
must be exact skill ids in the path grammar and unique under Unicode case
folding. Values are sequences of nonempty, distinct Unicode-scalar phrases.
The mapping is copied at construction, so later mutation of the caller's object
does not affect search. Lexicon selections are tags or absolute `.json` paths;
a bare string or a relative path is not accepted. With `lexicons=()` the shipped
core packs apply, as in the CLI.

`scopes` accepts a sequence of scope strings with the same validation and
matching rules as the CLI; a bare string and an empty sequence are constructor
errors. Scopes filter memory and state search, read calls, and unavailable ids,
but never alter `ToolSpec.description`. `aliases_path` is an additional
keyword-only constructor input in memory and state modes. It must be an
absolute text path, may not be empty or contain NUL or a surrogate, and cannot
be combined with `aliases`. It replaces the state aliases file rather than
merging with it. In live memory mode its path and file metadata join the tree
fingerprint, so creation, edits, deletion, substitution, and repair are picked
up without restarting. A missing or invalid file is reported by
`startup_diagnostics()` and makes `search_skills` fail as
`library_unavailable` with `The aliases file cannot be used`; `read_skill` and
`read_skill_resource` continue to serve readable skills.

Memory mode never constructs `LibraryState` or resolves the state root.
`immutable=True` builds one warm snapshot; after it is built, `search_skills`
and repeated `read_skill` calls use no file-system access, while
`read_skill_resource` deliberately still reads the file from disk and enforces
containment. With `immutable=True`, `refresh()` immediately discards and rebuilds
the warm catalog/index snapshot. It also drops cached resource listings and the
once-per-instance omission reports; each skill's listing is warmed again by its
first `read_skill` after the refresh. `immutable=False`
follows added, removed and edited skills without an explicit refresh; unchanged
tree metadata reuses the parsed snapshot rather than reparsing YAML. Edits are
picked up through file type, size, mode, nanosecond modification and metadata-change
time, inode/device and symlink-target metadata, plus absolute external lexicon paths.

`index_mode="state"` uses the persisted search index. With `state_root` it uses
that root without touching the default registry. `immutable=True` and `aliases`
are invalid in state mode, and `state_root` is invalid in memory mode.
`refresh()` is a safe no-op in state mode.

`startup_diagnostics()` returns host-neutral strings in a fixed order: catalog
and built-in lexicon findings first, then state findings where applicable. No
line carries the CLI's `skill-crib:` prefix or tells the host to run the CLI.
Resource diagnostics likewise omit the transport prefix. With `log_line=None`,
no diagnostic is written anywhere, including `stderr`; otherwise each line is
passed exactly once per reporting instance to the callable, and exceptions
raised by that callable are swallowed.

Successful `call_tool` values are `ToolCallResult(is_error=False, payload=...)`;
`text` is the same payload as deterministic compact UTF-8 JSON with no NaN or
infinities. Invalid public tool names or invalid arguments raise
`EmbedInvalidParams` with fixed, non-echoing messages. Payload errors keep the
server's error codes and precedence. An unexpected exception is converted to
`internal_error`, names the public tool, is logged through the instance logger
and is never raised through `call_tool`.

`max_resource_bytes` applies only to the embedding facade. Its default is
4 MiB and it must be an `int` (not `bool`) at least 1. The direct resource
helpers keep the CLI default of exactly 1 MiB. A resource one byte over a
limit is reported with the byte count of that limit.

A `SkillLibrary` is safe to share across threads. Tool calls, start-up
diagnostics and refresh are serialized per instance, independent instances do
not share mutable reporting state, and the process-wide CLI omission-reporting
set is not used. A `ToolCallResult` or `ToolSpec` already returned is immutable
to later library activity because its payload containers are freshly
constructed and copied out.

## Exit codes

Every command exits with one of these codes and no other.

| Code | Meaning |
|---|---|
| 0 | success, nothing to report |
| 1 | invalid input: a malformed file, a schema violation (except a policy rule, below), a bad argument |
| 2 | refused by policy: a hard-blocked source path, an unowned destination, a missing opt-in |
| 3 | drift found — `check` only, and not an error |
| 4 | a remote or host failure, including authentication and rate limits, and a host that stops reading the server's output |
| 5 | stale or unusable local state: a corrupt index, a lock held by a live process |
| 6 | partial success: at least one source succeeded and at least one did not |
| 7 | internal error: a defect in the tool itself, reported with enough to file an issue |
| 130 | interrupted by the user |

**A source succeeds when the command leaves it in the state the command
promises for it, including the case where it was already in that state.** A
source that is not left in that state is refused or fails. As illustrations,
not as the rule: `build` applies the source or finds it up to date;
`build --dry-run` produces its manifest or finds the live one still current;
C8 leaves a removed source retained, released or removed, as asked. This
definition governs aggregation for `build`, including its primary modes.

**Importer exit precedence.** Among refusals and failures, take the first
applicable code in this order: **130 > 7 > 1 > 5 > 2 > 4**. For `build`,
130 and 7 take precedence over partial success. Otherwise, exit 6 if at least
one source succeeded and at least one did not. If no source succeeded and a
failure occurred, use the precedence above. An input-wide exit 1 stops the
run before any source can succeed. A run with no refusals or failures exits 0.

`check` reports one result per source and never exits 6. Any refusal or
failure takes precedence over its findings, in the same order. With no
refusal or failure, any `drift` or `not-imported` result gives 3. Otherwise
the exit is 0. "Importer commands and library locking" defines the statuses.

**The exit code is decided by the rule broken, not by the mechanism that
detected it.** A schema, a rule in `src/skill_crib/rules.py` and a step of a command
can each detect the same broken rule, and they must not give three codes. A
violation of a policy rule, one whose breaking the table names as refused by
policy (2), is exit 2 wherever it is detected. A schema violation in user
input is exit 1 unless its own rule assigns another code. The named policy
case is `source_path_policy` in
`contracts/sources.schema.json`: a hard-blocked source root, or a dotted
component without `dotted_source_path` true, is **2** whether `sources.json` is
refused by that schema, by `check_source_path`, or at the inventory step.
The `declaration` of a review manifest references the same definition.
It is the only schema rule that is a policy rule in this sense;
the others in `sources.schema.json` (a malformed `url`, a destination that is
absolute or traverses, a missing `destination`) are 1. **When one document
breaks both kinds, exit 1 wins:** a value is judged against policy only once it
is well-formed, so grammar and every other non-policy rule come first, and exit
2 is given only when the policy rule is the only rule broken. `source_path:
".."` fails the path grammar and, without the opt-in, the policy too: it is
**1**. The same holds for a `dotted_source_path` that is not a boolean, and for
a manifest validated as input whose `declaration` breaks the policy and also
any other rule of the manifest (a wrong `manifest_id`, an unsorted `exclude`).
No other pair of rules
collides in a way this does not settle: the policy reads only `source_path` and
`dotted_source_path`, the other policy-like refusals (C1, C2, C4 to C7, C11) are
decided from disk state after a well-formed declaration, and the lock is another
file with its own code (next sentence). A rule of another kind
also decides its own code. A lock file that fails its schema or whose
destinations overlap is C9, unusable local state, **5**. A persisted manifest
that cannot be read or decoded, or fails its schema or cross-rules, is also
unusable local state, **5** for that source. This includes a persisted
declaration that fails the embedded source-path policy. An intact manifest
that no longer describes the current input is an invalidation under "The
approval state machine". Stage 2 assigns exit 5 to unusable index or registry
state and exit 7 to a shipped language pack defect.

**Why the non-obvious codes exist.**

- **3** lets a schedule act on drift without treating it as breakage. A
  scheduler that alerts on any non-zero exit would page for a finding that is
  the whole purpose of `check`.
- **6** exists because the spec requires per-source results. One failed source
  must not turn into either a total success or a total failure.
- **7** exists because an unhandled Python exception exits 1, which would make
  a defect in the tool indistinguishable from bad input.

**Two constraints the implementation must meet, because Python's defaults
collide with this table.**

- **`argparse` exits 2 on a usage error**, which here means *refused by
  policy*. A bad argument is 1. The CLI must override that default, for
  example by subclassing `ArgumentParser` and overriding `error` to exit 1.
- **An unhandled exception exits 1.** The CLI must catch at its top level and
  exit 7.

**Further collisions found.** Checked by running Python 3.13 under `uv run` on
the development machine, and by running `git`.

- `sys.exit("message")` prints the message and exits **1**. Code must pass an
  integer from this table, never a string.
- A `git` subprocess exits **1** for an unknown subcommand and **128** for a
  fatal error such as an unreachable remote. A code taken from a subprocess
  must never be passed through as the tool's own exit code; the tool maps the
  failure to 4 or 7.
- `git diff` exits **1** when there are differences if it is given
  `--exit-code` or `--quiet`, or `--no-index` (measured with git on Windows;
  a plain `git diff` inside a repository exits 0). `check` is the command
  likely to run it, and its "differences found" must become **3**, never
  pass through as 1.
- `pytest`, if a command ever shells out to it, uses 1 to 6 with meanings that
  differ from this table (measured: pytest 9.1.1 as installed here defines 1
  tests failed, 2 interrupted, 3 internal error, 4 usage error, 5 no tests
  collected and 6 `MAX_WARNINGS_ERROR`, which would read as partial success).
  The same applies to the exit code of any dependency: map it, never forward
  it.
- Signals: a review measured a self-sent SIGINT exiting **2** on this Windows
  machine, not 128 plus the signal number. How a platform reports a death by
  signal varies and is not relied on; see 130 below.
- Not measured, from documented behaviour: on Windows a C-runtime `abort()`
  exits **3**, which would read as drift.

**Interrupt.** None of 0 to 7 fits a user pressing Ctrl-C, so the table has a
row 130. The top-level handler sets it **explicitly** on `KeyboardInterrupt`,
on every platform, following the POSIX convention (128 plus SIGINT). It is
never left to how the platform reports a signal death.

## Importer commands and library locking

Step 5 defines the Stage 3 v1 CLI. Both
`skill-crib build --library <dir> --sources <file>` and
`skill-crib check --library <dir> --sources <file>` require the two flags.
The registry supplies no default for the library. `check` accepts no importer
mode flags; `--json` changes only the encoding of its output.

| Primary mode of `build` | Permitted modifiers |
|---|---|
| default (no primary flag) | `--no-review` and `--keep`, alone or together |
| `--dry-run` | none |
| `--approve <manifest_id>` | optional `--by <label>` |

Default build applies the approved live manifest, or applies it without
approval with `--no-review`. It writes to a free destination or updates
unchanged paths already owned by that source. Ownership conflicts follow the
default refusals in the conflict table without override flags.

Choose at most one primary flag. Repeating a flag that selects a single
manifest is a usage error, including when both arguments are identical.
Combinations outside the table give exit 1. `--discard`, `--replay`,
`--adopt`, `--relocate`, `--release` and `--remove` are deferred beyond
Step 5 and give a usage error (exit 1) in v1. Their semantics below describe
deferred operations. The provenance and journal operation formats in
`lock.schema.json` and `intent-journal.schema.json` remain compatible.

### Preflight and refusal order

Any exit 1 leaves the library and the state root untouched. Before any
write, including creation of directories and lock files, validate arguments
and the flag matrix, then parse and validate all of `sources.json` and check
C3. The `sources.declaration-not-text` cross-rule rejects lone surrogates
(Unicode category `Cs`) in `id`, `url`, `ref`, `source_path`,
`destination` and every item of `exclude`. This is a non-policy error,
giving exit 1 before creating `library.lock` or writing anything. A
non-policy error in any source entry refuses the whole file. A
`source_path_policy` refusal applies to its source only. If both kinds occur
in one file, the non-policy error or C3 refuses the entire invocation with
exit 1. Policy refusals are carried forward as per-source results.

Use reads only for the remaining preflight checks. For any writing `build`
mode, detect C9 before per-source policy checks or reporting their refusals.
Dry-run can continue with an unusable ownership lock. `--approve` requires
a live manifest with the requested id. Its absence gives 1. If state damage
prevents determining absence, report the local-state error with 5. A found
manifest still has to pass the approval checks below.

Once preflight succeeds, acquire the writer's library lock where required.
Revalidate the read-only observations that a write depends on, then perform
the ownership and recovery checks. If a concurrent change invalidates
preflight after lock or directory creation has begun, refuse with exit 5
before touching the tree or publishing source state. An input error found
before any writes still gives exit 1.

### The library lock

`build` (including `--dry-run`), `index` and library pruning first acquire
the stable, empty `<state_root>/libraries/.lock-<key>` and then the inner
`<state_root>/libraries/<key>/library.lock`. The outer lock keeps ownership
of the key while the inner lock is closed and the directory is renamed.
Use an exclusive OS lock with `fcntl.flock` on POSIX or `msvcrt.locking` on Windows. Open with
`O_NOFOLLOW` where available and verify the opened file is a regular file.
On Windows reject links and junctions, and use the same byte range for each
participant. Preserve the file's identity so every holder and waiter locks
the same file. Retry contention with a backoff of 50–250 ms, for at most
10 seconds in total. If it still cannot be acquired, exit 5. An unusable lock
path also gives exit 5. Acquire the per-key locks before `config.lock`.

After acquisition, write diagnostic holder metadata only to the inner lock,
conforming to
`contracts/library-lock.schema.json`. Its command is one of the fixed
labels in the schema. Its optional PID is diagnostic only. Metadata contains
no username, hostname, arguments or absolute paths. Only the OS lock tells
whether a holder is live. A stale or unreadable holder record cannot prove
contention. `check` reads state without creating or updating the lock file.
When an unfinished journal needs classification, use the OS lock on the
existing file to distinguish an interruption from a live writer. A live
writer that still holds the lock at the end of the wait gives the usual
lock-contention exit 5.

### Multi-source check

After preflight, `check` reports each declared source independently. A
file-wide refusal ends the command. For a source with a recorded import,
resolve the declared remote ref and compare the result to the last imported
revision in the lock. A source with usable local state and no recorded import
has status `not-imported`.

| Status | Meaning |
|---|---|
| `up-to-date` | The resolved revision matches the recorded import. |
| `drift` | The resolved revision differs from the recorded import. |
| `not-imported` | There is no recorded import, including a source that has only been adopted. |
| `refused-policy` | A policy check refused the source. |
| `remote-error` | The remote step failed. |
| `local-state-error` | Required local tool state is unusable for this source. |

With `--json`, stdout is exactly one compact UTF-8 JSON line ending in LF,
while stderr is unchanged. The object contains `schema_version` 1, the
aggregate `exit_code`, per-source `sources` outcomes, and `errors` (the stderr
lines). Plain unfinished C10 journal notices are written only to plain stdout
and are not emitted in `--json` mode. Each source entry contains `id`,
`status`, and `exit_code`; it includes non-empty `detail`, `locked_revision`
when an imported source is checked against its remote (`up-to-date`, `drift`,
or imported `remote-error`), and `remote_revision` when the declared remote
ref was resolved. Entries are in result order. Plain per-source stdout remains
the default. An interrupted run writes no JSON stdout. Loss of stdout changes
an otherwise successful or drift-only exit 0 or 3 to 4, without outranking
input, policy, remote, local-state, internal, or interruption exits.

Apply the aggregation under "Exit codes" to those results. `check` leaves
the library, ownership lock, review material and manifests untouched.

## Ownership conflicts

Contracts: `contracts/lock.schema.json`, `contracts/sources.schema.json`.

The library contract says a destination is exclusive, that the lock records
every path a build wrote with its hash, and that a path which has changed is
reported, not deleted. This section turns that into a decision for every
situation a build can meet. The two words used below mean this:

- **Acts on.** A build acts on a path when it writes it, replaces it or deletes
  it.
- **Conflict.** A build meets a conflict when it would act on something on disk
  that differs from what the lock says the tool left there, or on a destination
  the lock does not give to that source.

That is the rule. The rows below are what it yields, and the derivation says
why the list is complete.

**The default is refusal, per source and total.**

- A refused source is refused whole. The build checks every path of the source
  before it writes the first, so a refusal writes nothing. A crash after writing
  has begun is a different matter, covered by the recovery properties in the
  intent journal below.
- One refusal names every conflict of that source, not the first one found, so
  the person fixes them in one pass.
- A refusal for one source leaves the others eligible. C9 refuses every
  source in modes that require ownership state. See "The intent journal"
  for recovery after an interruption.
- "Exit codes" defines success, partial success and precedence across sources.

**Messages** name paths relative to the library root, never absolute, as the
MCP surface and the collision rule already require. A message states the
source, the path or destination, and why it is refused. Example: `refused:
source example-source: destination "vendor/example" exists and is not owned by
it`.

**Two files are called a lock.** In this section "the lock file" is
`sources.lock.json`. The "library lock" of the concurrency rules is the one
held while a run writes; exit code 5 in the table above names the second. Every
operation below that writes takes the library lock.

### How the cases were derived

A conflict is a combination of three states: the destination on disk, each path
under it relative to the lock file, and the source declaration.

- **Destination on disk:** absent; present and owned by this source; present
  and owned by another source; present and unowned.
- **Each path under it, relative to the lock file:** unchanged; modified;
  deleted by the user (in the lock file, missing on disk); added by the user
  (on disk, not in the lock file); never recorded (every path under a
  destination the lock file does not give to this source).
- **Source declaration:** unchanged; destination changed; removed; added (not
  in the lock file).

**A declaration always names its destination.** `destination` is required in
`sources.json`: no contract states a default, and the lock and the review
manifest each require one. The tool does not invent where a user's skills land,
so a declaration without one is a malformed file (exit 1) and is not one of the
cells below.

**Overlap is a fourth check, on names, not on disk.** Whether a declared
destination is equal to, inside, or around another source's destination
(recorded in the lock file, retained sources included) depends only on the two
names and the collision rules, never on whether the destination exists. So it
is evaluated first, for every cell of the matrix below, and it is C2 wherever it
holds. A new `vendor/new` under another source's owned `vendor` is C2 although
`vendor/new` is absent. The matrix columns then classify only what is on disk at
the destination once the name check has passed.

**Non-regular destinations and ancestors are a fifth check.** Check the
destination and ancestors before writing or traversing. C11 permits a planned
conversion of an owned regular file to a directory under the conditions below.

Destination against declaration gives sixteen cells. Where each goes, after the
name check and C11 have passed:

| Declaration | Destination absent | Owned by this source | Owned by another source | Present, unowned |
|---|---|---|---|---|
| unchanged | C5 if the lock file records any owned path, otherwise no conflict | path by path, below | cannot occur; a lock file in which two sources overlap is unreadable, C9 | cannot occur; a destination the lock file records is owned by definition |
| destination changed | C7 | C7: the new destination lies in or around the source's own old tree, and relocate refuses it | C2 (found by the name check) | C7: refused, and relocate refuses it too |
| removed | C8, whatever is on disk: the recorded destination is still owned by the removed source | C8 | cannot occur | cannot occur |
| added | no conflict | cannot occur; there is no lock entry to own it | C2 (found by the name check) | C1 |

"Owned by another source" is decided by the name check, not by looking at the
disk, so in the C2 cells the destination need not exist.

Paths matter only in the cell where the destination is owned by this source and
the declaration is unchanged, because it is the only cell in which the build
acts on individual paths that the lock file has an opinion about. There:

| Path state | Build would act on it? | Result |
|---|---|---|
| unchanged | yes, replaces or deletes it | no conflict; this is the ordinary rebuild |
| modified | yes, however the incoming tree treats it: overwrites it, or deletes it because upstream dropped it | C4 |
| deleted by the user | only if the incoming selection contains the path | C5 if it does; if it does not, there is nothing to override, no conflict, and the path leaves the lock file's record |
| added by the user, and an incoming path is at that location | yes, overwrites it | C6 |
| added by the user, no incoming path at that location | no | not a conflict; see below |
| never recorded | not applicable inside an owned destination | collapses into the destination-level rows C1 and C2 |

**Which combinations collapse, and why.** The four cells of the removed row
collapse into one row, because a removed
source has no declaration to compare and its recorded destination is owned by
it regardless of what is on disk. Every path state under a destination that is
not this source's collapses into the destination-level refusal, because the
refusal is decided before any path is looked at and a per-path listing would
add nothing the person can act on. A lost or unreadable lock file collapses
every cell into one row, because no cell can be evaluated without it. An
unowned file that obstructs a required directory is C11. C6 covers the
remaining collisions with user-added paths once C11 passes.

**A path is unchanged only if it is a regular file with the recorded hash and
the recorded mode.** An owned path is always a regular file, mode `100644` or
`100755`: the lock file records that mode and the hash of its content, and the
tool never writes anything else than a regular file. A path replaced by a link,
a junction or a directory is modified even where the link resolves to bytes
with the recorded hash. A changed executable bit is a changed mode and so is a
modification. How a file system that has no executable bit reports a mode is
Stage 3's to settle; this section only says that the recorded mode is compared.

**A path the user added and the build does not act on is not a conflict.** The
build neither overwrites nor deletes it and does not record it as owned. The
build's report names such paths as left in place, so that a rebuild that is
"byte-identical" is not read as covering them. It is left in place when a
removal (C8) or an owned directory is emptied: a directory that still holds a
path the tool does not own is not deleted.

### The conflict table

The Default column governs Step 5. The Resolution column describes deferred
flags where named.

| # | Situation | Default | Resolution | Exit |
|---|---|---|---|---|
| C1 | The source's destination exists and no source owns it (this includes a source that is new to the lock file) | refuse the source before writing anything; the message names the destination | `--adopt`: record the regular files under the existing tree as owned, at their current hashes and modes (see what adoption does, below) | 2 |
| C2 | The destination is owned by another source, or is equal to, inside, or around another source's destination (under the collision rules of the library contract), whether or not it exists on disk | refuse the source | none. A destination is exclusive, so adoption is not offered. Change the declaration, or release or remove the other source first | 2 |
| C3 | `sources.json` itself is contradictory: two entries with one id, or two entries whose destinations are equal, nested or colliding | refuse the whole build; no source succeeds, because a file whose ownership claims contradict each other has no defensible partial reading | edit `sources.json` | 1 |
| C4 | An owned path was modified since the last build | refuse the source, name every modified path | `--discard`: overwrite (or delete) the named paths. `--adopt`: re-record them at their current hashes and modes, as adopted | 2 |
| C5 | An owned path was deleted by the user and the incoming selection contains it. A wholly deleted tree is this row, named once as the destination | refuse the source, name every deleted path | `--discard`: recreate the paths. `--adopt`: record the tree as it is, which drops the deleted paths from the lock file | 2 |
| C6 | Upstream adds a path where the user created something that the lock file does not record | refuse the source, name every such path | as C4 | 2 |
| C7 | The declared destination differs from the destination the lock file records | refuse; nothing is built at the new destination and the old tree is untouched | `--relocate`: move the owned tree to the new destination and rewrite the lock file. Relocate needs the new destination to be absent, not nested with the old one and not overlapping another source's; otherwise it refuses with the C1 or C2 message | 2 |
| C8 | A source recorded in the lock file is no longer in `sources.json` | ownership retained, nothing built for it, nothing deleted. The report names the retained source. This is the one row whose default is not a refusal, because nothing is written; the source's destination stays reserved, so a destination clash with it is C2 | `--release`: drop the lock entry, leave the files in place, which then are unowned content. `--remove`: delete the owned tree. Remove deletes only owned paths that are unchanged; if any is modified or deleted it is refused as C4 and needs `--discard` as well | 0 for the retained state; 2 for a refused `--remove` |
| C9 | `sources.lock.json` is missing and `lock.published` exists, or the lock file cannot be read, fails validation or holds two overlapping destinations | refuse every source before writing the ownership state or tree. Dry-run continues without ownership state | `--adopt` for each source, one at a time, never for all at once. An unreadable ownership lock file is moved aside before adoption writes a new file | 5 for commands that require ownership state |
| C10 | An operation was interrupted: the intent journal has an entry without completion | a writing build recovers it per source; dry-run and check report it | see the journal below | 5 for an unresolved source on a writing build, as detailed below. A live lock holder is the separate lock-contention case |
| C11 | A present destination or required ancestor below the library root fails both the real-directory requirement and the owned-file exception below | refuse the source, naming the path; nothing is traversed or written. This includes an unowned file at the destination | restore a real directory or change the declaration | 2 |

**C11 exception for an owned regular file.** A required directory can
replace a regular file owned by the same source if the file matches the
recorded hash and mode. The deferred `--discard` can override that condition.
The same operation must plan a `delete` for that file and remove it before creating
the directory and writing anything beneath it. A symlink, junction or
unowned file at a required directory remains C11 with exit 2.

Rows C1 to C7, C9 and C11 refuse. C8 and C10 are described in their rows. Rows C4, C5 and
C6 are resolved together: `--discard` or `--adopt` acts on the whole source, not
on chosen paths, because a choice per path is a partial application. `--discard`
is not a resolution for C1, C2 or C9: those are refused because the tool does
not own the tree, and overwriting a tree it does not own is what the destination
rule exists to prevent.

The exit codes are all from the table above. C1, C2, C4 to C7, C11 and C8's
refused form are refusals by policy (2). C3 is a malformed file (1). C9 and C10 are
unusable local state (5). C8's retained state exits 0: the table's wording is
"success, nothing to report", and the build does report the retained source in
its output, so the fit is imperfect; no other code fits a state that is
deliberate and harmless.

**What the resolutions do, exactly.**

- `--adopt <source-id>` records the tree at the declared destination as owned by
  that source: each regular file under it, with its current hash and its mode
  (`100755` if the file's executable bit is set, otherwise `100644`). Every path
  it records has `origin` `"adopted"` in the lock, where a path the tool wrote
  from a manifest has `"imported"`. It writes nothing to the library. A
  directory is implied by the files under it. An empty directory is not
  recorded, by decision, and is left alone. A link or any other non-regular
  entry is not recorded and is not followed; the report names it, and it is
  treated afterwards as a path the user added (left in place, and C6 or C11 if a
  later build meets it in its way). The lock schema refuses modes `120000` and
  `160000` in an owned path, since the tool writes no link and no submodule.
  What adoption does to the lock entry depends on whether the source has one.
  A source the lock file does not have becomes an entry with `provenance`
  `"adopted"`: it carries no `revision`, `resolved_from`, `imported_at` or
  `review`, since no revision was resolved, nothing was imported and no manifest
  was applied, and every owned path has origin `"adopted"`. A source the lock
  file already has as `"imported"` stays `"imported"` and keeps those fields;
  `--adopt` after a modification (C4) re-records only the paths it is applied
  to, at their current hash and mode, with origin `"adopted"`, and a path that
  was unchanged keeps the record it had. So the entry then reads: the source is
  imported, those paths are adopted.
  Consequence, stated so it is not a surprise: the paths are then owned
  and unchanged, so the next build that writes them replaces them with the
  approved bytes without asking again. Adoption accepts that; it does not keep
  the user's version, and `origin` is a record, not a request to keep a path.
- `--discard <source-id>` lets the build act on the paths named in the refusal.
  It overrides the refusal for those paths only. Approval remains subject to
  "The approval state machine", including the explicit `--no-review` option.
  After completion the discarded bytes are gone, and the message says so.
- `--relocate <source-id>` moves each owned path that is present, and changes
  nothing else. It records no new hashes, so a path that was modified before the
  move is still reported as modified afterwards. User-added paths are not owned
  and are left where they are. A relocation that would go under or around its
  own old tree is refused.
- `--release <source-id>` and `--remove <source-id>` name the source by id
  because it is no longer in `sources.json`. `--remove` deletes a directory only
  if it is an ancestor of a removed owned path and is empty once they are gone;
  the lock cannot say which directories the tool created, so this is the
  conservative reading.

Renaming a source's id in `sources.json` is a removal (C8) of the old id plus
an addition that meets the old tree as C2. The tool has no rename operation. The
way through is `--release` on the old id, then `--adopt` on the new one.
This sequence is deferred beyond Step 5.

These are options of `build`. Which command carries them is not stated by the
spec; they are written here as `build` options, one source per invocation.

**Order of checks.** C3 is part of the read-only preflight. The first check
that fails ends the checks that depend on it. After preflight the ownership
order is the lock file (C9), the journal (C10), the overlap of names (C2),
non-regular directories (C11), the declaration against
the lock file (C7, C8), the destination on disk (C1), the paths (C4, C5, C6).
Within the paths step every conflict is collected before anything is reported.

**First lock publication.** Hold `library.lock` across both steps. First
publish `sources.lock.json` atomically with `os.replace`. Then create
`<state_root>/libraries/<key>/lock.published` atomically with a separate
`os.replace`. The marker follows `contracts/lock-published.schema.json`
and records the first publication time. Flush each temporary file before
replacement and fsync its parent directory after replacement on POSIX.

- A crash before the first replacement leaves both files absent. The
  library has no previous ownership lock.
- A crash between the replacements can leave a valid ownership lock
  without a marker. The next writing command that uses ownership state,
  including the deferred `build --adopt`, revalidates the existing lock under
  `library.lock`, fsyncs the ownership file's parent directory on POSIX, and
  backfills the marker before starting the requested
  operation. Use the existing lock file's modification time in UTC for
  this backfill. Dry-run and check leave the pair as found.
- Later publications preserve the marker, including when the ownership lock
  reaches zero entries. An existing marker with a missing ownership lock
  is C9. An unreadable or invalid marker is unusable local state for a
  command that requires ownership state.

**Two sources swapping destinations** are each a C7 and each overlap the other's
recorded destination. C2 is checked before C7, so each is reported as C2. That
is the useful report: `--relocate` would be refused for both, since the target
is owned by the other. The way through is a move by way of a third destination,
one relocation at a time.

**`build --dry-run`** reads the library and reports the conflicts it can
determine. C9 does not block manifest production. With an unusable
`sources.lock.json` or publication marker, continue without ownership state
and optionally warn on stderr. Report only conflicts that can be established
without that state. Input and source-path policy refusals still apply. The
exit code follows manifest production, with success defined under "Exit
codes".

### The intent journal

**The operations.** Build, including build with `--discard`, `--relocate`
and `--remove` record intent before the first tree write. The journal tracks
progress through preparation, writing, publication and completion. Rollback
updates the same entry. `--adopt` and `--release` change ownership by replacing
the lock file in one step and need no entry. A crash leaves the file either
as before or as intended. Neither named case of the
first property below can arise for them, since they touch no tree and keep no
before-image.

**Storage and validation.** Use
`<state_root>/libraries/<key>/journal/src-<source_id>.json` for the single
entry per source and `journal/src-<source_id>.before/<sha256>` under the
same library state directory for the saved bytes. The `src-` prefix
protects against reserved Windows names. Create the journal and before-image
directories with mode `0700` and their files with mode `0600` on POSIX.
The reader and writer enforce a maximum of 16 MiB (16 777 216 bytes) for
the serialized UTF-8 journal. An oversized entry, an unreadable or invalid
entry, or a mismatch between the recorded source and the filename is
unusable local state for that source, exit 5.

`contracts/intent-journal.schema.json` defines version 1, the UUID4 hex
operation id, the five phases and the file states in each planned write.
Paths are relative to the operation's destination. On relocate, resolve
the same path under `source_destination` for the old location and under
`destination` for the new location. For a move, `expected_before` describes
the old location and `expected_after` the new one. The new location starts
absent, the old location ends absent, and the bytes and mode are preserved.
Create records absent before and present after, replace records both, and
delete records present before and absent after. Capture the actual file
mode and SHA-256 before the write, including a file about to be discarded.
Before-image records identify each replaced or deleted file by its path
and matching pre-write state. Equal digests can share one saved byte
sequence even when the paths or modes differ. A move can also record an
image matching the planned pre-write state.

Before creating any directories, list the directories this operation plans
to create in `created_directories`. Use library-root-relative paths so the
list can include the destination itself and any new ancestors. For build
and relocate, each listed directory must be a strict component ancestor
of at least one planned `create`, `replace` or `move` file resolved
under `destination`, with exactly the spelling used by that path. The
library's collision key still determines whether listed directories
collide. List parents before their descendants. Use an empty list if the
operation creates none. Remove always records an empty list.

The cross-rules in `src/skill_crib/rules.py` enforce unique planned paths
and created directories under the library's collision key, matching
before-image records, disjoint relocation destinations and Unicode scalar
text for all paths. In each of the before and after states, no file path
may be a component-prefix of another file path in that state. For example,
`A` and `a/child` cannot both be files before the operation or both after
it. The check considers each state separately.

A build records its manifest digest and the discard flag. A remove records
the discard flag and a null manifest id. A relocate records both destinations
and a null manifest id. Optional `recovery` is only valid in `rolling_back`.
Its `restored_paths` and `removed_paths` record completed rollback steps
using the path spelling from `planned_writes`. Paths must be unique by the
collision key within each list. `restored_paths` accepts only `replace`,
`delete` and the source side of `move`. `removed_paths` accepts only
`create` and the destination side of `move`. A move can occur in both lists
because the paths name different physical locations. Recovery verifies
the filesystem when resuming.

**Interrupted or live.** Classify an entry without completion by the OS
lock on `library.lock`. While another process holds it the operation is
in progress. After obtaining the lock, read the record again before
treating an unfinished operation as interrupted. Holder metadata and
PIDs play no part in the decision. `doctor` reports an interrupted entry
and changes nothing.

**What "before" and "intended" mean for each operation.**

| Operation | Wholly as before | Wholly as intended |
|---|---|---|
| build, `--discard` | the tree immediately before the operation, including pre-existing empty directories, and the prior lock entry | the incoming tree at the destination with the new lock entry |
| `--relocate` | the tree at the old destination, the old entry | the tree at the new destination, the new entry |
| `--remove` | the tree and its entry | the owned files gone, the entry gone |

Roll back is not in this table because it is not an operation with two
outcomes. It is the recovery of another operation, and it has exactly one
outcome: completion, which is the interrupted operation's "wholly as before".
A crash during roll back therefore leaves the interrupted operation's entry as
the thing recovery finds, and recovery reruns the roll back until that outcome
is reached, except in the two named cases of the first property (a third-party
change to the source's tree or ownership record during the interruption, or lost or damaged
before-images). In those cases the source is refused with exit 5 and neither
outcome is claimed.

**The properties.**

1. **Two outcomes, except in two named cases.** After any crash and the recovery
   that follows, the source's tree and its lock entry are either wholly as
   before or wholly as intended. Never a mixture. The two cases in which this is
   not claimed, and in which recovery refuses the source with exit 5 naming the
   paths and claims neither outcome, are these:
   - **Named Case 1. A third party changed the source's tree or ownership
     record during the interruption.** Recovery identifies an unexpected
     state by hash and preserves what it finds. Publishing a different
     source leaves this source's ownership record unchanged.
   - **The before-images are lost or damaged** (property 2).
2. **Nothing is destroyed before its replacement is durable.** No owned file,
   and no directory holding one, is deleted or overwritten until what replaces
   it, including its lock entry, is durably recorded. Until then the tool keeps
   what is replaced, under the state root, as a before-image. Once the operation
   is complete the before-image may be dropped; what `--discard` removed is not
   kept afterwards, and its message says so. If the before-images are lost or
   damaged, which the state root's own damage can cause, the tool refuses the
   source with exit 5 and never proceeds by guessing: the second named case of
   the first property.
3. **Recovery is idempotent.** Running recovery twice, or crashing during it and
   running it again, reaches the same outcome as running it once. In the two
   named cases that outcome is the exit 5 refusal, reached the same way each
   time.
4. **Publication is one step per source.** A source is published when the lock
   file is replaced with that source's entry updated and every other source's
   entry as it was. That single replacement is the publication point. The spec
   asks that library content, lock and index become current together. This
   section gives less, on purpose, and says so: content is written before
   the publication point, and the index, a derived file, is rebuilt after it. A
   reader who does not hold the library lock can see new content before the lock
   file changes, and a lock file that is ahead of the index between the two.
   The hash guard discards stale index entries. Search uses the live name and
   description of changed and newly discovered skills. The window is
   visible to readers. Property 3 applies to the state after recovery.

   **This contradicts the spec, and Task 10 amends it.** The spec, in
   "Concurrency, and what a generation means", says "library content, lock and
   index become current together or not at all", and that a reader never sees a
   new index against old content. The libraries the tool serves are arbitrary
   directories while the lock and index live in the state root, so no single
   rename can commit both, and hand-written content in the same directory rules
   out swapping the whole library. What the spec should say instead: each source
   is published by one replacement of the lock file; its content is written
   before that point and the index is rebuilt after it; after any crash the
   source's tree and lock entry are wholly as before or wholly as intended,
   outside the two named cases; and a reader that does not hold the library lock
   may meet content ahead of the lock, or the lock ahead of the index, in the
   window. The index hash guard covers only the `SKILL.md` an entry describes.

   **Content guard during publication.** An index entry holds the SHA-256
   of the one `SKILL.md` it describes. Resource reads have no hash guard
   during the publication window. They can see old or new bytes and an
   inconsistent set across multiple files. Q38 accepts this limit of D2's
   trusted local library model. The index schema keeps its per-`SKILL.md`
   guard.

   **The whole Concurrency section, sentence by sentence.** So that the
   amendment is shown complete, this is every sentence of the spec's
   "Concurrency, and what a generation means", and what happens to each:

   | Spec sentence, in substance | Disposition | What it becomes |
   |---|---|---|
   | Two builds into one library, a build while a server is reading, an index rebuilt against a moved library: none is exotic, and hash-guarded entries do not solve them | kept | |
   | An entry's hash proves one entry matches one file; it says nothing about whether one request saw a consistent library | kept | sharpened by the paragraph above: the file is the `SKILL.md` only |
   | One lock per library, held across a build, an index rebuild or a prune, with a timeout and a recorded holder | kept | this is the library lock used throughout this section |
   | A generation is published atomically: content, lock and index become current together or not at all | replaced | each source is published by one replacement of the lock file; content before it, index after it; wholly before or wholly intended after any crash, outside the two named cases |
   | A reader never observes a new index against old content | replaced | a reader without the library lock may meet content ahead of the lock, or the lock ahead of the index; the hash guard makes a stale `SKILL.md` entry ignored, and nothing guards resource files |
   | Readers do not hold the lock | kept | |
   | `serve` reads the current generation and detects a change rather than blocking a writer | replaced in part | `serve` reads the library as it is and never blocks a writer (kept); there is no generation to read, and the change it detects is a `SKILL.md` whose hash no longer matches its entry |
   | A request that spans a generation change is answered from one generation or retried, never from two | replaced | Stage 2 search uses the per-skill hash guard and live fallback. Readers can see changes within the window above and do not retry |
   | On Windows a file open for reading cannot be replaced | kept | property 6, measured on this project |
   | so publication must be designed around rename of a directory rather than in-place overwrite | replaced | publication is the replacement of the lock file; the mechanism that writes content is Stage 3's choice under the recovery properties and must survive files held open (property 6); a directory rename is one mechanism, usable only where the whole directory belongs to the tool |

   Nothing in the section is left unclassified. The heading itself is not
   affected.
5. **Sources are independent.** A build over several sources publishes each on
   its own. A crash after source A is published and during source B leaves A
   published and B recovered to one of its two outcomes (or refused in one of
   the two named cases).
6. **A refused rename is a crash point.** So is an interrupt: the user's Ctrl-C
   (exit 130) or any signal during a write is a crash like any other, and the
   recovery properties apply to it in the same way. On Windows a file held open by another
   process cannot be replaced or deleted, and a directory containing one cannot
   be renamed. A running server reading the library is such a process; this was
   measured on this project. Stage 3's mechanism must survive it, by retrying,
   by refusing with exit 5 while a file is held, or otherwise, and a failed
   rename anywhere is treated like any other crash point.

**Defaults.** Where recovery has a choice, the outcome for each operation and
its reason:

| Operation | Default when unpublished | Reason |
|---|---|---|
| build, `--discard` | roll back | It writes nothing new and needs neither the network nor an approval that may since have been invalidated; it returns to a state the person had already accepted (outside the two named cases, where the source is refused with exit 5). After it, an ordinary build of the same approved manifest does the work under every check. |
| `--relocate` | roll back | Moving back is as cheap as moving on, and the declaration may have changed since. |
| `--remove` | roll back | Deleting is the one act that cannot be undone after completion; finishing it loses nothing by waiting. |

A roll back that is itself interrupted is finished, never abandoned, outside
the two named cases: stopping midway is the mixture the first property forbids.
In a named case it is stopped by the exit 5 refusal, with the paths named.

After removing the files created by the operation or moved to the new
destination, walk `created_directories` in reverse order. Remove only listed
directories that are empty. Missing listed directories need no action.
Pre-existing empty directories stay in place. Remove a listed empty
directory before restoring a file that previously occupied that path.

When a plan deletes a file and writes a file beneath its former path,
`created_directories` must include the directory that replaces the deleted
file and every intervening directory down to the new file's parent. These
directories could only have been created after the old file was removed.
Detect this transition using the collision key so it also covers
case-insensitive filesystems. Use the same exact spelling for the deleted
file, its replacement directory and the matching prefix of every new path
under it.

**Ownership record verification during recovery.** In the `prepared`
entry, record the SHA-256 of the source's prior ownership record as
`previous_lock_entry_sha256` and that of its intended record as
`expected_lock_entry_sha256`. Select the record in
`sources.lock.json` by matching its `id` to the journal's `source`.
Hash the entire record as UTF-8 JSON serialized with
`sort_keys=True, separators=(",", ":"), ensure_ascii=False`.
An absent record is represented by `null`.

The digests must differ. A build can have no prior record, even if other
sources are already in the lock. Remove and relocate require a prior
record. Only remove sets the expected value to `null`. Build and relocate
require an expected record. A repeated `build --discard` records a new
`imported_at` that differs from the prior one, even when the
`manifest_id` is unchanged.

Under `library.lock`, look up and hash the current source record before
resuming `writing`, `published` or `rolling_back`. Apply C9 first if
the lock cannot be read or validated. A missing lock that passes C9 has no
source record. An ambiguous lookup or a record that cannot be serialized
as canonical UTF-8 is unusable local state with exit 5.

| Phase | Current source record | Recovery |
|---|---|---|
| `writing` | Matches `expected_lock_entry_sha256` | Publication happened. Record `published`, verify the tree and close to `completed` if it agrees. |
| `writing` | Matches `previous_lock_entry_sha256` | Record `rolling_back` before undoing writes. An eligible explicit replay can publish the operation instead. |
| `published` | Matches `expected_lock_entry_sha256` | Verify the tree and close to `completed` if it agrees. |
| `rolling_back` | Matches `previous_lock_entry_sha256` | Resume rollback and close to `completed` once the prior tree is restored. |

Any other comparison is Named Case 1. Exit 5 for the source and preserve
the lock, tree and journal. A third-party change on disk still gives
Named Case 1 when the ownership record matches. A normal publication
for source B can change the lock file while recovery for source A is
pending. It preserves A's record and therefore A's digest.

**The ruling on the next `build`.** After preflight, an ordinary writing
build rolls back each recoverable unpublished operation and closes each
published one, reporting each result before proceeding. In a named case
it refuses only that source with exit 5. The other sources proceed under
the aggregation in "Exit codes". C9 is a file-wide refusal for modes
that require ownership state.
`build --dry-run` and `check` report unfinished journals and continue
without rolling them back, replaying them or refusing on C10. Invalid
journal data and lock contention retain their own exit 5 rules.

**Explicit replay (deferred beyond Step 5).** `build --replay <source-id>`
selects that source's unfinished operation instead of running automatic
rollback on it. Replay
can finish an unpublished build in `prepared` or `writing` when its
manifest still recomputes to the journal's id, its approval remains valid
and the fetched bytes verify. An operation of another kind, a published
operation, a rollback already begun, or a missing or invalidated approval
refuses replay with exit 2. The same code applies when the current manifest
has been replaced or when fetched bytes fail hash verification. Unusable
local state, including a damaged persisted manifest, unavailable fetched
material required for replay, or either named recovery case, gives exit 5.
An absent or completed journal is the preflight exit 1. Replay preserves
verification of the planned file states, and `--keep` allows retention of
review material after successful replay.

**Crash points.** Each cell is the outcome that recovery produces, named as in
the first table of this section; "before" is the default. **Outside the two
named cases of the first property, every cell lands on one of the two
outcomes.** Inside them the cell is not claimed and the result is exit 5.

| Crash falls | build, `--discard` | `--relocate` | `--remove` |
|---|---|---|---|
| before the journal entry | before: nothing was written | before | before |
| after the entry, before any write | before | before | before |
| during writes | before: new files deleted, created empty directories removed, overwritten paths restored from before-images | before: moved paths moved back, created empty directories removed | before: removed files restored from before-images |
| after writes, before publication | before, as above; intended only by eligible explicit replay | before | before |
| after publication, before completion is recorded | intended: closed | intended: closed | intended: closed |
| during recovery | the same outcome recovery was heading for, by the third property | same | same |

Every "before" and "intended" cell above holds outside the two named cases only.

**A crash during roll back.** Roll back has one outcome, completion, which is
the interrupted operation's "before". Outside the two named cases every point
lands on it once recovery reruns; the interrupted operation's entry is what
recovery finds each time.

| Crash falls during roll back | Recovery then produces |
|---|---|
| before the roll back is recorded as begun | the interrupted operation's before: roll back runs from its start |
| while its writes are being made | the interrupted operation's before: roll back reruns, skipping what is already restored |
| after its writes, before it is recorded complete | the interrupted operation's before: recovery verifies the disk and records completion |
| during the rerun itself | the interrupted operation's before: the same rerun again |

Neither table holds in the two named cases, and each ends in exit 5 with the
paths named, claiming neither outcome:

- a third party changed the source's tree or ownership record during the
  interruption, detected by hash. Recovery preserves what it finds;
- the before-images are missing or damaged.

## The lock's three reports

Contract: `contracts/lock.schema.json`.

Each source's `imported_skill_count` is an integer from 0 through 20,000,
bounded by the review inventory's maximum number of entries. Exact whole
JSON numbers such as `1.0` and `1e2` are accepted. A zero mantissa with an
exponent still represents zero. The ownership reader refuses negative zero
spellings. The count is 0 when the
source is adopted or its `owned_paths` is empty. Within an ownership entry,
paths are unique by component under the path collision key (NFC and case
folding), regardless of the recorded hashes, modes or origins. The
`lock.owned-path-duplicate` cross-rule enforces this on read and write.

Each source entry of the lock carries three report arrays, all required and
`[]` when empty, so that an empty report is told from a missing one. They exist
because the spec says the tool never drops a file silently and records "what
was excluded, what could not be found and what was omitted". The item shapes
reference existing definitions and restate none:

- `excluded_skills`: the skills the source's `exclude` list kept out. An item is
  a skill's path (`repository_relative_path` of the sources contract, relative
  to the repository root, not to `source_path`).
- `dangling_references`: references in a skill's Markdown to a file that is not
  among the imported paths. An item holds `skill` (a skill path as above), `file`
  (the Markdown file that holds the reference, an `entry_path` of the manifest
  contract: a file, never `.`) and `reference` (the text as written, a nonempty
  string and no path grammar, since a path that names nothing or leaves the
  repository is exactly what is being reported).
- `omitted_paths`: the paths the copy policy left out. An item is the review
  manifest's `selection.omitted` item, referenced by pointer, so the lock and the
  manifest cannot disagree on what an omission is.

Each array has `uniqueItems`: an identical item twice is a defect in the
report. What a schema cannot say, and no rule of `src/skill_crib/rules.py` checks:
that `file` lies under `skill`; that the arrays are sorted; that
`omitted_paths` equals the manifest's omissions for the revision applied; that
no excluded skill appears among the owned paths. Stage 3's build tests these
against real trees. A reference scan finds what Markdown names and proves
nothing about the rest, so an empty `dangling_references` is not a statement
that nothing is missing.

## The approval state machine

Contract: `contracts/review-manifest.schema.json`.

The spec says approval is bound to bytes, not to a name. This section says how
a source moves from a pinned commit to an applied import, and what takes an
approval away.

### The manifest and its id

**One live manifest per source.** Persist it at
`<state_root>/libraries/<key>/manifests/src-<source_id>.json`. A new manifest
with a different `manifest_id` replaces the old one and reports the
invalidation. A manifest with the same id keeps its file and its approval.
The approval survives a restart in the manifest. Only change invalidates
it. Replaced ids leave no history.

The manifest and its id exist from the `fetched` state, after fetch and
hashing finish. The preliminary table of paths, modes and sizes in
`inventoried` stays in memory. A run that ends at `resolved` or
`inventoried` creates no manifest for `--approve`.

**Review material.** Store it in
`<state_root>/libraries/<key>/review/<source_id>@<revision>/`, created with
mode `0700` on POSIX. A new fetch attempt writes a `.fetched.json` record
in its work directory with `status` `"fetching"` and the planned source
and revision, following `contracts/fetch-record.schema.json`. Mark the
attempt `"complete"` after the whole fetch and hash pass succeeds. Publish
the manifest once complete material is available. A finished attempt can
record `completed_at`.

On a repeated dry-run for the same revision, for example after changing
`exclude`, preserve the existing `"complete"` directory and its record.
Reuse it after verifying the hashes of the required material. If a fresh
fetch is needed, use a separate temporary staging directory with its own
`.fetched.json`. Replace the existing directory under `library.lock` only
after the staged fetch and hash verification succeed. A remote failure
(exit 4) leaves the previous complete directory and manifest intact. Each
remote Git operation has a 120-second timeout. A timeout stops the process
tree and gives exit 4.

If a swap is interrupted after the old review was moved to `.previous-*`
and the destination is still absent, the next fetch under `library.lock`
can restore the old directory. Reread the live manifest under the lock and
require it to match any supplied snapshot's id and entries. Require exactly
one backup with a complete record for that source and revision whose blobs
match the manifest's sizes and hashes. Unverified or ambiguous backups
remain available for doctor inspection.

Remove the temporary inventory clone in a `finally` block. A remote error
during fetch gives exit 4 for that source. Mark the incomplete attempt
`"failed"` if possible and remove only that attempt's work directory on a
best-effort basis. If cleanup fails or the run crashes, the work directory
can retain a `"fetching"` or `"failed"` record for `doctor --prune`.
Treat such a directory as incomplete and fetch again on the next attempt.

### Copy policy revision `policy-v5`

The running copy policy is named `policy-v5`. `policy-v4` is never
reinterpreted. A hard-blocked component in `source_path` is unchanged and is a
policy refusal (exit 2): `.git`, `.mcp`, `agents`, `commands`,
`external_plugins` and `hooks` are never source roots.

The higher-priority `policy-v4` rules stay unchanged and still run before the
suffix check. Below an allowed `source_path`, every leading-dot component,
including `.git` and `.mcp`, is omitted unconditionally with
`"leading-dot component below source_path"`; `dotted_source_path` is a rule of
the source root, not an opt-in for those descendants. The `commands`,
`external_plugins` and `hooks` directories, and non-Markdown files below
`agents`, are omitted unconditionally with
`"blocked directory below source_path"`. Connector file basenames
in `_CONNECTOR_FILES` are omitted with `"connector configuration"`. Symlink
entries (`120000`) are omitted with `"symlink entries are never imported"` and
gitlink entries (`160000`) with `"gitlink entries are never imported"`. Paths
outside `source_path` are omitted with `"outside source_path"` and excluded
paths with `"excluded"`. A non-portable path is omitted with
`"nonportable path"`.

A file below an `agents` component is a candidate only when its basename has
the suffix `.md` or `.markdown`. It is imported only when every other rule also
passes: no other blocked directory, no leading-dot component, a portable path,
no path collision, and verified UTF-8 text without NUL or BOM. Every other
file below `agents`, including a suffixless file such as `README`, `run` or
`VERSION`, is omitted with `"blocked directory below source_path"`. Thus
`agents/run` with mode `100755` and a shebang, and `agents/VERSION`, stay
omitted with that reason.

The notice-name matcher `_NOTICE` additionally accepts the optional prefix
`third-party-` or `third_party_` and the plural forms `licenses` and `notices`.
Thus `THIRD-PARTY-NOTICES`, `THIRD-PARTY-LICENSES`, `NOTICES` and `LICENSES`
are notice names, without a suffix or with `.md`, `.rst` or `.txt`.

At the suffix check, `policy-v5` still admits a file whose
`PurePosixPath(filename).suffix` is in `_COPY_SUFFIXES`, or whose suffixless
or suffixed basename matches `_NOTICE`, where `filename` is the lowercased
basename. In addition, `policy-v5` admits a truly suffixless regular file
(`suffix == ""`) if and only if one of these two narrow conditions holds:

1. The file is an executable POSIX script with a shebang: `mode == "100755"`
   and `"shebang"` is in the entry's `matched` list (the blob starts with
   `b"#!"`). Both facts are required. Mode `100755` without `"shebang"`, mode
   `100644` with `"shebang"`, and a non-empty disallowed suffix such as
   `tool.bin` or `tool.exe` even with `100755` and `"shebang"`, are omitted
   with `"suffix is not allowed"`. Every accepted extensionless script appears
   in `entries[].matched` with `executable_bit` and `shebang`, and in
   `build --dry-run` `matched files`, for human review before `--approve`.
2. The file is the canonical version metadata basename `version`, matched
   case-insensitively through `filename` and kept as the separate constant
   `_METADATA_FILES`. Names such as `versions`, `third-party-version`,
   `README`, `Makefile` and `Dockerfile` are not admitted as metadata files.
   They stay omitted with `"suffix is not allowed"` unless they independently
   qualify under rule 1 as an executable `100755` script with a shebang.

After candidate selection, both of those suffixless admissions still go
through portable path collision (`"portable path collision"`, so
`scripts/VERSION` and `scripts/version` collide and are both omitted) and
through verified UTF-8 text without NUL or BOM
(`"content is not UTF-8 text without NUL or BOM"`). Other suffixless
basenames remain omitted with `"suffix is not allowed"`. Changing this
behaviour requires a new copy-policy revision label, never a
reinterpretation of `policy-v5`.

### What invalidates a manifest

**The rule:** a manifest is invalidated when its `manifest_id`, recomputed from
the current state, differs from the recorded one. The transition names which of
the seven hashed fields changed, in this order: `source`, `revision`, `entries`,
`selection`, `copy_policy_revision`, `destination`, `declaration`.

What the current state supplies for each field:

| Field | Taken from |
|---|---|
| `source` | the `id` of the declaration in `sources.json`; a declaration that is gone or renamed is a changed `source` |
| `destination` | the declaration's `destination` |
| `declaration` | the declaration's `url`, `ref`, `source_path`, `exclude` and `dotted_source_path`, resolved as the manifest schema says: `ref` as written or `null`, `source_path` `"."`, `exclude` `[]` and `dotted_source_path` `false` when the declaration gives none, and `exclude` sorted by code point without duplicates, so two declarations that mean the same thing compare equal. The declaration obeys the same source-path policy as `sources.json` (one definition in the sources contract). Two rules compare items of arrays and are Task 9's: `exclude` is sorted, and every path in `selection.imported` names an entry of mode `100644` or `100755` |
| `selection` | what the copy policy makes of the manifest's `entries` under the declaration's `source_path`, `exclude` and `dotted_source_path` |
| `copy_policy_revision` | the running tool |
| `entries` | the bytes of the pinned commit, checked entry by entry against the recorded hashes when the material is read or fetched for import |
| `revision` | the pinned commit; it changes only when a newer `--dry-run` pins another |

**What the key set does not see.** The spec says any change to the source
invalidates the manifest. `manifest_id` governs, and since gap 2 was closed the
key set holds the declaration fields that decide what is imported and where: a
change of `url`, `ref`, `source_path`, `exclude` or `dotted_source_path` is a
changed `declaration` and invalidates the manifest, even where `selection` is
identical (a changed `source_path` can change where the selected files land
under the destination, and a `ref` edit is no longer applied silently at the old
revision). Two things remain outside the key set:

- A change of the tool's version that leaves `copy_policy_revision` as it was.
- A change in what the copy policy actually does under an unchanged
  `copy_policy_revision` label.

**The release rule that covers both: a `copy_policy_revision` label never
changes its behaviour; a change of copy behaviour is a new label.** It is a rule
for the tool's own release process, since no schema can check it. Under it a
new tool version that copies exactly as before keeps the label, and the two
outside the key set cannot change what a manifest means. The tool's version
therefore stays outside the key set, covered by this rule.

**The lock records both per source, with two meanings.** `tool_version` and
`copy_policy_revision` are fields of each source entry in `lock.schema.json`,
not of the file. Each source is published by its own replacement of the lock
file (property 4 of the intent journal), so two sources can be published under
different tool versions or copy policies; a file-level pair would describe only
the source written last.

- `tool_version` is the version of the tool that last wrote the entry, whatever
  the operation. It is required on every source, adopted ones included.
- `copy_policy_revision` is the copy policy of the last import that wrote the
  source's imported paths. An operation that records without writing imported
  bytes (`--adopt`, `--relocate`, or any other) keeps it unchanged, so it still
  names the policy that produced the bytes recorded as imported, even after
  some of them are adopted. A source that has never been imported
  (`provenance` `"adopted"`) has no such import, and the field is forbidden
  there, under the same conditional that forbids `revision`, `resolved_from`,
  `imported_at` and `review`. It is required when `provenance` is `"imported"`.

Reading an imported source's entry therefore says which copy policy produced its
imported bytes, and a rebuild under another policy can say so for that source.

**The planning list and the key set do not agree.** The list this workflow was
planned with names five things: source, revision, selection, copy policy and
destination. The key set has seven. The list omits `entries`, the complete path table with its hashes,
and `declaration`, which closing gap 2 added. The key
set governs. The difference matters: with the revision fixed, `entries` can
differ only if the bytes fetched do not match what was reviewed, which is exactly
what the spec sentence "refuses anything whose hash does not match" is about. A
list without it leaves that sentence uncarried. The approval object's scope
names four things: `blobs`, `selection`, `copy_policy` and `destination`. They
map to `entries`, `selection`, `copy_policy_revision` and `destination`; `source`,
`revision` and `declaration` are what every manifest is about, so every
approval covers them.

### States and transitions

The table covers Step 5 v1. `check` observes state without transitioning it.

States: `resolved` (a commit is pinned, nothing fetched), `inventoried` (the
entry table exists), `fetched` (review material on disk and the manifest
written), `approved` (an approval object with its full scope), `applied`, and
`invalidated`. A source with no live manifest is in no state and enters at
`resolved`.

| From | Event or command | To | Exit |
|---|---|---|---|
| none | `build` or `build --dry-run` on a source with no live manifest resolves the ref to a commit | resolved | 4 if the remote fails, in which case the source stays in none |
| resolved | inventory: the tree's metadata is read | inventoried | 4 on a remote failure; 2 if the path is hard-blocked |
| inventoried | review material is fetched, every entry hashed, the manifest written | fetched | 0 for `build --dry-run`; 4 on failure |
| fetched | `build --approve <manifest_id>` | approved | 0; 1 if no live manifest has that id |
| approved or applied | `build --approve <manifest_id>` on a current, valid live manifest | same; records missing approval after `--no-review` | 0 |
| fetched | `build`, no approval, no `--no-review` | fetched | 2 |
| fetched | `build --no-review`, no conflict | applied | 0 |
| approved | `build`, no conflict | applied | 0 |
| fetched or approved | `build` with a conflict of the previous section | unchanged | the code of that conflict's row, and 6 by the multi-source rule where it applies |
| applied | `build` again from the same manifest, with no conflict | applied | 0 |
| fetched, approved or applied | recomputed `manifest_id` differs | invalidated | 2 from `build` or `--approve`; 0 from `--dry-run`, which reports it and writes the replacement |
| invalidated | none | none (final) | none |

Reading the table:

- **Every state is reachable and every non-final state can be left.** `resolved`
  leaves by inventory, `inventoried` by fetching, `fetched` by approval, apply or
  invalidation, `approved` by apply or invalidation, `applied` by invalidation.
  A failed fetch ends the new flow before it publishes a manifest, preserving
  any previous live manifest. The next attempt starts a new fetch. These
  steps concern review material and the manifest under the state root.
- **`invalidated` is the only final state,** and it is final for that manifest.
  The source re-enters at `resolved` with a new flow. `applied` is not final:
  a later change can invalidate an applied manifest. That does not touch the
  library. The import stays, owned as the lock file says.
- **A conflict refusal leaves the state as it was.** The conflict concerns the
  destination on disk. Under the deferred resolution modes, the
  resolution itself leaves approval intact. Relocation changes the hashed
  destination and requires a new manifest.
- **`--approve` records an approval with all four scopes,** since a partial
  approval is not a state the contract has. Naming the id is the act; the
  command does not prompt. The approval's `approved_by` label comes from an
  optional `--by <label>` on `build --approve`; when it is absent the tool writes
  the literal `local`. An empty `--by` is a bad argument (1), since the schema
  requires a nonempty label. **The tool never fills the label from the operating
  system's account name:** that is personal data in a file that can leave the
  machine in an export or a report. It remains a label, not an identity. A
  valid live manifest whose id differs from the one recomputed from current
  inputs is invalidated (exit 2). An id that names no live manifest is a bad
  argument (1), whether it was never issued or belonged to a manifest since
  replaced: only the live manifest is kept, so the two cannot be told apart, and
  the message says only that no live manifest has that id.
- **Approval is idempotent.** When the live manifest validates and is
  current, `--approve` on an approved or applied manifest exits 0. It
  preserves an existing approval, including its label and timestamp.
  After an import with `--no-review`, it writes the missing approval to the
  manifest and exits 0. The lock continues to record how the earlier import
  occurred.
- **`--no-review` skips the approval, not the manifest.** Import still takes the
  manifest as input and verifies every hash. It is a state change without an
  approval, and nothing in the manifest records that. The lock does: the source's
  `review` object holds the `manifest_id` it was applied from and `approval`
  `"skipped"` (`"approved"` when an approval was given), so the bypass stays
  visible after the build.
- **`check` moves no manifest.** Its per-source statuses and command exit
  follow "Importer commands and library locking" and "Exit codes".

**Without a terminal, `build` never prompts.** The same rule applies in a
terminal. When applying a manifest without `--no-review`, `build` requires
approval and exits 2 if it is missing.

**Resolved once per flow.** A flow runs from a source's `resolved` state to its
`applied` or `invalidated`. `build` on a source with a live manifest applies the
pinned revision and does not resolve the ref again, even if the ref has moved. A
newer revision is a new flow: `build --dry-run` pins it, produces a new
manifest, and that replaces the old one as an invalidation naming `revision` and
whatever else changed. When invalidation is found by `build`, the run reports it
and exits 2 without fetching; it does not start the new flow itself.

### `build --dry-run` and the spec

The spec says `build --dry-run` "mutates nothing at all — not the library, not
the lock, and not the tool's own state." This section reverses part of it, on
purpose: a manifest that is not persisted cannot be approved, and `--dry-run` is
the command that produces it. `--dry-run` therefore writes, under the state
root, the review material for the source and the manifest. It still leaves the
library and the lock file untouched. Persisting the tool's manifest is not
mutating the library. **This is a contradiction with the spec that Task 10
amends in the spec.**

The spec's second dry-run sentence still holds. It says dry-run "performs no
cleanup: age-based removal of review material is not a side effect".
Successful import and `doctor --prune` can remove complete review material.
Replacing a manifest leaves the earlier material available for pruning.
For the same revision, dry-run retains the complete material through
any failed refresh, as described under "The manifest and its id".

After a successful import, remove its review material unless `--keep` was
given. A failed cleanup leaves the source imported and its success result
unchanged. A successful single-source run still exits 0. Warn on stderr,
omit absolute paths and suggest `skill-crib doctor --prune`.

### Each spec sentence and what carries it

The section "Approval is bound to bytes, not to a name":

| Sentence, in substance | Carried by |
|---|---|
| A three-stage flow means nothing unless what was reviewed is what is imported; otherwise a user reviews revision A while the branch moves and imports B. | Approval is over a `manifest_id`, and apply uses the pinned revision of that manifest and never resolves the ref again (`approved` to `applied`); a moved ref makes a new manifest that needs its own approval. |
| Resolve an immutable commit before the inventory stage. | none to `resolved` precedes `resolved` to `inventoried`. |
| Record a review manifest: source, resolved revision, every path with mode, size and blob hash. | `inventoried` to `fetched` writes it. The hash is SHA-256 of content, as the manifest schema states, not Git's blob id, and it exists only after fetching, so the manifest is recorded at `fetched`, not at inventory. |
| Review is performed against that manifest. | Only its precondition: the manifest and the material exist in `fetched`, and approval is refused before that. Nothing in the tool can see the review. `approved_by` is a label (from `--by`, else `local`). This is a gap, in the sense that the machine cannot carry the sentence. |
| Import takes the manifest as its input and refuses anything whose hash does not match. | `approved` to `applied` and `fetched` to `applied`: the `entries` field is verified byte by byte, a mismatch is invalidation of `entries`, exit 2. |
| Any change to the source invalidates the manifest rather than updating it quietly, and the invalidation says what changed. | The invalidation rule; the transition names the hashed fields. The declaration fields are in the key set (`declaration`, gap 2 closed). What remains outside it, the tool's version and the behaviour behind a `copy_policy_revision` label, is listed under "What the key set does not see" and covered by the release rule there. |
| A source declared without a revision is resolved once, at inventory, and never again in the same flow. | The flow rule above. `sources.json` has no revision field, only `ref`, so every source is "declared without a revision" in the sense of the sentence, and a `ref` that names a commit resolves to itself. |

### Everything the machine and the table persist

| Persisted | Covered by |
|---|---|
| the manifest, its id, its approval | `review-manifest.schema.json`; one live file per source under `manifests/` |
| review material and its fetch record | `fetch-record.schema.json`; per source and revision under `review/` |
| first publication of the lock | `lock-published.schema.json` in `lock.published` |
| library lock holder diagnostics | `library-lock.schema.json` in `library.lock` |
| lock entries, owned paths, hashes, modes | `lock.schema.json` |
| the choice `--no-review`, the manifest an import came from, an adoption | `lock.schema.json`: the source's `review` (`manifest_id`, `approval`), its `provenance`, and each owned path's `origin` |
| the intent journal, the before-images, the phase and the recovery progress | `intent-journal.schema.json` and the content-addressed before-images under `journal/` |
| the unreadable lock file moved aside | none |
| the `approved_by` label | the schema requires a nonempty label and its description says where it comes from (`--by`, else `local`, never the account name) |

### Gaps this section leaves for a later contract change

Task 8 listed thirteen gaps, and Task 10b added a fourteenth. On 2026-09-30 the owner decided that gaps 2, 3, 4,
5, 6, 8 and 12 are closed by Task 8b, because Task 9 enforces these schemas in
code and should enforce the corrected ones. Stage 3 closes gaps 1, 7, 9,
10, 11 and 13. The original numbers are kept for cross-references.

The list is ranked by what goes wrong if the gap is left, most severe first.
The ranking is the implementer's; the owner may reorder it.

1. **Closed by Stage 3 (Q27).** "The intent journal" defines the per-source
   record, before-images, recovery progress and the OS lock test for
   interruption.
2. **Closed by Task 8b.** The hashed scope now sees what decides what is
   imported and where: `review-manifest.schema.json` has a required
   `declaration` (`url`, `ref`, `source_path`, `exclude`, `dotted_source_path`,
   recorded as resolved) and `manifest_id` hashes seven keys. The release rule
   for `copy_policy_revision`, and the tool's version staying outside the key
   set, are stated under "What invalidates a manifest".
3. **Closed by Task 8b.** Adopted paths are no longer mistaken for imported
   ones: `lock.schema.json` has a required `provenance` on each source
   (`"imported"` or `"adopted"`, with `revision`, `resolved_from`, `imported_at`
   and `review` required when imported and forbidden when adopted, and
   `imported_skill_count` 0 when adopted) and a required `origin` on each owned
   path. What adoption records is in "What the
   resolutions do". Not part of what was closed: a way to say "keep this path as
   it is" so that an adoption survives the next build; `origin` is a record
   only.
4. **Closed by Task 8b.** `--no-review` is recorded: each lock source entry
   imported has a required `review.approval` of `"approved"` or `"skipped"`.
5. **Closed by Task 8b.** The lock records the `manifest_id` a source was
   applied from: each imported lock source entry has a required
   `review.manifest_id`.
6. **Closed by Task 8b.** The lock records file modes: each `owned_paths` item
   has a required `mode`, one definition shared with the manifest entry, so a
   change of the executable bit is visible to the ownership check.
7. **Closed by Stage 3 (Q28).** `lock.published` records the first
   publication. C9 uses it to identify a missing ownership lock.
8. **Closed by Task 8b.** An owned path is only ever a regular file: the lock
   schema refuses mode `120000` and `160000`, because the tool writes no link
   and no submodule, and adoption reports a link and does not record it. Empty
   directories are still not recorded, by decision, so `--remove` still cannot know which
   directories the tool created and C11 remains the defence for non-regular
   directories.
9. **Closed by Stage 3 (Q29).** "The manifest and its id" fixes the live
   manifest and review paths, the in-memory inventory and the fetch record.
10. **Closed by Stage 3 (Q38).** D2 accepts resource reads without a hash
    guard during publication. The guard covers `SKILL.md`.
11. **Closed by Stage 3 (Q37).** "Exit codes" defines the precedence for
    refusals, partial success and check findings.
12. **Closed by Task 8b.** `approved_by` has a source: the optional `--by <label>`
    of `build --approve`, else the literal `local`, never the operating system's
    account name. Stated in the `approved_by` description and under "States and
    transitions".
13. **Closed by Stage 3 (Q30).** Keep only the live manifest. Approval of
    either a replaced id or an id never issued exits 1.
14. **Closed by Stage 2 (Q20).** "The state root and library key" defines
    the canonical identity, key derivation, registry collision refusal and
    the implementation test for equivalent spellings.

### What the stage 0 gate left to later stages

The stage 0 gate asked a reviewer to state, from these contracts alone, what each
command does on each failure, and found fifteen places it could not (U1 to U15).
On 2026-10-01 the owner decided that the two that block or contradict Stage 1
are closed now, and the other thirteen are recorded here with the stage that
needs them. **Closed by Task 10c:** U2 (one exit code for a refused source path;
"Exit codes", the rule that the exit code is decided by the rule broken) and U15
(what an MCP tool answers when it cannot answer; "The MCP surface",
`server_error_code`).

**The rule: each stage begins with a contract task that closes the gaps assigned
to it.** A stage does not start building against a row below until its own
contract task has made that row a contract.

Stage 2:

- **U12. Closed by Q21.** "Search and index availability" defines the hash
  guard, live fallback per skill and one stale-index diagnostic per process.
- **U13. Closed by Stage 1 and Q22–Q23.** "The library", Start-up, covers an
  unusable library. "Search and index availability" and "Index and eval
  commands" cover a missing or unusable index, repair and exit codes.

Stage 3:

- **U1. Closed by Q33.** Preflight completes all exit 1 checks before any
  write to the library or state root.
- **U3. Closed by Q34.** A remote fetch failure leaves the previous live
  manifest intact and cleans up the incomplete attempt on a best-effort basis.
- **U4. Closed by Q28.** C9 uses the first-publication marker (gap 7).
- **U5. Closed by Q27.** The per-source journal and the OS lock define
  interrupted work (gap 1).
- **U6. Closed by Q35.** The importer flag matrix and preflight define
  allowed combinations and refusal order.
- **U7. Closed by Q37.** "Exit codes" orders mixed refusals (gap 11).
- **U8. Closed by Q31.** "The library lock" defines acquisition, backoff,
  the ten-second timeout and lock order.
- **U9. Closed by Q37.** "Multi-source check" defines per-source statuses
  and "Exit codes" defines how to aggregate them.

Stage 4:

- **U10. Closed by Stage 4a.** "`doctor` and `doctor --prune`" defines
  read-only journal diagnostics, the two named cases and exit codes.
- **U11. Closed by Stage 4a.** "`doctor` and `doctor --prune`" defines
  eligibility, protection, deletion failures and exit codes.
- **U14. Open and deferred.** The export and import commands have no names, and their failures
  (an invalid archive, missing data, a host failure, a refused confirmation)
  have no actions or exit codes; the export schema fixes only the archive shape.

**The fifth run of the gate (2026-10-19).** The owner decided to fix the one
contradiction at once (N2, ruled under "The intent journal") and to record the
rest with the stage that needs it. These entries keep the run's own numbers (N
for a gap, O for an observation), a separate group from U1 to U15 so that the
run's report and this list agree.

Stage 2:

- **N1. Closed by Q24.** "Language packs" defines loading, validation,
  refusals and recovery for `serve`, `index` and `eval`.

Stage 3:

- **N2. Closed by Q36.** Dry-run and check report an unfinished journal
  without recovery or a C10 refusal.
- **N3. Closed by Q33.** Non-policy errors refuse all of `sources.json`;
  the source-path policy is per source.
- **N4. Closed by Q35.** "Explicit replay" defines `--replay <source-id>`
  and its refusals.
- **N5. Closed by Q36.** `--keep` retains review material. Cleanup failure
  after a successful import produces a warning and preserves success.
- **N6. Closed by Q35.** The preflight table defines membership checks and
  exits for resolution flags.
- **N7. Closed by Q35.** Approval of a current approved or applied manifest
  exits 0, filling in missing approval after `--no-review`.
- **O1. Closed by Q32.** A damaged persisted manifest is unusable tool state
  and gives per-source exit 5.
