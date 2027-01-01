# GitDb Server

A small web UI for a GitDb repository: sign in with a repository and token,
browse the collections ("tables") it contains, query them, and create, edit and
delete documents.

A backend-free build of this UI is published to GitHub Pages at
<https://charles2ke.github.io/GitDB/> (source in [`site/`](../../site/)); it
opens on a demo server with sample tables, and **Exit demo** leads to the
sign-in form for your own repository. Use it if you just want to browse a
repository. Run the FastAPI version below when you want the HTTP API or want the
token to stay on a server you control.

```bash
pip install -r examples/server/requirements.txt
uvicorn examples.server.main:app --reload
```

Then open <http://127.0.0.1:8000> and sign in with:

![GitDb Server sign-in form](../../docs/images/server-sign-in.png)

| Field | Meaning |
| --- | --- |
| Repository | `owner/name` of the backing repository. |
| Token | GitHub token for that repository with **Contents: Read** permission, or **Read and write** to edit. |
| Branch | Branch to read and write, `main` by default. |
| Data root | Directory holding the collections, `data` by default. |

The sidebar lists every collection under the data root (the derived `_index`
and `_manifest` directories are hidden). Selecting one runs a query; the form
also filters by field value, scanning the collection, and caps the number of
returned documents.

![GitDb Server listing the documents of a collection](../../docs/images/server-browse.png)

![GitDb Server filtering a collection by field value](../../docs/images/server-query.png)

**New document**, **Edit** and **Delete** open a dialog with the document as JSON
and a commit message. Each save is one commit that also updates the index and
manifest files found in the repository. A document that changed since it was
opened is not overwritten. A new document is refused while the data root holds no
documents, because the shard layout cannot be inferred; create the first one with
your configured GitDb client.

To enforce [schemas](../../README.md#schemas) on edits, build the app with them:

```python
app = create_app(schemas={"users": {"required": ["name"]}})
```

Collections stored with `shard_depth` are listed as empty here; the hosted page
does show them.

The layout adapts to narrow screens: the sidebar turns into a row of table
chips, the query fields stack full width with touch-sized controls, and the
results table scrolls sideways.

<p>
  <img width="240" alt="Sign-in form on a phone" src="../../docs/images/mobile-sign-in.png" />
  <img width="240" alt="Browsing a collection on a phone" src="../../docs/images/mobile-browse.png" />
  <img width="240" alt="Filtering a collection on a phone" src="../../docs/images/mobile-query.png" />
</p>

The token is exchanged for an opaque, `HttpOnly` session cookie and is kept in
the server process memory only. Sessions are per process and are dropped on
sign-out or restart, so run the server locally next to the browser that uses it
rather than exposing it to a network. The repository, branch and data root are
remembered in the browser's `localStorage` and prefilled on the next visit; the
token never is.

While a request is in flight the button that started it is disabled, an empty
result explains itself instead of leaving a blank table, long cell values are
shown in full on hover, focus moves to the query form after sign-in, and status
messages sit in an `aria-live` region.

## HTTP API

| Endpoint | Description |
| --- | --- |
| `POST /api/login` | `{repo, token, branch, root}`, sets the session cookie. |
| `GET /api/collections` | Collection names for the signed-in session. |
| `POST /api/query` | `{collection, field, value, limit}` → documents and columns. |
| `GET /api/document?collection=&id=` | `{collection, id, sha, text}`: the document as JSON text, and the `sha` to send back when changing it. |
| `POST /api/insert` | `{collection, id, text, message}`; `id` and `message` are optional. |
| `POST /api/replace` | `{collection, id, text, sha, message}`; 409 when the document changed since `sha`. |
| `POST /api/delete` | `{collection, id, sha, message}`; 409 likewise. |
| `POST /api/logout` | Closes the session. |

The three write endpoints accept `application/json` only, so a form on another
site cannot post to them.
