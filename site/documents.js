/*
 * Everything GitDb Server needs to write documents exactly like the Python
 * client does: the JSON formatting, the metadata, and the index and manifest
 * files that must change in the same commit. Nothing in here touches the page
 * or the network; tests/test_site_documents.py compares it with gitdb itself.
 */
(() => {
  "use strict";

  /** Fields GitDb maintains itself, so they are not offered for editing. */
  const METADATA = ["_id", "_rev", "_created_at", "_updated_at"];

  /** The ids and collection names GitDb accepts. */
  const NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

  function isValidName(name) {
    return NAME.test(name) && !name.includes("..");
  }

  /** Python orders strings by code point, JavaScript by UTF-16 unit. */
  function compare(left, right) {
    const [a, b] = [Array.from(left), Array.from(right)];
    for (let i = 0; i < a.length && i < b.length; i++) {
      if (a[i] !== b[i]) return a[i].codePointAt(0) - b[i].codePointAt(0);
    }
    return a.length - b.length;
  }

  /**
   * A float with an integral value, such as 1.0 or -0.0. A JavaScript number
   * cannot tell it from an integer, but Python stores and indexes them apart.
   */
  class IntegralFloat {
    constructor(value) {
      this.value = value;
    }
  }

  /** Format a number the way Python does, e.g. 1e-07 and 1e+16. */
  function dumpNumber(value) {
    const size = Math.abs(value);
    if (size === 0 || (size >= 1e-4 && size < 1e16)) return String(value);
    return value.toExponential().replace(/e([+-])(\d)$/, "e$10$2");
  }

  /**
   * Python's json.dumps(value, sort_keys=True, ensure_ascii=False), with
   * indent=2 when `indent` is a string. Maps are written as objects.
   */
  function dumps(value, indent = null) {
    if (typeof value === "number") return dumpNumber(value);
    if (value instanceof IntegralFloat) {
      const text = dumpNumber(value.value);
      if (text.includes("e")) return text;
      return `${Object.is(value.value, -0) ? "-0" : text}.0`;
    }
    if (value === null || typeof value !== "object") return JSON.stringify(value);
    const inner = indent === null ? null : indent + "  ";
    const [open, close] = Array.isArray(value) ? "[]" : "{}";
    const items = Array.isArray(value)
      ? value.map((item) => dumps(item, inner))
      : (value instanceof Map ? [...value] : Object.entries(value))
          .sort(([left], [right]) => compare(left, right))
          .map(([key, item]) => `${JSON.stringify(key)}: ${dumps(item, inner)}`);
    if (!items.length) return open + close;
    if (indent === null) return open + items.join(", ") + close;
    return `${open}\n${inner}${items.join(`,\n${inner}`)}\n${indent}${close}`;
  }

  /** The text of a stored file. */
  function serialize(value) {
    return dumps(value, "") + "\n";
  }

  /** Normalize decimal notation without converting through binary floating point. */
  function decimalValue(text) {
    const [, sign, integer, fraction = "", exponent = "0"] =
      /^(-?)(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/.exec(text);
    let digits = `${integer}${fraction}`.replace(/^0+/, "");
    if (!digits) return ["", "0", 0n];
    let scale = BigInt(exponent) - BigInt(fraction.length);
    const withoutTrailingZeroes = digits.replace(/0+$/, "");
    scale += BigInt(digits.length - withoutTrailingZeroes.length);
    digits = withoutTrailingZeroes;
    return [sign, digits, scale];
  }

  function preservesNumber(token, number) {
    if (!Number.isFinite(number)) return false;
    const original = decimalValue(token);
    const parsed = decimalValue(String(number));
    return original.every((part, index) => part === parsed[index]);
  }

  /**
   * Parse a JSON object, refusing numbers JavaScript cannot hold: writing the
   * file back would silently change them. Integral floats come back as
   * IntegralFloat, so that serialize() writes them as floats again.
   */
  function parse(text, name = "the document") {
    let value;
    try {
      value = JSON.parse(text);
    } catch (error) {
      throw new Error(`${name} is not valid JSON: ${error.message}`);
    }
    if (value === null || typeof value !== "object" || Array.isArray(value)) {
      throw new Error(`${name} must be a JSON object`);
    }
    /* JSON.parse drops the notation: carry integral floats through it as marked strings. */
    let mark = "__gitdb_float__";
    const original = JSON.stringify(value);
    while (original.includes(mark)) mark += "_";
    const marked = text.replace(
      /"[^"\\]*(?:\\.[^"\\]*)*"|-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?/g,
      (token) => {
        if (token[0] === '"') return token;
        const number = Number(token);
        const float = /[.eE]/.test(token);
        const exact = float ? preservesNumber(token, number) : Number.isSafeInteger(number);
        if (!exact) {
          throw new Error(`${name} holds ${token}, which a browser would round; edit it with gitdb`);
        }
        return float && Number.isInteger(number) ? `"${mark}${token}"` : token;
      },
    );
    return JSON.parse(marked, (key, item) =>
      typeof item === "string" && item.startsWith(mark)
        ? new IntegralFloat(Number(item.slice(mark.length)))
        : item,
    );
  }

  /** The part of a document people edit. */
  function editable(document_) {
    return Object.fromEntries(
      Object.entries(document_).filter(([key]) => !METADATA.includes(key)),
    );
  }

  /** Stamp the metadata of the next revision onto an edited document. */
  function withMetadata(id, body, existing, now) {
    const revision = existing?._rev;
    return {
      ...editable(body),
      _id: id,
      _rev: Number.isInteger(revision) ? revision + 1 : 1,
      _created_at: existing?._created_at || now,
      _updated_at: now,
    };
  }

  /** The index key of a value: strings verbatim, everything else as JSON. */
  function indexKey(value) {
    return typeof value === "string" ? value : dumps(value);
  }

  function indexKeys(document_, field) {
    if (!Object.hasOwn(document_, field)) return [];
    const value = document_[field];
    return Array.isArray(value) ? [...new Set(value.map(indexKey))] : [indexKey(value)];
  }

  /** Return an index file with one document changed (null deletes it). */
  function applyIndex(index, collection, field, id, document_, now) {
    const values = new Map(Object.entries(index.values || {}));
    const ids = new Map(Object.entries(index.ids || {}));
    for (const key of ids.get(id) || []) {
      const rest = (values.get(key) || []).filter((other) => other !== id);
      if (rest.length) values.set(key, rest);
      else values.delete(key);
    }
    ids.delete(id);
    const keys = document_ === null ? [] : indexKeys(document_, field);
    if (keys.length) ids.set(id, keys);
    for (const key of keys) {
      values.set(key, [...new Set([...(values.get(key) || []), id])].sort(compare));
    }
    return { _index: field, collection, updated_at: now, values, ids };
  }

  /** Return a manifest file with one document changed (null deletes it). */
  function applyManifest(manifest, collection, id, document_, now) {
    const documents = new Map(Object.entries(manifest.documents || {}));
    const ids = new Set(manifest.ids || []);
    /* For legacy manifests, only fields present in every row are known to be covered. */
    const surviving = [...ids].filter((docId) => document_ !== null || docId !== id);
    const rows = (surviving.length ? surviving : [...ids]).map((docId) => documents.get(docId));
    const fields = Array.isArray(manifest.fields)
      ? manifest.fields
      : rows.length && rows.every(Boolean)
        ? Object.keys(rows[0])
            .filter((field) => rows.every((row) => Object.hasOwn(row, field)))
            .sort(compare)
        : [];
    ids.delete(id);
    documents.delete(id);
    if (document_ !== null) {
      ids.add(id);
      if (fields.length) {
        const known = fields.filter((field) => Object.hasOwn(document_, field));
        documents.set(id, Object.fromEntries(known.map((field) => [field, document_[field]])));
      }
    }
    const ordered = [...ids].sort(compare);
    return { collection, updated_at: now, count: ordered.length, fields, ids: ordered, documents };
  }

  /**
   * Where a new document goes, given the paths of the existing ones (relative
   * to the data root): sharding is a client setting that is not stored.
   */
  function newPath(paths, collection, id) {
    if (!paths.length) {
      throw new Error("cannot tell how this repository shards its documents; create a document with your configured GitDb client first");
    }
    const parsed = paths.map((path) => {
      const parts = path.split("/");
      return { path, directories: parts.slice(1, -1), id: parts.at(-1).slice(0, -5) };
    });
    const depth = parsed.reduce((most, item) => Math.max(most, item.directories.length), 0);
    const names = parsed.flatMap((item) => item.directories);
    const width = names.reduce((widest, name) => Math.max(widest, name.length), 0) || 2;
    const longest = parsed.reduce((length, item) => Math.max(length, item.id.length), 0);
    const place = (name, document_) => {
      const shards = [];
      for (let level = 0; level < depth; level++) {
        const shard = document_.slice(level * width, (level + 1) * width);
        if (shard) shards.push(shard);
      }
      return [name, ...shards, `${document_}.json`].join("/");
    };
    /* With only short ids, deeper levels would not show. */
    const odd =
      depth && longest <= depth * width
        ? parsed[0]
        : parsed.find((item) => place(item.path.split("/")[0], item.id) !== item.path);
    if (odd) {
      throw new Error(`cannot tell how this repository shards its documents (see ${odd.path})`);
    }
    return place(collection, id);
  }

  /** A sortable id for a new document (ULID, like the Python client). */
  function newId(now = Date.now()) {
    const alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
    let time = "";
    for (let rest = now, i = 0; i < 10; i++, rest = Math.floor(rest / 32)) {
      time = alphabet[rest % 32] + time;
    }
    const random = crypto.getRandomValues(new Uint8Array(16));
    return time + Array.from(random, (byte) => alphabet[byte % 32]).join("");
  }

  globalThis.GitDbDocuments = {
    isValidName, compare, serialize, parse, editable, withMetadata,
    indexKey, applyIndex, applyManifest, newPath, newId,
  };
})();
