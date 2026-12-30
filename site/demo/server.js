/*
 * GitDb Server demo: a stand-in for the part of the GitHub REST API that the
 * hosted client uses, answering from the sample GitDb repository stored in
 * repository.json next to this file.
 *
 * GitHub Pages only serves static files, so the demo server runs inside the
 * page. The client sends it the same requests it sends to api.github.com and
 * gets real Response objects back. Below /repos/{owner}/{repo}:
 *
 *   GET   /contents/{path}?ref={branch}
 *     directory  JSON listing of {name, path, type, size, sha} entries
 *     file       the raw file with "Accept: application/vnd.github.raw",
 *                otherwise the JSON envelope with base64 content
 *   GET   /git/ref/heads/{branch}           the commit the branch points at
 *   GET   /git/trees/{sha}?recursive=1     entries in a tree
 *   GET   /git/commits/{sha}               the tree of a commit
 *   GET   /git/blobs/{sha}                  the raw file
 *   POST  /git/trees, POST /git/commits, PATCH /git/refs/heads/{branch}
 *                                           a commit, made the way GitDb does
 *
 * Unknown repositories, refs, paths and endpoints answer 404 like GitHub does.
 * Commits only change the copy in memory: reloading the page restores the
 * sample data.
 */
(() => {
  "use strict";

  const API = "https://api.github.com";
  const DATA_URL = new URL("repository.json", document.currentScript.src);

  /** Promise of the indexed repository, created by the first request. */
  let loading = null;

  /** Make up an object id; the demo never compares it with a real one. */
  function newSha() {
    const bytes = crypto.getRandomValues(new Uint8Array(20));
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  /** Turn the snapshot into a repository with one commit. */
  function createRepository(snapshot) {
    const repository = {
      repo: snapshot.repo,
      branch: snapshot.branch,
      root: snapshot.root,
      head: newSha(),
      /** Blob sha -> text, tree sha -> Map of path to blob sha, commit sha -> tree and parents. */
      blobs: new Map(),
      trees: new Map(),
      commits: new Map(),
    };
    const files = new Map();
    for (const [path, value] of Object.entries(snapshot.files)) {
      /* Stored the way GitDb writes documents: two-space JSON, trailing newline. */
      files.set(path, addTo(repository.blobs, JSON.stringify(value, null, 2) + "\n"));
    }
    repository.commits.set(repository.head, {
      tree: addTo(repository.trees, files),
      parents: [],
    });
    return repository;
  }

  function addTo(objects, value) {
    const sha = newSha();
    objects.set(sha, value);
    return sha;
  }

  /** List a directory of a commit, or null when nothing is stored below it. */
  function listDirectory(repository, files, directory) {
    const prefix = directory && `${directory}/`;
    const entries = new Map();
    for (const [path, sha] of files) {
      if (!path.startsWith(prefix)) continue;
      const [name, ...rest] = path.slice(prefix.length).split("/");
      const size = rest.length ? 0 : new TextEncoder().encode(repository.blobs.get(sha)).length;
      const type = rest.length ? "dir" : "file";
      entries.set(name, { name, path: prefix + name, type, size, sha });
    }
    return entries.size ? [...entries.values()].sort(byName) : null;
  }

  async function fetchRepository() {
    const response = await fetch(DATA_URL);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return createRepository(await response.json());
  }

  function load() {
    loading ??= fetchRepository().catch((error) => {
      loading = null;
      throw new Error(`The demo data could not be loaded: ${error.message}`);
    });
    return loading;
  }

  function reply(status, body, type = "application/json; charset=utf-8") {
    const text = typeof body === "string" ? body : JSON.stringify(body);
    return new Response(text, { status, headers: { "Content-Type": type } });
  }

  function notFound(message = "Not Found") {
    return reply(404, { message, status: "404" });
  }

  function base64(text) {
    let binary = "";
    for (const byte of new TextEncoder().encode(text)) binary += String.fromCharCode(byte);
    return btoa(binary);
  }

  function byName(left, right) {
    return left.name < right.name ? -1 : left.name > right.name ? 1 : 0;
  }

  function contents(repository, path, url, headers) {
    const ref = url.searchParams.get("ref");
    if (ref !== null && ref !== repository.branch) {
      return notFound(`No commit found for the ref ${ref}`);
    }
    const files = repository.trees.get(repository.commits.get(repository.head).tree);
    const sha = files.get(path);
    if (sha === undefined) {
      const listing = listDirectory(repository, files, path);
      return listing ? reply(200, listing) : notFound();
    }
    const text = repository.blobs.get(sha);
    if ((headers.get("Accept") || "").includes("application/vnd.github.raw")) {
      return reply(200, text, "text/plain; charset=utf-8");
    }
    const size = new TextEncoder().encode(text).length;
    const name = path.split("/").at(-1);
    return reply(200, { name, path, type: "file", size, sha, encoding: "base64", content: base64(text) });
  }

  function readTree(repository, sha, recursive) {
    const files = repository.trees.get(sha);
    if (!files) return notFound();
    const tree = [];
    const directories = new Map();
    for (const [path, blob] of files) {
      const [name, ...rest] = path.split("/");
      if (recursive || !rest.length) {
        tree.push({ path, mode: "100644", type: "blob", sha: blob });
      } else {
        if (!directories.has(name)) directories.set(name, new Map());
        directories.get(name).set(rest.join("/"), blob);
      }
    }
    for (const [name, contents] of directories) {
      tree.push({ path: name, mode: "040000", type: "tree", sha: addTo(repository.trees, contents) });
    }
    return reply(200, { sha, tree, truncated: false });
  }

  function createTree(repository, { base_tree: base, tree }) {
    if (!repository.trees.has(base)) return notFound();
    const files = new Map(repository.trees.get(base));
    for (const { path, sha, content } of tree) {
      if (sha === null) files.delete(path);
      else files.set(path, sha ?? addTo(repository.blobs, content));
    }
    return reply(201, { sha: addTo(repository.trees, files) });
  }

  function moveBranch(repository, { sha }) {
    if (!repository.commits.get(sha)?.parents.includes(repository.head)) {
      return reply(422, { message: "Update is not a fast forward", status: "422" });
    }
    repository.head = sha;
    return reply(200, { object: { sha } });
  }

  /** Answer one API request the way api.github.com would. */
  async function request(input, init = {}) {
    const repository = await load();
    const url = new URL(input, API);
    const base = `/repos/${repository.repo}/`;
    if (url.origin !== API || !url.pathname.startsWith(base)) return notFound();
    let route;
    try {
      route = url.pathname.slice(base.length).split("/").filter(Boolean).map(decodeURIComponent).join("/");
    } catch {
      return notFound();
    }
    const { branch, blobs, commits, head } = repository;
    const method = (init.method || "GET").toUpperCase();
    const body = init.body ? JSON.parse(init.body) : {};
    const [, kind, name] = /^(contents|git\/[a-z]+)\/?(.*)$/.exec(route) || [];
    switch (`${method} ${kind}`) {
      case "GET contents":
        return contents(repository, name, url, new Headers(init.headers));
      case "GET git/ref":
        return name === `heads/${branch}` ? reply(200, { object: { sha: head } }) : notFound();
      case "GET git/commits":
        return commits.has(name)
          ? reply(200, { sha: name, tree: { sha: commits.get(name).tree } })
          : notFound();
      case "GET git/trees":
        return readTree(repository, name, url.searchParams.has("recursive"));
      case "GET git/blobs":
        return blobs.has(name) ? reply(200, blobs.get(name), "text/plain; charset=utf-8") : notFound();
      case "POST git/trees":
        return createTree(repository, body);
      case "POST git/commits":
        return reply(201, { sha: addTo(commits, { tree: body.tree, parents: body.parents }) });
      case "PATCH git/refs":
        return name === `heads/${branch}` ? moveBranch(repository, body) : notFound();
      default:
        return notFound();
    }
  }

  window.GitDbDemo = {
    /** Load the sample repository and say where its collections live. */
    async open() {
      const { repo, branch, root } = await load();
      return { repo, branch, root };
    },
    /** A fetch() lookalike for GitHub REST API urls. */
    fetch: request,
  };
})();
