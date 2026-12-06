/*
 * GitDb Server demo: a stand-in for the part of the GitHub REST API that the
 * hosted client reads, answering from the sample GitDb repository stored in
 * repository.json next to this file.
 *
 * GitHub Pages only serves static files, so the demo server runs inside the
 * page. The client sends it the same requests it sends to api.github.com and
 * gets real Response objects back:
 *
 *   GET /repos/{owner}/{repo}/contents/{path}?ref={branch}
 *     directory  JSON listing of {name, path, type, size} entries
 *     file       the raw file with "Accept: application/vnd.github.raw",
 *                otherwise the JSON envelope with base64 content
 *
 * Unknown repositories, refs, paths and endpoints answer 404 like GitHub does.
 * The demo is read-only, so any other method answers 405.
 */
(() => {
  "use strict";

  const API = "https://api.github.com";
  const DATA_URL = new URL("repository.json", document.currentScript.src);

  /** Promise of the indexed repository, created by the first request. */
  let loading = null;

  /** Turn the snapshot into file bodies and directory listings. */
  function indexRepository(snapshot) {
    const files = new Map();
    const directories = new Map([["", new Map()]]);
    const encoder = new TextEncoder();
    for (const [path, value] of Object.entries(snapshot.files)) {
      /* Stored the way GitDb writes documents: two-space JSON, trailing newline. */
      const text = JSON.stringify(value, null, 2) + "\n";
      const parts = path.split("/");
      for (let depth = 0; depth < parts.length; depth++) {
        const parent = parts.slice(0, depth).join("/");
        const isFile = depth === parts.length - 1;
        const entry = {
          name: parts[depth],
          path: parts.slice(0, depth + 1).join("/"),
          type: isFile ? "file" : "dir",
          size: isFile ? encoder.encode(text).length : 0,
        };
        if (!directories.has(parent)) directories.set(parent, new Map());
        directories.get(parent).set(entry.name, entry);
        if (isFile) files.set(path, { entry, text });
      }
    }
    return { repo: snapshot.repo, branch: snapshot.branch, root: snapshot.root, files, directories };
  }

  async function fetchRepository() {
    const response = await fetch(DATA_URL);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return indexRepository(await response.json());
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

  /** Answer one API request the way api.github.com would. */
  async function request(input, init = {}) {
    const repository = await load();
    if ((init.method || "GET").toUpperCase() !== "GET") {
      return reply(405, { message: "The demo server is read-only", status: "405" });
    }
    const url = new URL(input, API);
    const match = /^\/repos\/([^/]+\/[^/]+)\/contents(?:\/(.*))?$/.exec(url.pathname);
    if (url.origin !== API || !match || match[1] !== repository.repo) return notFound();
    const ref = url.searchParams.get("ref");
    if (ref !== null && ref !== repository.branch) {
      return notFound(`No commit found for the ref ${ref}`);
    }
    let path;
    try {
      path = (match[2] || "").split("/").filter(Boolean).map(decodeURIComponent).join("/");
    } catch {
      return notFound();
    }
    const listing = repository.directories.get(path);
    if (listing) return reply(200, [...listing.values()].sort(byName));
    const file = repository.files.get(path);
    if (!file) return notFound();
    const accept = new Headers(init.headers).get("Accept") || "";
    if (accept.includes("application/vnd.github.raw")) {
      return reply(200, file.text, "text/plain; charset=utf-8");
    }
    return reply(200, { ...file.entry, encoding: "base64", content: base64(file.text) });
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
