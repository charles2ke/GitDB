# GitDb Server on GitHub Pages

The static build of [GitDb Server](../examples/server/) published at
<https://charles2ke.github.io/GitDB/>. `index.html` is the app,
[`documents.js`](documents.js) computes the files an edit changes, and
[`demo/`](demo/) holds the demo server: no build step, no dependencies and no
backend.

![GitDb Server on GitHub Pages listing a collection](../docs/images/pages-browse.png)

The page follows the system light or dark theme and is responsive, so the same
build works on a phone: the table list becomes a row of chips, the query fields
wrap into touch-sized rows, and the results table scrolls sideways.

<p>
  <img width="240" alt="Sign-in form on a phone" src="../docs/images/mobile-sign-in.png" />
  <img width="240" alt="Browsing a collection on a phone" src="../docs/images/mobile-browse.png" />
  <img width="240" alt="Filtering a collection on a phone" src="../docs/images/mobile-query.png" />
</p>

Because GitHub Pages only serves static files, this build does the work the
FastAPI example does server-side in the browser instead. It reads the same
repository layout through the GitHub REST API:

| Operation | Request |
| --- | --- |
| Collections | `GET /repos/{repo}/contents/{root}` — directories not starting with `_`. |
| Documents | `GET /repos/{repo}/contents/{root}/{collection}` — `*.json` files, walking shard directories. |
| Indexed filter | `GET /repos/{repo}/contents/{root}/_index/{collection}/{field}.json`. |
| Other filters | Client-side scan of the collection's documents. |
| Edits | `POST /repos/{repo}/git/trees` and `git/commits`, then `PATCH git/refs/heads/{branch}` without force. |

## Editing

**New document**, **Edit** and **Delete** appear when signed in with a token,
and in the demo. Saving needs **Contents: Read and write**. Each save is one commit
holding the document and the index and manifest files it affects, so the Python
client sees consistent data. `documents.js` produces the same files as the
Python client, which
[`tests/test_site_documents.py`](../tests/test_site_documents.py) checks.

- A document that changed since it was opened is not overwritten; reopen it to
  edit the current version. Unrelated commits made meanwhile are kept.
- Schemas are settings of the Python client, so the page cannot enforce them.
- JavaScript cannot hold every number: a document with one it would round is
  refused. Floats stay floats: `7.0` is saved and indexed as `7.0`, not `7`.
- Editing is refused when the page cannot tell how documents are sharded, or
  when GitHub truncates the listing of a very large repository.

## Demo

The published page opens as a demo, already connected to a demo server, so
visitors can try GitDb Server without a repository or a token. The demo server,
[`demo/server.js`](demo/server.js), runs inside the page: the UI sends it the
same contents API requests it sends to `api.github.com` and it answers them —
directory listings, raw files and base64 envelopes, with GitHub-style errors
for unknown paths — from [`demo/repository.json`](demo/repository.json),
a sample GitDb repository (`demo/shop`) with four tables and their secondary
indexes:

| Table | Documents | Indexed fields |
| --- | --- | --- |
| `users` | 6 people with a role, team and email | `email`, `role` |
| `products` | 7 catalogue items with a category, price and tags | `category`, `tags` |
| `flags` | 4 feature flags | `enabled` |
| `posts` | 5 blog posts, published and drafts | `status`, `tags` |

Queries worth trying, each one click away under **Try an example** in the
demo: `users` where `role` equals `admin` (index lookup), `users` where `team`
equals `flight` (scan of an unindexed field), and `products` where `tags`
equals `usb-c` (one entry of a list-valued field). Picking a table in the
sidebar clears the filter and lists the whole table. Edits are kept in the page's memory and
are gone after a reload. The demo makes no GitHub API requests and does not
touch the remembered sign-in settings.

**Exit demo** opens the sign-in form for a real repository, and so does
linking to `#sign-in` (<https://charles2ke.github.io/GitDB/#sign-in>); the
**Try the demo** button on that form goes back to the demo.

`repository.json` maps repository paths to file contents. When editing it, keep
each index in step with its documents and keep the file formatted like
`json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=False)` plus a
trailing newline: [`tests/test_site_demo.py`](../tests/test_site_demo.py) checks
both, rebuilding every index with `gitdb.derived.build_index`. Indexed fields
should hold strings, booleans or integers, the values whose index keys the
browser and the Python client compute the same way.

## Signing in

The token is held in a JavaScript variable for the lifetime of the tab: it is
never written to storage, never added to the URL, and only sent to
`api.github.com`. Reloading or signing out drops it. Public repositories work
without a token, read-only and subject to GitHub's unauthenticated rate limit. The repository,
branch and data root — none of them secret — are remembered in `localStorage`
and prefilled on the next visit.

Small things the page does to stay pleasant to use: the sign-in and query
buttons disable themselves while a request is in flight (a scan over an
unindexed field can take a while), focus moves to the query form once you are
signed in, an empty result explains itself instead of leaving a blank table,
long cell values are clipped with an ellipsis and shown in full on hover or
with the **Show full values** button, the
column headers stay visible while scrolling a long result, and status messages sit in an
`aria-live` region so screen readers announce them.

## Deployment

The home page, <https://charles2ke.github.io/GitDB/>, opens the demo with
either Pages source under **Settings → Pages**, so link to it rather than to a
file inside the site:

- **GitHub Actions** (recommended):
  [`.github/workflows/pages.yml`](../.github/workflows/pages.yml) publishes this
  directory as the site root on every push to `main` that touches `site/`.
- **Deploy from a branch** (`main`, `/`): GitHub's Jekyll build publishes the
  whole repository. Without a home page it would render the top-level README
  instead, so the repository root has an [`index.html`](../index.html) that
  forwards visitors — query string and `#sign-in` included — to `site/`.

To try changes locally:

```bash
python -m http.server --directory site 8000
```

Then open <http://127.0.0.1:8000/> for the demo, or
<http://127.0.0.1:8000/#sign-in> to sign in to a repository.
