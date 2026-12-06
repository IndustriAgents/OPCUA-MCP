// One spelling of a node id, shared by everything that has to compare two.
//
// `node_ids.py` is the Python half and must agree case for case: the two
// runtimes read the *same* policy file, so a form one canonicalises and the
// other does not is an allowlist that authorises different writes depending on
// which server the operator happened to start.
//
// Two problems live here.
//
// **Spelling.** `i=2253` and `ns=0;i=2253` are the same node, and OPC UA lets
// either be written. Compared as raw strings they are not equal, so an
// allowlist entry in one form silently fails to match a request in the other —
// a *denial*, which is at least safe, but is indistinguishable from a policy
// mistake and sends people to the wrong place looking for it.
//
// **Namespace indexes are not stable.** `ns=2` means "the third entry of this
// server's NamespaceArray", which is assigned per session. A firmware update or
// a reordered namespace load can repoint it at a different URI, and an
// allowlist written as `ns=2;i=5` then authorises writes to a *different
// physical node* with nothing reporting anything wrong. The namespace URI is
// the stable name, so a policy may be written `nsu=<uri>;i=5` and is resolved
// against the live NamespaceArray each session.

/** The identifier forms OPC UA allows after the namespace part. */
const IDENTIFIER_PREFIXES = ["i=", "s=", "g=", "b="] as const;

/**
 * A node id in one canonical spelling.
 *
 * Trims, and writes a zero namespace that OPC UA allows to be left out.
 * Anything else — an `ns=N;` form, an `nsu=` form, an ExpandedNodeId carrying a
 * server index — is returned unchanged: those have no implicit part to restore,
 * and rewriting what is already explicit risks changing its meaning.
 */
export function canonicalNodeId(raw: string): string {
  const text = raw.trim();
  return IDENTIFIER_PREFIXES.some((prefix) => text.startsWith(prefix)) ? `ns=0;${text}` : text;
}

/** The `nsu=<uri>;<identifier>` form split into its parts, or null if not that form. */
export function namespaceUriForm(raw: string): { uri: string; identifier: string } | null {
  const text = raw.trim();
  if (!text.startsWith("nsu=")) return null;
  // The URI itself contains no `;` in practice, but an identifier may (`s=`
  // strings are arbitrary), so split on the *first* one only.
  const separator = text.indexOf(";");
  if (separator < 0) return null;
  const uri = text.slice("nsu=".length, separator);
  const identifier = text.slice(separator + 1);
  if (!uri || !identifier) return null;
  return { uri, identifier };
}

/**
 * A node id resolved against a server's NamespaceArray, canonically spelled.
 *
 * Returns null when an `nsu=` form names a URI this server does not publish —
 * which is a real answer, not a failure to compute one: the policy entry refers
 * to a namespace that is not here, so nothing can match it, and the caller must
 * deny rather than fall back to something that looks close.
 */
export function resolveNodeId(raw: string, namespaces: readonly string[]): string | null {
  const uriForm = namespaceUriForm(raw);
  if (!uriForm) return canonicalNodeId(raw);
  const index = namespaces.indexOf(uriForm.uri);
  return index < 0 ? null : `ns=${index};${uriForm.identifier}`;
}

/** A call's arguments with every `nsu=` node id resolved, or the one that cannot be. */
export type ArgumentResolution =
  | { arguments: Record<string, unknown>; unresolved?: undefined }
  | { unresolved: { node_id: string; uri: string }; arguments?: undefined };

/**
 * A call's arguments as they are sent to the server: every node id at `paths`
 * written as `nsu=<uri>;…` resolved to `ns=<index>;…` against `namespaces`.
 *
 * Neither OPC UA stack parses the `nsu=` string form, although the policy file
 * accepts it and an agent that has read the policy will use it. Only that form
 * is rewritten: any other spelling is sent exactly as the caller wrote it.
 * `paths` are a tool's `nodeIdArguments` (`field`, `array[]`, `array[].field`).
 *
 * A URI the server does not publish names no node here, and the whole call is
 * answered with it rather than sent: the first `unresolved` is returned, and
 * nothing is rewritten. The arguments passed in are never modified.
 */
export function resolveArgumentNodeIds(
  args: Record<string, unknown>,
  paths: readonly string[],
  namespaces: readonly string[]
): ArgumentResolution {
  let unresolved: { node_id: string; uri: string } | undefined;
  const resolve = (value: unknown): unknown => {
    if (typeof value !== "string" || unresolved) return value;
    const uriForm = namespaceUriForm(value);
    if (!uriForm) return value;
    const resolved = resolveNodeId(value, namespaces);
    if (resolved === null) unresolved = { node_id: value, uri: uriForm.uri };
    return resolved ?? value;
  };
  let resolved = args;
  for (const path of paths) resolved = mapAt(resolved, path.split("."), resolve);
  return unresolved ? { unresolved } : { arguments: resolved };
}

/** `record` with `apply` run on what `path` selects, copied only where it changes. */
function mapAt(
  record: Record<string, unknown>,
  path: readonly string[],
  apply: (value: unknown) => unknown
): Record<string, unknown> {
  const [head, ...rest] = path;
  const many = head.endsWith("[]");
  const key = many ? head.slice(0, -2) : head;
  if (!Object.prototype.hasOwnProperty.call(record, key)) return record;
  const one = (value: unknown): unknown =>
    rest.length === 0
      ? apply(value)
      : value && typeof value === "object" && !Array.isArray(value)
        ? mapAt(value as Record<string, unknown>, rest, apply)
        : value;
  const current = record[key];
  const next = many ? (Array.isArray(current) ? current.map(one) : current) : one(current);
  const changed = Array.isArray(next)
    ? next.some((item, index) => item !== (current as unknown[])[index])
    : next !== current;
  return changed ? { ...record, [key]: next } : record;
}
