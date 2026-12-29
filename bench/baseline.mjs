#!/usr/bin/env node
// Node.js v25 baseline for MCP Streamable HTTP (100% parity with blood-mcp-http, zero external deps).

import * as fs from "node:fs";
import * as http from "node:http";
import * as net from "node:net";
import * as readline from "node:readline";

const SCHEMA_VERSION = "blood-mcp-http/v1";
const MAX_PAYLOAD_BYTES = 1048576;
const DEFAULT_RATE_LIMIT_MAX = 60;
const DEFAULT_RATE_LIMIT_WINDOW_MS = 10000;
const MAX_SSE_HISTORY = 256;
const MAX_SESSIONS = 1024;
const MAX_TASKS_PER_SESSION = 256;
const MAX_SUBSCRIPTIONS_PER_SESSION = 64;
const MAX_SCHEMA_DEPTH = 128;

const PROTO_2025_03_26 = "2025-03-26";
const PROTO_2025_06_18 = "2025-06-18";
const PROTO_2025_11_25 = "2025-11-25";
const PROTO_2026_07_28 = "2026-07-28";
const SUPPORTED_VERSIONS = new Set([
  PROTO_2026_07_28,
  PROTO_2025_11_25,
  PROTO_2025_06_18,
  PROTO_2025_03_26,
]);

const TASK_STATUSES = new Set([
  "submitted",
  "working",
  "input_required",
  "completed",
  "failed",
  "cancelled",
]);

const VALID_TASK_TRANSITIONS = {
  submitted: new Set(["working", "input_required", "completed", "failed", "cancelled"]),
  working: new Set(["input_required", "completed", "failed", "cancelled"]),
  input_required: new Set(["working", "completed", "failed", "cancelled"]),
  completed: new Set(),
  failed: new Set(),
  cancelled: new Set(),
};

const JSONRPC_TOP_FIELDS = new Set(["jsonrpc", "id", "method", "params", "result", "error"]);
const LISTEN_FIELDS = new Set([
  "toolsListChanged",
  "promptsListChanged",
  "resourcesListChanged",
  "resourceSubscriptions",
  "includeTasks",
  "_meta",
]);
const HTTP_REQ_FIELDS = new Set(["method", "path", "headers", "body", "now_ms", "remote_is_loopback"]);
const HTTP_HDR_FIELDS = new Set(["name", "value"]);
const ENGINE_CFG_FIELDS = new Set([
  "allowed_origins",
  "allowed_hosts",
  "allow_delete_session",
  "max_payload_bytes",
  "rate_limit_max",
  "rate_limit_window_ms",
]);
const DISPATCH_ENVELOPE_FIELDS = new Set(["config", "requests"]);
const SESSION_CMD_FIELDS = new Set([
  "op",
  "req",
  "schema_json",
  "instance_json",
  "protocol_version",
  "payload_json",
  "session_id",
  "method",
  "params_json",
  "resource_uri",
  "task_id",
  "status",
  "detail",
]);

const DIGITS_RE = /^[0-9]+$/;
const Q_RE = /^(?:1(?:\.0{1,3})?|0(?:\.[0-9]{1,3})?)$/;

class ProtocolErr extends Error {
  constructor(status, code, detail) {
    super(detail);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

class JsonRpcErr extends Error {
  constructor(status, code, detail) {
    super(detail);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

class SchemaErr extends Error {
  constructor(detail, path) {
    super(detail);
    this.detail = detail;
    this.path = path;
  }
}

class CliInputErr extends Error {}

function isPlainObject(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

// Strict RFC 8259 duplicate-key check + tracking whether any number had a '.'
function checkNoDuplicateKeys(text) {
  const n = text.length;
  let i = 0;

  function skipWs() {
    while (i < n) {
      const c = text.charCodeAt(i);
      if (c === 32 || c === 9 || c === 10 || c === 13) i++;
      else break;
    }
  }

  function parseString() {
    const start = i;
    i++;
    let hasEscape = false;
    while (i < n) {
      const c = text.charCodeAt(i);
      if (c === 34) {
        i++;
        if (!hasEscape) return text.slice(start + 1, i - 1);
        return JSON.parse(text.slice(start, i));
      }
      if (c === 92) {
        hasEscape = true;
        i += 2;
      } else {
        i++;
      }
    }
    throw new Error("unterminated JSON string");
  }

  function scanValue() {
    skipWs();
    if (i >= n) throw new Error("unexpected end of JSON");
    const c = text.charCodeAt(i);
    if (c === 123) {
      i++;
      skipWs();
      const seen = new Set();
      if (i < n && text.charCodeAt(i) === 125) {
        i++;
        return;
      }
      while (i < n) {
        skipWs();
        if (text.charCodeAt(i) !== 34) throw new Error("expected object key");
        const key = parseString();
        if (seen.has(key)) throw new Error(`duplicate JSON key: ${key}`);
        seen.add(key);
        skipWs();
        if (text.charCodeAt(i) !== 58) throw new Error("expected ':'");
        i++;
        scanValue();
        skipWs();
        if (text.charCodeAt(i) === 44) i++;
        else if (text.charCodeAt(i) === 125) {
          i++;
          return;
        } else throw new Error("expected ',' or '}'");
      }
      throw new Error("unterminated JSON object");
    } else if (c === 91) {
      i++;
      skipWs();
      if (i < n && text.charCodeAt(i) === 93) {
        i++;
        return;
      }
      while (i < n) {
        scanValue();
        skipWs();
        if (text.charCodeAt(i) === 44) i++;
        else if (text.charCodeAt(i) === 93) {
          i++;
          return;
        } else throw new Error("expected ',' or ']'");
      }
      throw new Error("unterminated JSON array");
    } else if (c === 34) {
      parseString();
    } else {
      while (i < n) {
        const ch = text.charCodeAt(i);
        if (ch === 44 || ch === 93 || ch === 125 || ch === 32 || ch === 9 || ch === 10 || ch === 13) {
          break;
        }
        i++;
      }
    }
  }

  scanValue();
  skipWs();
  if (i !== n) throw new Error("trailing tokens after JSON document");
}

function checkJsonDepth(value, maxDepth = MAX_SCHEMA_DEPTH) {
  if (value === null || typeof value !== "object") return;
  const stack = [[value, 0]];
  while (stack.length > 0) {
    const [cur, depth] = stack.pop();
    if (depth > maxDepth) throw new Error(`JSON nesting depth exceeds ${maxDepth}`);
    const nxt = depth + 1;
    if (Array.isArray(cur)) {
      for (let i = 0; i < cur.length; i++) {
        if (cur[i] !== null && typeof cur[i] === "object") stack.push([cur[i], nxt]);
      }
    } else {
      const vals = Object.values(cur);
      for (let i = 0; i < vals.length; i++) {
        if (vals[i] !== null && typeof vals[i] === "object") stack.push([vals[i], nxt]);
      }
    }
  }
}

function parseStrictJsonStr(text, maxBytes = MAX_PAYLOAD_BYTES) {
  const byteLen = Buffer.byteLength(text, "utf8");
  if (byteLen > maxBytes) {
    throw new ProtocolErr(413, "payload_too_large", `payload size ${byteLen} exceeds limit ${maxBytes}`);
  }
  if (!text || !text.trim()) {
    throw new Error("empty JSON input");
  }
  const val = JSON.parse(text);
  checkJsonDepth(val, MAX_SCHEMA_DEPTH);
  checkNoDuplicateKeys(text);
  return val;
}

// Parse while recording raw number tokens that contain a decimal point (e.g. 1.0)
function parseStrictJsonWithFrac(text, maxBytes = MAX_PAYLOAD_BYTES) {
  const byteLen = Buffer.byteLength(text, "utf8");
  if (byteLen > maxBytes) {
    throw new ProtocolErr(413, "payload_too_large", `payload size ${byteLen} exceeds limit ${maxBytes}`);
  }
  if (!text || !text.trim()) {
    throw new Error("empty JSON input");
  }
  let idHasDot = false;
  const val = JSON.parse(text, (k, v, ctx) => {
    if (k === "id" && typeof v === "number" && ctx && typeof ctx.source === "string") {
      if (ctx.source.includes(".")) idHasDot = true;
    }
    return v;
  });
  checkJsonDepth(val, MAX_SCHEMA_DEPTH);
  checkNoDuplicateKeys(text);
  return { val, idHasDot };
}

function compactJson(obj) {
  return JSON.stringify(obj);
}

function negotiateProtoVersion(requested) {
  if (SUPPORTED_VERSIONS.has(requested)) return requested;
  return PROTO_2025_11_25;
}

function isAtLeast20250618(ver) {
  return ver === PROTO_2025_06_18 || ver === PROTO_2025_11_25 || ver === PROTO_2026_07_28;
}

function isAtLeast20251125(ver) {
  return ver === PROTO_2025_11_25 || ver === PROTO_2026_07_28;
}

function defaultEngineConfig() {
  return {
    allowed_origins: ["http://127.0.0.1", "http://localhost", "http://[::1]"],
    allowed_hosts: ["127.0.0.1", "localhost", "[::1]"],
    allow_delete_session: true,
    max_payload_bytes: MAX_PAYLOAD_BYTES,
    rate_limit_max: DEFAULT_RATE_LIMIT_MAX,
    rate_limit_window_ms: DEFAULT_RATE_LIMIT_WINDOW_MS,
  };
}

function countUtf8Scalars(s) {
  let count = 0;
  for (const _cp of s) count++;
  return count;
}

function matchesSingleType(val, expected, path) {
  if (expected === "null") return val === null;
  if (expected === "boolean") return typeof val === "boolean";
  if (expected === "string") return typeof val === "string";
  if (expected === "array") return Array.isArray(val);
  if (expected === "object") return isPlainObject(val);
  if (expected === "number") return typeof val === "number" && Number.isFinite(val);
  if (expected === "integer") return typeof val === "number" && Number.isFinite(val) && Math.trunc(val) === val;
  throw new SchemaErr(`unsupported schema type: ${expected}`, path);
}

function jsonValuesEqual(a, b) {
  if (a === b) return true;
  if (typeof a !== typeof b || a === null || b === null) return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    return a.every((x, idx) => jsonValuesEqual(x, b[idx]));
  }
  if (typeof a === "object") {
    const ka = Object.keys(a);
    const kb = Object.keys(b);
    if (ka.length !== kb.length) return false;
    return ka.every((k) => Object.prototype.hasOwnProperty.call(b, k) && jsonValuesEqual(a[k], b[k]));
  }
  return false;
}

function validateSchemaObj(schema, instance, path = "", depth = 0) {
  if (depth > MAX_SCHEMA_DEPTH) throw new SchemaErr("schema recursion depth exceeded", path);
  if (typeof schema === "boolean") {
    if (!schema) throw new SchemaErr("value rejected by false schema", path);
    return;
  }
  if (!isPlainObject(schema)) throw new SchemaErr("schema must be an object or boolean", path);

  if ("type" in schema) {
    const t = schema.type;
    if (typeof t === "string") {
      if (!matchesSingleType(instance, t, path)) throw new SchemaErr(`expected type ${t}`, path);
    } else if (Array.isArray(t)) {
      let matched = false;
      for (const elem of t) {
        if (typeof elem !== "string") throw new SchemaErr("type array elements must be strings", path);
        if (matchesSingleType(instance, elem, path)) matched = true;
      }
      if (!matched) throw new SchemaErr("value does not match any allowed schema type", path);
    } else {
      throw new SchemaErr("schema type must be a string or array of strings", path);
    }
  }

  if ("enum" in schema) {
    const enumVals = schema.enum;
    if (!Array.isArray(enumVals)) throw new SchemaErr("schema enum must be an array", path);
    if (!enumVals.some((item) => jsonValuesEqual(instance, item))) {
      throw new SchemaErr("value is not in enum", path);
    }
  }

  if (typeof instance === "string") {
    const slen = countUtf8Scalars(instance);
    if ("minLength" in schema) {
      const ml = schema.minLength;
      if (typeof ml !== "number" || !Number.isInteger(ml) || ml < 0) throw new SchemaErr("minLength must be u64", path);
      if (slen < ml) throw new SchemaErr(`string length ${slen} is less than minLength ${ml}`, path);
    }
    if ("maxLength" in schema) {
      const xl = schema.maxLength;
      if (typeof xl !== "number" || !Number.isInteger(xl) || xl < 0) throw new SchemaErr("maxLength must be u64", path);
      if (slen > xl) throw new SchemaErr(`string length ${slen} exceeds maxLength ${xl}`, path);
    }
  }

  if (typeof instance === "number") {
    if ("minimum" in schema) {
      const mn = schema.minimum;
      if (typeof mn !== "number") throw new SchemaErr("minimum must be number", path);
      if (instance < mn) throw new SchemaErr("number is less than minimum", path);
    }
    if ("maximum" in schema) {
      const mx = schema.maximum;
      if (typeof mx !== "number") throw new SchemaErr("maximum must be number", path);
      if (instance > mx) throw new SchemaErr("number exceeds maximum", path);
    }
  }

  if (Array.isArray(instance) && "items" in schema) {
    const itemsSchema = schema.items;
    for (let idx = 0; idx < instance.length; idx++) {
      validateSchemaObj(itemsSchema, instance[idx], `${path}/${idx}`, depth + 1);
    }
  }

  if (isPlainObject(instance)) {
    const props = schema.properties;
    if (props !== undefined && !isPlainObject(props)) {
      throw new SchemaErr("schema properties must be an object", path);
    }
    const addProps = schema.additionalProperties;
    for (const [k, v] of Object.entries(instance)) {
      const childPath = `${path}/${k}`;
      if (props && Object.prototype.hasOwnProperty.call(props, k)) {
        validateSchemaObj(props[k], v, childPath, depth + 1);
      } else if (addProps !== undefined) {
        if (typeof addProps === "boolean") {
          if (!addProps) throw new SchemaErr(`additional property '${k}' is not allowed`, childPath);
        } else if (isPlainObject(addProps)) {
          validateSchemaObj(addProps, v, childPath, depth + 1);
        } else {
          throw new SchemaErr("additionalProperties must be a boolean or schema object", path);
        }
      }
    }

    if ("required" in schema) {
      const reqList = schema.required;
      if (!Array.isArray(reqList)) throw new SchemaErr("schema required must be an array", path);
      for (const reqName of reqList) {
        if (typeof reqName !== "string") throw new SchemaErr("required items must be strings", path);
        if (!Object.prototype.hasOwnProperty.call(instance, reqName)) {
          throw new SchemaErr(`missing required property '${reqName}'`, `${path}/${reqName}`);
        }
      }
    }
  }
}

function validateSchemaStr(schemaJson, instanceJson) {
  let schemaObj;
  let instObj;
  try {
    schemaObj = parseStrictJsonStr(schemaJson);
    instObj = parseStrictJsonStr(instanceJson);
  } catch (err) {
    throw new SchemaErr(err.detail || err.message, "");
  }
  // Check integer type against fractional syntax (e.g. 1.0)
  validateSchemaObj(schemaObj, instObj, "", 0);
}

function getHeadersCi(headers, target) {
  const tl = target.toLowerCase();
  const out = [];
  for (const h of headers) {
    if (h.name.toLowerCase() === tl) out.push(h.value);
  }
  return out;
}

function getSingleHeaderCi(headers, target, dupStatus) {
  const vals = getHeadersCi(headers, target);
  if (vals.length === 0) return null;
  if (vals.length === 1) return vals[0];
  throw new ProtocolErr(dupStatus, "duplicate_header", `duplicate ${target} header`);
}

function parsePortStrict(portStr) {
  if (!portStr || portStr.length > 5 || !DIGITS_RE.test(portStr)) return null;
  const val = Number.parseInt(portStr, 10);
  if (val === 0 || val > 65535) return null;
  return val;
}

function hasForbiddenAuthorityChars(s) {
  if (!s) return true;
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    if (c <= 32 || c === 127 || c === 64 || c === 47 || c === 63 || c === 35 || c === 92) {
      return true;
    }
  }
  return false;
}

function parseAuthorityHostPort(auth) {
  if (hasForbiddenAuthorityChars(auth)) return null;
  if (auth.startsWith("[")) {
    const endIdx = auth.indexOf("]");
    if (endIdx <= 1) return null;
    if (auth.slice(1, endIdx).includes("[")) return null;
    const hostLower = auth.slice(0, endIdx + 1).toLowerCase();
    const rest = auth.slice(endIdx + 1);
    if (!rest) return [hostLower, null];
    if (!rest.startsWith(":")) return null;
    const p = parsePortStrict(rest.slice(1));
    if (p === null) return null;
    return [hostLower, p];
  }
  if (auth.includes("]")) return null;
  const firstColon = auth.indexOf(":");
  if (firstColon !== -1) {
    if (firstColon === 0) return null;
    if (auth.indexOf(":", firstColon + 1) !== -1) return null;
    const hostLower = auth.slice(0, firstColon).toLowerCase();
    const p = parsePortStrict(auth.slice(firstColon + 1));
    if (p === null) return null;
    return [hostLower, p];
  }
  return [auth.toLowerCase(), null];
}

function validateHostHeader(headers, config) {
  const hostVal = getSingleHeaderCi(headers, "host", 403);
  if (hostVal === null) throw new ProtocolErr(403, "missing_host", "Host header is required");
  const parsed = parseAuthorityHostPort(hostVal);
  if (parsed === null) throw new ProtocolErr(403, "invalid_host", "invalid Host header authority");
  const [hostLower, portOpt] = parsed;
  const fullHost = portOpt !== null ? `${hostLower}:${portOpt}` : hostLower;
  const allowedLower = config.allowed_hosts.map((e) => e.toLowerCase());
  if (!allowedLower.includes(hostLower) && !allowedLower.includes(fullHost)) {
    throw new ProtocolErr(403, "forbidden_host", `Host '${hostVal}' is not in allowed_hosts`);
  }
}

function validateOriginHeader(headers, config) {
  const originVal = getSingleHeaderCi(headers, "origin", 403);
  if (originVal === null) return;
  if (!originVal || originVal.toLowerCase() === "null") {
    throw new ProtocolErr(403, "forbidden_origin", "null or empty Origin header is forbidden");
  }
  const sepIdx = originVal.indexOf("://");
  if (sepIdx === -1) {
    throw new ProtocolErr(403, "invalid_origin", "Origin must include scheme://authority");
  }
  const schemeLower = originVal.slice(0, sepIdx).toLowerCase();
  const after = originVal.slice(sepIdx + 3);
  if (schemeLower !== "http" && schemeLower !== "https") {
    throw new ProtocolErr(403, "forbidden_origin_scheme", "unsupported Origin scheme");
  }
  if (after.includes("://")) {
    throw new ProtocolErr(403, "invalid_origin", "malformed Origin authority");
  }
  const parsed = parseAuthorityHostPort(after);
  if (parsed === null) {
    throw new ProtocolErr(403, "invalid_origin", "Origin authority contains forbidden characters or invalid port");
  }
  const [hostLower, portOpt] = parsed;
  const baseOrigin = `${schemeLower}://${hostLower}`;
  const fullOrigin = portOpt !== null ? `${baseOrigin}:${portOpt}` : baseOrigin;
  const allowedLower = config.allowed_origins.map((e) => e.toLowerCase());
  if (!allowedLower.includes(baseOrigin) && !allowedLower.includes(fullOrigin)) {
    throw new ProtocolErr(403, "forbidden_origin", `Origin '${originVal}' is not allowed`);
  }
}

function validateContentLengthAndSize(headers, bodyLen, maxBytes) {
  const rawCl = getSingleHeaderCi(headers, "content-length", 400);
  if (rawCl !== null) {
    const trimmed = rawCl.trim();
    if (!trimmed) throw new ProtocolErr(400, "invalid_content_length", "empty Content-Length header");
    if (!DIGITS_RE.test(trimmed)) {
      throw new ProtocolErr(400, "invalid_content_length", "Content-Length must be a non-negative integer");
    }
    const clVal = Number.parseInt(trimmed, 10);
    if (!Number.isSafeInteger(clVal) || clVal > maxBytes || bodyLen > maxBytes) {
      const sz = Math.max(Number.isFinite(clVal) ? clVal : maxBytes + 1, bodyLen);
      throw new ProtocolErr(413, "payload_too_large", `payload size ${sz} exceeds limit ${maxBytes}`);
    }
    if (clVal !== bodyLen) {
      throw new ProtocolErr(
        400,
        "content_length_mismatch",
        `Content-Length ${clVal} does not match body length ${bodyLen}`
      );
    }
  } else if (bodyLen > maxBytes) {
    throw new ProtocolErr(413, "payload_too_large", `payload size ${bodyLen} exceeds limit ${maxBytes}`);
  }
}

function validateContentTypePost(headers) {
  const ct = getSingleHeaderCi(headers, "content-type", 415);
  if (ct === null) {
    throw new ProtocolErr(415, "unsupported_media_type", "Content-Type: application/json is required");
  }
  const parts = ct.split(";");
  if (parts.length === 0 || parts[0].trim().toLowerCase() !== "application/json") {
    throw new ProtocolErr(415, "unsupported_media_type", "Content-Type must be application/json");
  }
  for (let i = 1; i < parts.length; i++) {
    const p = parts[i].trim();
    if (!p) continue;
    const eqIdx = p.indexOf("=");
    if (eqIdx === -1) {
      throw new ProtocolErr(415, "unsupported_media_type", "invalid Content-Type parameter");
    }
    const pname = p.slice(0, eqIdx).trim().toLowerCase();
    let pval = p.slice(eqIdx + 1).trim();
    if (pname === "charset") {
      if (pval.length >= 2 && pval.startsWith('"') && pval.endsWith('"')) {
        pval = pval.slice(1, -1);
      }
      if (pval.toLowerCase() !== "utf-8") {
        throw new ProtocolErr(415, "unsupported_charset", "Content-Type charset must be utf-8");
      }
    }
  }
}

function parseQValue(rawQ) {
  const q = rawQ.trim();
  if (!Q_RE.test(q)) return null;
  if (q.startsWith("1")) return [true, true];
  if (q === "0" || q === "0.0" || q === "0.00" || q === "0.000") return [true, false];
  return [true, q.slice(2).split("").some((ch) => ch !== "0")];
}

function validateAcceptHeader(headers, method) {
  const acceptVals = getHeadersCi(headers, "accept");
  if (acceptVals.length === 0) {
    throw new ProtocolErr(406, "not_acceptable", "missing Accept header");
  }
  let hasJson = false;
  let hasSse = false;
  let jsonRejected = false;
  let sseRejected = false;

  for (const hv of acceptVals) {
    for (const rawItem of hv.split(",")) {
      const item = rawItem.trim();
      if (!item) continue;
      const segs = item.split(";");
      const mediaRange = segs[0].trim().toLowerCase();
      let qPositive = true;
      let qValid = true;
      for (let i = 1; i < segs.length; i++) {
        const param = segs[i].trim();
        if (!param) continue;
        const eqIdx = param.indexOf("=");
        if (eqIdx === -1) continue;
        const pname = param.slice(0, eqIdx).trim().toLowerCase();
        const pval = param.slice(eqIdx + 1);
        if (pname === "q") {
          const parsed = parseQValue(pval);
          if (parsed === null) qValid = false;
          else qPositive = parsed[1];
        }
      }
      if (!qValid) continue;
      if (mediaRange === "application/json") {
        if (qPositive) {
          if (!jsonRejected) hasJson = true;
        } else {
          jsonRejected = true;
          hasJson = false;
        }
      } else if (mediaRange === "text/event-stream") {
        if (qPositive) {
          if (!sseRejected) hasSse = true;
        } else {
          sseRejected = true;
          hasSse = false;
        }
      }
    }
  }

  if (method === "POST") {
    if (!(hasJson && hasSse)) {
      throw new ProtocolErr(
        406,
        "not_acceptable",
        "POST /mcp requires Accept with both application/json and text/event-stream (q > 0)"
      );
    }
  } else if (method === "GET") {
    if (!hasSse) {
      throw new ProtocolErr(406, "not_acceptable", "GET /mcp requires Accept with text/event-stream (q > 0)");
    }
  }
}

function validateHttpSecurity(req, config) {
  if (req.path !== "/mcp") {
    throw new ProtocolErr(404, "not_found", `unknown endpoint path '${req.path}'`);
  }
  const method = req.method;
  if (method === "POST" || method === "GET") {
    // allowed
  } else if (method === "DELETE") {
    if (!config.allow_delete_session) {
      throw new ProtocolErr(405, "method_not_allowed", "DELETE /mcp is disabled");
    }
  } else {
    throw new ProtocolErr(405, "method_not_allowed", `method '${method}' is not allowed on /mcp`);
  }

  if (!req.remote_is_loopback) {
    throw new ProtocolErr(403, "forbidden_remote", "non-loopback remote address is forbidden");
  }
  validateHostHeader(req.headers, config);
  validateOriginHeader(req.headers, config);

  if (method === "POST") {
    const bodyLen = Buffer.byteLength(req.body, "utf8");
    validateContentLengthAndSize(req.headers, bodyLen, config.max_payload_bytes);
    validateContentTypePost(req.headers);
    validateAcceptHeader(req.headers, "POST");
  } else if (method === "GET") {
    validateAcceptHeader(req.headers, "GET");
  }
}

function validateProtocolVersionHeader(headers, sessionVer) {
  const vStr = getSingleHeaderCi(headers, "mcp-protocol-version", 400);
  if (vStr !== null) {
    if (!SUPPORTED_VERSIONS.has(vStr)) {
      throw new ProtocolErr(400, "invalid_protocol_version", `unsupported MCP-Protocol-Version '${vStr}'`);
    }
    if (vStr !== sessionVer) {
      throw new ProtocolErr(
        400,
        "protocol_version_mismatch",
        `MCP-Protocol-Version '${vStr}' does not match session version`
      );
    }
  } else if (isAtLeast20250618(sessionVer)) {
    throw new ProtocolErr(
      400,
      "missing_protocol_version",
      "MCP-Protocol-Version header is required for >= 2025-06-18"
    );
  }
}

function validateIdVal(val) {
  if (typeof val === "string") return val;
  if (typeof val === "number") {
    if (!Number.isFinite(val) || Math.trunc(val) !== val) {
      throw new JsonRpcErr(400, -32600, "JSON-RPC id must not be a fractional float");
    }
    return val;
  }
  throw new JsonRpcErr(400, -32600, "JSON-RPC id must be a string or integer");
}

function validateJsonRpcItem(item, inBatch, idHasDot) {
  if (!isPlainObject(item)) {
    throw new JsonRpcErr(400, -32600, "JSON-RPC item must be an object");
  }
  for (const k of Object.keys(item)) {
    if (!JSONRPC_TOP_FIELDS.has(k)) {
      throw new JsonRpcErr(400, -32600, `unknown JSON-RPC top-level field: ${k}`);
    }
  }
  if (!("jsonrpc" in item)) throw new JsonRpcErr(400, -32600, "missing required jsonrpc field");
  if (typeof item.jsonrpc !== "string") throw new JsonRpcErr(400, -32600, "jsonrpc must be a string");
  if (item.jsonrpc !== "2.0") throw new JsonRpcErr(400, -32600, "jsonrpc must be '2.0'");

  const hasId = "id" in item;
  if (hasId && idHasDot) {
    throw new JsonRpcErr(400, -32600, "JSON-RPC id must not be a fractional float");
  }
  const idVal = hasId ? validateIdVal(item.id) : null;

  const hasMethod = "method" in item;
  const hasParams = "params" in item;
  const hasResult = "result" in item;
  const hasError = "error" in item;

  if (hasError && !isPlainObject(item.error)) {
    throw new JsonRpcErr(400, -32600, "JSON-RPC error field must be an object");
  }

  if (hasMethod) {
    const m = item.method;
    if (typeof m !== "string") throw new JsonRpcErr(400, -32600, "method must be a string");
    if (!m) throw new JsonRpcErr(400, -32600, "method must not be empty");
    if (hasResult || hasError) {
      throw new JsonRpcErr(400, -32600, "JSON-RPC request must not include result or error");
    }
    const paramsVal = item.params;
    const paramsIsObj = isPlainObject(paramsVal);
    const paramsIsArr = Array.isArray(paramsVal);
    if (m === "initialize") {
      if (inBatch) throw new JsonRpcErr(400, -32600, "initialize is forbidden inside a batch");
      if (!hasId) throw new JsonRpcErr(400, -32600, "initialize must include an id");
      if (!hasParams || !paramsIsObj) throw new JsonRpcErr(400, -32602, "initialize requires an object params");
      const pv = paramsVal.protocolVersion;
      if (pv === undefined) throw new JsonRpcErr(400, -32602, "initialize missing params.protocolVersion");
      if (typeof pv !== "string" || !pv) {
        throw new JsonRpcErr(400, -32602, "initialize params.protocolVersion must be a string");
      }
      return {
        is_notification: false,
        is_client_response: false,
        id: idVal,
        method: m,
        params: paramsVal,
        init_protocol_version: pv,
      };
    }
    if (hasParams && !(paramsIsObj || paramsIsArr)) {
      throw new JsonRpcErr(400, -32600, "JSON-RPC params must be an object or array");
    }
    return {
      is_notification: !hasId,
      is_client_response: false,
      id: idVal,
      method: m,
      params: paramsVal === undefined ? null : paramsVal,
      init_protocol_version: null,
    };
  }

  if (hasParams) throw new JsonRpcErr(400, -32600, "JSON-RPC response must not include params");
  if (!hasId) throw new JsonRpcErr(400, -32600, "missing method in JSON-RPC request");
  if (hasResult === hasError) {
    throw new JsonRpcErr(400, -32600, "JSON-RPC message must have method or exactly one of result/error");
  }
  return {
    is_notification: false,
    is_client_response: true,
    id: idVal,
    method: "",
    params: null,
    init_protocol_version: null,
  };
}

function parseJsonRpcPayload(rawText, maxBytes, allowBatch) {
  const byteLen = Buffer.byteLength(rawText, "utf8");
  if (byteLen > maxBytes) {
    throw new JsonRpcErr(413, -32600, `payload size ${byteLen} exceeds limit ${maxBytes}`);
  }
  let parsed;
  try {
    parsed = parseStrictJsonWithFrac(rawText, maxBytes);
  } catch (err) {
    if (err instanceof ProtocolErr) throw new JsonRpcErr(413, -32600, err.detail);
    throw new JsonRpcErr(400, -32700, err.message);
  }
  const { val: doc, idHasDot } = parsed;
  if (isPlainObject(doc)) {
    return [false, [validateJsonRpcItem(doc, false, idHasDot)]];
  }
  if (Array.isArray(doc)) {
    if (!allowBatch) {
      throw new JsonRpcErr(400, -32600, "JSON-RPC batching is not permitted for this session/protocol version");
    }
    if (doc.length === 0) {
      throw new JsonRpcErr(400, -32600, "JSON-RPC batch array must not be empty");
    }
    return [true, doc.map((el) => validateJsonRpcItem(el, true, idHasDot))];
  }
  throw new JsonRpcErr(400, -32600, "JSON-RPC payload must be an object or array");
}

function formatSseEvent(ev) {
  if (ev.id.includes("\n") || ev.id.includes("\r")) {
    throw new ProtocolErr(400, "invalid_sse_id", "SSE event id must not contain CR or LF");
  }
  if (ev.event.includes("\n") || ev.event.includes("\r")) {
    throw new ProtocolErr(400, "invalid_sse_event", "SSE event name must not contain CR or LF");
  }
  let out = "";
  if (ev.id) out += `id: ${ev.id}\n`;
  if (ev.event) out += `event: ${ev.event}\n`;
  for (let line of ev.data.split("\n")) {
    if (line.endsWith("\r")) line = line.slice(0, -1);
    out += `data: ${line}\n`;
  }
  out += "\n";
  return out;
}

function formatSseStream(events) {
  return events.map(formatSseEvent).join("");
}

function taskWire(rec) {
  const out = {
    taskId: rec.task_id,
    status: rec.status,
  };
  if (rec.status_message !== null) out.statusMessage = rec.status_message;
  out.pollInterval = rec.poll_interval_ms;
  out.createdAt = rec.created_at_ms;
  out.lastUpdatedAt = rec.last_updated_at_ms;
  if (rec.input_prompt !== null) out.inputPrompt = rec.input_prompt;
  if (rec.input_schema_obj !== null) out.inputSchema = rec.input_schema_obj;
  if (rec.result_obj !== null) out.result = rec.result_obj;
  if (rec.error_obj !== null) out.error = rec.error_obj;
  return out;
}

function transitionTask(rec, nextStatus, detail, nowMs) {
  const cur = rec.status;
  const allowed = VALID_TASK_TRANSITIONS[cur];
  if (!TASK_STATUSES.has(nextStatus) || !allowed || !allowed.has(nextStatus)) {
    throw new ProtocolErr(400, "task_transition_error", `illegal task transition ${cur} -> ${nextStatus}`);
  }
  rec.status = nextStatus;
  rec.last_updated_at_ms = nowMs;
  if (detail !== null) rec.status_message = detail;
}

function subscriptionMatches(sub, method, resourceUri) {
  if (method === "notifications/tools/list_changed") return Boolean(sub.tools_list_changed);
  if (method === "notifications/prompts/list_changed") return Boolean(sub.prompts_list_changed);
  if (method === "notifications/resources/list_changed") return Boolean(sub.resources_list_changed);
  if (method === "notifications/resources/updated") {
    return resourceUri !== null && sub.resource_uris.includes(resourceUri);
  }
  if (method === "notifications/tasks" || method === "notifications/tasks/status") {
    return Boolean(sub.include_tasks);
  }
  return false;
}

class McpHttpEngine {
  constructor(config = null) {
    this.config = config ? { ...config } : defaultEngineConfig();
    this.tools = [
      {
        name: "echo_validated",
        description: "Echo validated message, count, mode, and optional tags",
        input_schema_obj: {
          type: "object",
          required: ["message", "count", "mode"],
          additionalProperties: false,
          properties: {
            message: { type: "string", minLength: 1, maxLength: 256 },
            count: { type: "integer", minimum: 1, maximum: 100 },
            mode: { type: "string", enum: ["fast", "safe"] },
            tags: { type: "array", items: { type: "string", minLength: 1 } },
          },
        },
        task_support: "forbidden",
      },
      {
        name: "approval_task",
        description: "Deterministic task requiring human approval input",
        input_schema_obj: {
          type: "object",
          required: ["action"],
          additionalProperties: false,
          properties: {
            action: { type: "string", minLength: 1 },
            auto_advance: { type: "boolean" },
          },
        },
        task_support: "required",
      },
    ];
    this.sessions = new Map();
    this.activeSessionCount = 0;
    this.nextReqId = 1;
    this.nextSessionNum = 1;
    this.nextTaskNum = 1;
    this.nextSubNum = 1;
  }

  _finishJson(status, sessionId, protoVersion, body, extraHeaders = []) {
    return {
      status,
      headers: extraHeaders,
      content_type: "application/json",
      body,
      sse_events: [],
      session_id: sessionId,
      protocol_version: protoVersion,
    };
  }

  _finishSse(status, sessionId, protoVersion, events, extraHeaders = []) {
    const headers = [...extraHeaders];
    if (!headers.some((h) => h.name.toLowerCase() === "cache-control")) {
      headers.push({ name: "Cache-Control", value: "no-cache" });
    }
    return {
      status,
      headers,
      content_type: "text/event-stream",
      body: formatSseStream(events),
      sse_events: [...events],
      session_id: sessionId,
      protocol_version: protoVersion,
    };
  }

  _finishEmpty(status, sessionId, protoVersion, extraHeaders = []) {
    return {
      status,
      headers: extraHeaders,
      content_type: "",
      body: "",
      sse_events: [],
      session_id: sessionId,
      protocol_version: protoVersion,
    };
  }

  _recordSse(rec, seq, eventName, data) {
    const ev = { id: `${rec.session_id}-${seq}`, event: eventName, data };
    if (rec.sse_events.length >= MAX_SSE_HISTORY) {
      rec.sse_events.shift();
      rec.sse_seqs.shift();
    }
    rec.sse_events.push(ev);
    rec.sse_seqs.push(seq);
    return ev;
  }

  _emitNotificationInSession(rec, method, paramsObj, resourceUri) {
    if (!rec.subscriptions.some((s) => subscriptionMatches(s, method, resourceUri))) return 0;
    const payload = compactJson({ jsonrpc: "2.0", method, params: paramsObj });
    const seq = rec.next_seq++;
    this._recordSse(rec, seq, "message", payload);
    return 1;
  }

  emitNotification(sessionId, method, paramsJson, resourceUri) {
    const paramsObj = parseStrictJsonStr(paramsJson);
    const rec = this.sessions.get(sessionId);
    if (!rec) throw new ProtocolErr(404, "session_error", `unknown session '${sessionId}'`);
    if (rec.terminated) throw new ProtocolErr(404, "session_error", `session '${sessionId}' is terminated`);
    return this._emitNotificationInSession(rec, method, paramsObj, resourceUri);
  }

  advanceTask(sessionId, taskId, nextStatus, detail) {
    const rec = this.sessions.get(sessionId);
    if (!rec) throw new ProtocolErr(404, "session_error", `unknown session '${sessionId}'`);
    if (rec.terminated) throw new ProtocolErr(404, "session_error", `session '${sessionId}' is terminated`);
    const t = rec.tasks.find((x) => x.task_id === taskId);
    if (!t) throw new ProtocolErr(404, "session_error", `task '${taskId}' not found in session '${sessionId}'`);
    transitionTask(t, nextStatus, detail, t.last_updated_at_ms);
    this._emitNotificationInSession(rec, "notifications/tasks", taskWire(t), null);
    return {
      task_id: t.task_id,
      session_id: t.session_id,
      status: t.status,
      status_message: t.status_message,
      poll_interval_ms: t.poll_interval_ms,
      created_at_ms: t.created_at_ms,
      last_updated_at_ms: t.last_updated_at_ms,
      input_prompt: t.input_prompt,
      input_schema_json: t.input_schema_obj !== null ? compactJson(t.input_schema_obj) : null,
      result_json: t.result_obj !== null ? compactJson(t.result_obj) : null,
      error_json: t.error_obj !== null ? compactJson(t.error_obj) : null,
    };
  }

  _checkRateLimit(rec, nowMs, units) {
    const maxReqs = this.config.rate_limit_max;
    const winMs = this.config.rate_limit_window_ms;
    if (maxReqs === 0) return winMs > 0 ? winMs : 1000;
    if (winMs > 0) {
      const cutoff = nowMs > winMs ? nowMs - winMs : 0;
      rec.rate_timestamps_ms = rec.rate_timestamps_ms.filter((t) => t > cutoff);
    }
    const ts = rec.rate_timestamps_ms;
    if (ts.length + units > maxReqs) {
      if (winMs === 0) return 1000;
      if (ts.length === 0) return winMs;
      const expiresAt = ts[0] + winMs;
      return expiresAt > nowMs ? Math.max(1, expiresAt - nowMs) : 1;
    }
    for (let u = 0; u < units; u++) ts.push(nowMs);
    return null;
  }

  _retryHeaders(retryMs) {
    const secs = Math.max(1, Math.floor((retryMs + 999) / 1000));
    return [{ name: "Retry-After", value: String(secs) }];
  }

  _rpcErr(idVal, code, msg) {
    return compactJson({ jsonrpc: "2.0", id: idVal, error: { code, message: msg } });
  }

  _rpcRes(idVal, resultObj) {
    return compactJson({ jsonrpc: "2.0", id: idVal, result: resultObj });
  }

  _httpErr(code, detail) {
    return compactJson({ error: code, detail });
  }

  _buildInitializeResult(ver) {
    const caps = {
      tools: { listChanged: true },
      prompts: { listChanged: true },
      resources: { subscribe: true, listChanged: true },
    };
    if (isAtLeast20251125(ver)) {
      caps.tasks = { list: {}, cancel: {}, requests: { tools: { call: {} } } };
    }
    if (ver === PROTO_2026_07_28) {
      caps.extensions = {
        "io.modelcontextprotocol/tasks": {},
        "io.modelcontextprotocol/subscriptions": {},
      };
    }
    return {
      protocolVersion: ver,
      capabilities: caps,
      serverInfo: { name: "blood-mcp-http", version: "0.3.0" },
    };
  }

  _dispatchRpcItem(rec, item, nowMs) {
    if (item.is_notification || item.is_client_response) return [null, null];
    const idVal = item.id;
    const method = item.method;
    const params = item.params;

    if (method === "ping") return [this._rpcRes(idVal, {}), null];
    if (method === "prompts/list") return [this._rpcRes(idVal, { prompts: [] }), null];
    if (method === "resources/list") return [this._rpcRes(idVal, { resources: [] }), null];
    if (method === "tools/list") {
      const toolsOut = this.tools.map((t) => ({
        name: t.name,
        description: t.description,
        inputSchema: t.input_schema_obj,
        execution: { taskSupport: t.task_support },
      }));
      return [this._rpcRes(idVal, { tools: toolsOut }), null];
    }

    if (method === "tools/call") {
      if (!isPlainObject(params)) return [this._rpcErr(idVal, -32602, "tools/call params must be an object"), null];
      if (!("name" in params)) return [this._rpcErr(idVal, -32602, "tools/call missing params.name"), null];
      const tname = params.name;
      if (typeof tname !== "string") return [this._rpcErr(idVal, -32602, "tools/call params.name must be a string"), null];
      const argsObj = params.arguments === undefined ? {} : params.arguments;
      if (!isPlainObject(argsObj)) {
        return [this._rpcErr(idVal, -32602, "tools/call params.arguments must be an object"), null];
      }
      let hasTask = false;
      if ("task" in params) {
        if (!isPlainObject(params.task)) {
          return [this._rpcErr(idVal, -32602, "tools/call params.task must be an object"), null];
        }
        hasTask = true;
      }
      if (isPlainObject(params._meta) && "io.modelcontextprotocol/tasks" in params._meta) {
        hasTask = true;
      }
      const tool = this.tools.find((t) => t.name === tname);
      if (!tool) return [this._rpcErr(idVal, -32602, `unknown tool '${tname}'`), null];
      if (tool.task_support === "forbidden" && hasTask) {
        return [this._rpcErr(idVal, -32602, `tool '${tname}' forbids task execution`), null];
      }
      if (tool.task_support === "required" && !hasTask) {
        return [this._rpcErr(idVal, -32602, `tool '${tname}' requires task execution`), null];
      }
      try {
        validateSchemaObj(tool.input_schema_obj, argsObj, "", 0);
      } catch (err) {
        return [this._rpcErr(idVal, -32602, `schema violation at ${err.path}: ${err.detail}`), null];
      }

      const argsRaw = compactJson(argsObj);
      const autoAdvance = typeof argsObj.auto_advance === "boolean" ? argsObj.auto_advance : true;

      if (hasTask) {
        if (rec.tasks.length >= MAX_TASKS_PER_SESSION) {
          return [this._rpcErr(idVal, -32002, "task capacity per session exceeded"), null];
        }
        const tid = `task-${rec.session_id}-${this.nextTaskNum++}`;
        const taskRec = {
          task_id: tid,
          session_id: rec.session_id,
          status: "submitted",
          status_message: "Task submitted",
          poll_interval_ms: 250,
          created_at_ms: nowMs,
          last_updated_at_ms: nowMs,
          input_prompt: null,
          input_schema_obj: null,
          result_obj: null,
          error_obj: null,
        };
        if (tool.name === "approval_task" && autoAdvance) {
          transitionTask(taskRec, "working", "Preparing approval prompt", nowMs);
          transitionTask(taskRec, "input_required", "Approval input required", nowMs);
          taskRec.input_prompt = "Approval required for task";
          taskRec.input_schema_obj = {
            type: "object",
            required: ["approved", "reason"],
            additionalProperties: false,
            properties: {
              approved: { type: "boolean" },
              reason: { type: "string", minLength: 3 },
            },
          };
        } else if (tool.name !== "approval_task") {
          transitionTask(taskRec, "working", "Executing tool", nowMs);
          transitionTask(taskRec, "completed", "Tool completed", nowMs);
          taskRec.result_obj = {
            content: [{ type: "text", text: argsRaw }],
            structuredContent: argsObj,
            isError: false,
          };
        }
        rec.tasks.push(taskRec);
        const wire = taskWire(taskRec);
        this._emitNotificationInSession(rec, "notifications/tasks", wire, null);
        return [this._rpcRes(idVal, { task: wire }), null];
      }

      return [
        this._rpcRes(idVal, {
          content: [{ type: "text", text: argsRaw }],
          structuredContent: argsObj,
          isError: false,
        }),
        null,
      ];
    }

    if (method === "tasks/get") {
      if (!isPlainObject(params) || !("taskId" in params)) {
        return [this._rpcErr(idVal, -32602, "missing required param 'taskId'"), null];
      }
      const tid = params.taskId;
      if (typeof tid !== "string" || !tid) return [this._rpcErr(idVal, -32602, "taskId must be a string"), null];
      const t = rec.tasks.find((x) => x.task_id === tid && x.session_id === rec.session_id);
      if (!t) return [this._rpcErr(idVal, -32602, `task '${tid}' not found in active session`), null];
      return [this._rpcRes(idVal, taskWire(t)), null];
    }

    if (method === "tasks/list") {
      return [this._rpcRes(idVal, { tasks: rec.tasks.map(taskWire) }), null];
    }

    if (method === "tasks/cancel") {
      if (!isPlainObject(params) || !("taskId" in params)) {
        return [this._rpcErr(idVal, -32602, "missing required param 'taskId'"), null];
      }
      const tid = params.taskId;
      if (typeof tid !== "string" || !tid) return [this._rpcErr(idVal, -32602, "taskId must be a string"), null];
      const t = rec.tasks.find((x) => x.task_id === tid && x.session_id === rec.session_id);
      if (!t) return [this._rpcErr(idVal, -32602, `task '${tid}' not found in active session`), null];
      try {
        transitionTask(t, "cancelled", "Cancelled by client", nowMs);
      } catch (err) {
        return [this._rpcErr(idVal, -32602, err.detail), null];
      }
      const wire = taskWire(t);
      this._emitNotificationInSession(rec, "notifications/tasks", wire, null);
      return [this._rpcRes(idVal, wire), null];
    }

    if (method === "tasks/update") {
      if (!isPlainObject(params)) return [this._rpcErr(idVal, -32602, "tasks/update params must be an object"), null];
      if (typeof params.taskId !== "string") {
        return [this._rpcErr(idVal, -32602, "tasks/update missing params.taskId"), null];
      }
      if (!("input" in params)) return [this._rpcErr(idVal, -32602, "tasks/update missing params.input"), null];
      const tid = params.taskId;
      const inp = params.input;
      const complete = params.complete === undefined ? true : params.complete;
      if (typeof complete !== "boolean") return [this._rpcErr(idVal, -32602, "complete must be a boolean"), null];
      const t = rec.tasks.find((x) => x.task_id === tid && x.session_id === rec.session_id);
      if (!t) return [this._rpcErr(idVal, -32602, `task '${tid}' not found in active session`), null];
      if (t.status !== "input_required") {
        return [this._rpcErr(idVal, -32602, `task '${tid}' is in status '${t.status}', expected input_required`), null];
      }
      if (t.input_schema_obj !== null) {
        try {
          validateSchemaObj(t.input_schema_obj, inp, "", 0);
        } catch (err) {
          return [this._rpcErr(idVal, -32602, `schema violation at ${err.path}: ${err.detail}`), null];
        }
      }
      transitionTask(t, "working", "Processing submitted input", nowMs);
      if (complete) {
        transitionTask(t, "completed", "Completed", nowMs);
        t.result_obj = {
          content: [{ type: "text", text: compactJson(inp) }],
          structuredContent: inp,
          isError: false,
        };
      }
      const wire = taskWire(t);
      this._emitNotificationInSession(rec, "notifications/tasks", wire, null);
      return [this._rpcRes(idVal, wire), null];
    }

    if (method === "tasks/result") {
      if (rec.version === PROTO_2026_07_28) {
        return [this._rpcErr(idVal, -32601, "tasks/result is not supported in protocol version 2026-07-28"), null];
      }
      if (!isPlainObject(params) || !("taskId" in params)) {
        return [this._rpcErr(idVal, -32602, "missing required param 'taskId'"), null];
      }
      const tid = params.taskId;
      if (typeof tid !== "string" || !tid) return [this._rpcErr(idVal, -32602, "taskId must be a string"), null];
      const t = rec.tasks.find((x) => x.task_id === tid && x.session_id === rec.session_id);
      if (!t) return [this._rpcErr(idVal, -32602, `task '${tid}' not found in active session`), null];
      if (t.status === "completed") return [this._rpcRes(idVal, t.result_obj !== null ? t.result_obj : {}), null];
      return [this._rpcErr(idVal, -32602, `task '${tid}' is in status '${t.status}'`), null];
    }

    if (method === "subscriptions/listen") {
      if (rec.subscriptions.length >= MAX_SUBSCRIPTIONS_PER_SESSION) {
        return [this._rpcErr(idVal, -32002, "subscription limit per session exceeded"), null];
      }
      const subId = `sub-${rec.session_id}-${this.nextSubNum++}`;
      let sub;
      if (params === null) {
        sub = {
          subscription_id: subId,
          session_id: rec.session_id,
          tools_list_changed: false,
          prompts_list_changed: false,
          resources_list_changed: false,
          resource_uris: [],
          include_tasks: false,
        };
      } else {
        if (!isPlainObject(params)) {
          return [
            this._rpcErr(idVal, -32602, "schema violation at /params: subscriptions/listen params must be an object"),
            null,
          ];
        }
        for (const k of Object.keys(params)) {
          if (!LISTEN_FIELDS.has(k)) {
            return [
              this._rpcErr(idVal, -32602, `schema violation at /params/${k}: unknown subscriptions/listen field '${k}'`),
              null,
            ];
          }
        }
        for (const [bf, path] of [
          ["toolsListChanged", "/params/toolsListChanged"],
          ["promptsListChanged", "/params/promptsListChanged"],
          ["resourcesListChanged", "/params/resourcesListChanged"],
          ["includeTasks", "/params/includeTasks"],
        ]) {
          if (bf in params && typeof params[bf] !== "boolean") {
            return [this._rpcErr(idVal, -32602, `schema violation at ${path}: ${bf} must be boolean`), null];
          }
        }
        let resUris = [];
        if ("resourceSubscriptions" in params) {
          const rs = params.resourceSubscriptions;
          if (!Array.isArray(rs) || rs.some((u) => typeof u !== "string")) {
            return [
              this._rpcErr(idVal, -32602, "schema violation at /params/resourceSubscriptions: must be array of strings"),
              null,
            ];
          }
          resUris = [...rs];
        }
        sub = {
          subscription_id: subId,
          session_id: rec.session_id,
          tools_list_changed: Boolean(params.toolsListChanged),
          prompts_list_changed: Boolean(params.promptsListChanged),
          resources_list_changed: Boolean(params.resourcesListChanged),
          resource_uris: resUris,
          include_tasks: Boolean(params.includeTasks),
        };
      }
      rec.subscriptions.push(sub);
      const respJson = this._rpcRes(idVal, { _meta: { "io.modelcontextprotocol/subscriptionId": subId } });
      const ackJson = compactJson({
        jsonrpc: "2.0",
        method: "notifications/subscriptions/acknowledged",
        params: {
          subscriptionId: subId,
          _meta: { "io.modelcontextprotocol/subscriptionId": subId },
        },
      });
      const ev1 = this._recordSse(rec, rec.next_seq++, "message", respJson);
      const ev2 = this._recordSse(rec, rec.next_seq++, "message", ackJson);
      return [null, [ev1, ev2]];
    }

    if (method === "subscriptions/unsubscribe") {
      if (!isPlainObject(params) || !("subscriptionId" in params)) {
        return [this._rpcErr(idVal, -32602, "missing required param 'subscriptionId'"), null];
      }
      const subId = params.subscriptionId;
      if (typeof subId !== "string" || !subId) {
        return [this._rpcErr(idVal, -32602, "subscriptionId must be a string"), null];
      }
      const idx = rec.subscriptions.findIndex((s) => s.subscription_id === subId);
      if (idx === -1) {
        return [this._rpcErr(idVal, -32602, `subscription '${subId}' not found in active session`), null];
      }
      rec.subscriptions.splice(idx, 1);
      return [this._rpcRes(idVal, { unsubscribed: true }), null];
    }

    return [this._rpcErr(idVal, -32601, `method '${method}' not found`), null];
  }

  handleHttp(req) {
    this.nextReqId++;
    const nowMs = req.now_ms;

    try {
      validateHttpSecurity(req, this.config);
    } catch (err) {
      const hdrs = [];
      if (err.status === 405) {
        const allowVal = this.config.allow_delete_session ? "GET, POST, DELETE" : "GET, POST";
        hdrs.push({ name: "Allow", value: allowVal });
      }
      return this._finishJson(err.status, null, null, this._httpErr(err.code, err.detail), hdrs);
    }

    let sessHdr;
    try {
      sessHdr = getSingleHeaderCi(req.headers, "mcp-session-id", 400);
    } catch (err) {
      return this._finishJson(err.status, null, null, this._httpErr("bad_session_header", err.detail));
    }

    if (req.method === "GET") {
      if (sessHdr === null) {
        return this._finishJson(400, null, null, this._httpErr("missing_session_id", "Mcp-Session-Id header is required"));
      }
      const rec = this.sessions.get(sessHdr);
      if (!rec || rec.terminated) {
        return this._finishJson(404, null, null, this._httpErr("session_error", `unknown or terminated session '${sessHdr}'`));
      }
      const verStr = rec.version;
      try {
        validateProtocolVersionHeader(req.headers, verStr);
      } catch (err) {
        return this._finishJson(err.status, sessHdr, verStr, this._httpErr("protocol_version_error", err.detail));
      }
      let lastEvId;
      try {
        lastEvId = getSingleHeaderCi(req.headers, "last-event-id", 400);
      } catch (err) {
        return this._finishJson(err.status, sessHdr, verStr, this._httpErr("invalid_last_event_id", err.detail));
      }
      const rlRetry = this._checkRateLimit(rec, nowMs, 1);
      if (rlRetry !== null) {
        return this._finishJson(
          429,
          sessHdr,
          verStr,
          this._httpErr("rate_limit_exceeded", "rate limit exceeded"),
          this._retryHeaders(rlRetry)
        );
      }
      let replayEvents;
      if (lastEvId !== null) {
        if (!lastEvId) {
          return this._finishJson(400, sessHdr, verStr, this._httpErr("invalid_last_event_id", "Last-Event-ID must not be empty"));
        }
        const prefix = `${sessHdr}-`;
        let lastSeq;
        if (lastEvId.startsWith(prefix)) {
          const rest = lastEvId.slice(prefix.length);
          if (!DIGITS_RE.test(rest)) {
            return this._finishJson(400, sessHdr, verStr, this._httpErr("invalid_last_event_id", "invalid Last-Event-ID sequence number"));
          }
          lastSeq = Number.parseInt(rest, 10);
        } else if (lastEvId.includes("-")) {
          return this._finishJson(400, sessHdr, verStr, this._httpErr("invalid_last_event_id", "Last-Event-ID does not match active session"));
        } else {
          if (!DIGITS_RE.test(lastEvId)) {
            return this._finishJson(400, sessHdr, verStr, this._httpErr("invalid_last_event_id", "invalid Last-Event-ID format"));
          }
          lastSeq = Number.parseInt(lastEvId, 10);
        }
        replayEvents = rec.sse_events.filter((_ev, idx) => rec.sse_seqs[idx] > lastSeq);
      } else {
        replayEvents = [...rec.sse_events];
      }
      return this._finishSse(200, sessHdr, verStr, replayEvents);
    }

    if (req.method === "DELETE") {
      if (sessHdr === null) {
        return this._finishJson(400, null, null, this._httpErr("missing_session_id", "Mcp-Session-Id header is required"));
      }
      const rec = this.sessions.get(sessHdr);
      if (!rec || rec.terminated) {
        return this._finishJson(404, null, null, this._httpErr("session_error", `unknown or terminated session '${sessHdr}'`));
      }
      const verStr = rec.version;
      try {
        validateProtocolVersionHeader(req.headers, verStr);
      } catch (err) {
        return this._finishJson(err.status, sessHdr, verStr, this._httpErr("protocol_version_error", err.detail));
      }
      rec.terminated = true;
      rec.rate_timestamps_ms = [];
      rec.sse_events = [];
      rec.sse_seqs = [];
      rec.tasks = [];
      rec.subscriptions = [];
      if (this.activeSessionCount > 0) this.activeSessionCount--;
      return this._finishEmpty(204, sessHdr, verStr);
    }

    // POST /mcp
    let sessionAllowsBatch = false;
    if (sessHdr !== null) {
      const srec = this.sessions.get(sessHdr);
      if (srec && !srec.terminated && !isAtLeast20250618(srec.version)) {
        sessionAllowsBatch = true;
      }
    }

    let isBatch;
    let items;
    try {
      [isBatch, items] = parseJsonRpcPayload(req.body, this.config.max_payload_bytes, sessionAllowsBatch);
    } catch (err) {
      return this._finishJson(err.status, null, null, this._rpcErr(null, err.code, err.detail));
    }

    if (!isBatch && items[0].method === "initialize") {
      if (sessHdr !== null) {
        return this._finishJson(
          400,
          null,
          null,
          this._rpcErr(items[0].id, -32600, "initialize must not carry Mcp-Session-Id")
        );
      }
      if (this.activeSessionCount >= MAX_SESSIONS) {
        return this._finishJson(
          429,
          null,
          null,
          this._httpErr("max_sessions_reached", `active session capacity (${MAX_SESSIONS}) exhausted`),
          this._retryHeaders(1000)
        );
      }
      const reqVer = items[0].init_protocol_version || PROTO_2025_11_25;
      const negotiated = negotiateProtoVersion(reqVer);
      const newSid = `mcp-sess-${this.nextSessionNum++}`;
      this.sessions.set(newSid, {
        session_id: newSid,
        version: negotiated,
        next_seq: 1,
        terminated: false,
        rate_timestamps_ms: [nowMs],
        sse_events: [],
        sse_seqs: [],
        tasks: [],
        subscriptions: [],
      });
      this.activeSessionCount++;
      const initRes = this._buildInitializeResult(negotiated);
      return this._finishJson(200, newSid, negotiated, this._rpcRes(items[0].id, initRes));
    }

    if (sessHdr === null) {
      return this._finishJson(400, null, null, this._httpErr("missing_session_id", "Mcp-Session-Id header is required"));
    }
    const rec = this.sessions.get(sessHdr);
    if (!rec || rec.terminated) {
      return this._finishJson(404, null, null, this._httpErr("session_error", `unknown or terminated session '${sessHdr}'`));
    }
    const verStr = rec.version;
    try {
      validateProtocolVersionHeader(req.headers, verStr);
    } catch (err) {
      return this._finishJson(err.status, sessHdr, verStr, this._httpErr("protocol_version_error", err.detail));
    }

    const rlRetry = this._checkRateLimit(rec, nowMs, items.length);
    if (rlRetry !== null) {
      return this._finishJson(
        429,
        sessHdr,
        verStr,
        this._httpErr("rate_limit_exceeded", "rate limit exceeded"),
        this._retryHeaders(rlRetry)
      );
    }

    if (!isBatch) {
      const [respJson, sseEvents] = this._dispatchRpcItem(rec, items[0], nowMs);
      if (sseEvents !== null) return this._finishSse(200, sessHdr, verStr, sseEvents);
      if (respJson !== null) return this._finishJson(200, sessHdr, verStr, respJson);
      return this._finishEmpty(202, sessHdr, verStr);
    }

    const responses = [];
    for (const item of items) {
      const [respJson, sseEvents] = this._dispatchRpcItem(rec, item, nowMs);
      if (respJson !== null) responses.push(respJson);
      else if (sseEvents && sseEvents.length > 0) responses.push(sseEvents[0].data);
    }
    if (responses.length === 0) return this._finishEmpty(202, sessHdr, verStr);
    return this._finishJson(200, sessHdr, verStr, "[" + responses.join(",") + "]");
  }
}

function normalizeHttpReq(obj) {
  if (!isPlainObject(obj)) throw new CliInputErr("HttpRequest must be a JSON object");
  for (const k of Object.keys(obj)) {
    if (!HTTP_REQ_FIELDS.has(k)) throw new CliInputErr(`unknown HttpRequest field: ${k}`);
  }
  for (const rk of ["method", "path", "headers", "body"]) {
    if (!(rk in obj)) throw new CliInputErr(`missing HttpRequest field: ${rk}`);
  }
  if (typeof obj.method !== "string" || typeof obj.path !== "string" || typeof obj.body !== "string") {
    throw new CliInputErr("HttpRequest method/path/body must be strings");
  }
  if (!Array.isArray(obj.headers)) throw new CliInputErr("HttpRequest headers must be an array");
  const hdrs = [];
  for (const h of obj.headers) {
    if (!isPlainObject(h) || Object.keys(h).length !== 2 || !("name" in h) || !("value" in h)) {
      throw new CliInputErr("HttpHeader must have exactly name and value");
    }
    if (typeof h.name !== "string" || typeof h.value !== "string") {
      throw new CliInputErr("HttpHeader name and value must be strings");
    }
    hdrs.push({ name: h.name, value: h.value });
  }
  const nowMs = obj.now_ms === undefined ? 0 : obj.now_ms;
  if (typeof nowMs !== "number" || !Number.isInteger(nowMs) || nowMs < 0) {
    throw new CliInputErr("now_ms must be u64");
  }
  const loopback = obj.remote_is_loopback === undefined ? true : obj.remote_is_loopback;
  if (typeof loopback !== "boolean") throw new CliInputErr("remote_is_loopback must be bool");
  return {
    method: obj.method,
    path: obj.path,
    headers: hdrs,
    body: obj.body,
    now_ms: nowMs,
    remote_is_loopback: loopback,
  };
}

function normalizeEngineConfig(obj) {
  if (!isPlainObject(obj)) throw new CliInputErr("EngineConfig must be a JSON object");
  for (const k of Object.keys(obj)) {
    if (!ENGINE_CFG_FIELDS.has(k)) throw new CliInputErr(`unknown EngineConfig field: ${k}`);
  }
  const cfg = defaultEngineConfig();
  if ("allowed_origins" in obj) {
    if (!Array.isArray(obj.allowed_origins) || obj.allowed_origins.some((x) => typeof x !== "string")) {
      throw new CliInputErr("allowed_origins must be list of strings");
    }
    cfg.allowed_origins = [...obj.allowed_origins];
  }
  if ("allowed_hosts" in obj) {
    if (!Array.isArray(obj.allowed_hosts) || obj.allowed_hosts.some((x) => typeof x !== "string")) {
      throw new CliInputErr("allowed_hosts must be list of strings");
    }
    cfg.allowed_hosts = [...obj.allowed_hosts];
  }
  if ("allow_delete_session" in obj) {
    if (typeof obj.allow_delete_session !== "boolean") throw new CliInputErr("allow_delete_session must be bool");
    cfg.allow_delete_session = obj.allow_delete_session;
  }
  for (const uk of ["max_payload_bytes", "rate_limit_max", "rate_limit_window_ms"]) {
    if (uk in obj) {
      if (typeof obj[uk] !== "number" || !Number.isInteger(obj[uk]) || obj[uk] < 0) {
        throw new CliInputErr(`${uk} must be u64`);
      }
      cfg[uk] = obj[uk];
    }
  }
  return cfg;
}

function responseHasError(resp) {
  if (resp.status >= 400) return true;
  if (resp.content_type === "application/json" && resp.body) {
    try {
      const doc = JSON.parse(resp.body);
      if (isPlainObject(doc) && "error" in doc) return true;
      if (Array.isArray(doc) && doc.some((el) => isPlainObject(el) && "error" in el)) return true;
    } catch {
      return true;
    }
  }
  return false;
}

function runSelfConformance(nowMs = 1000) {
  const eng = new McpHttpEngine();
  const checks = [];
  const hdrs = (host, origin = null, accept = null, ct = null, sid = null, ver = null) => {
    const out = [{ name: "Host", value: host }];
    if (origin !== null) out.push({ name: "Origin", value: origin });
    if (accept !== null) out.push({ name: "Accept", value: accept });
    if (ct !== null) out.push({ name: "Content-Type", value: ct });
    if (sid !== null) out.push({ name: "Mcp-Session-Id", value: sid });
    if (ver !== null) out.push({ name: "MCP-Protocol-Version", value: ver });
    return out;
  };
  const acceptPost = "application/json, text/event-stream";

  const r404 = eng.handleHttp({ method: "GET", path: "/wrong", headers: hdrs("127.0.0.1:8765", null, "text/event-stream"), body: "", now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "path_404", passed: r404.status === 404, detail: `status=${r404.status}` });

  const r405 = eng.handleHttp({ method: "PUT", path: "/mcp", headers: hdrs("127.0.0.1:8765"), body: "", now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "method_405_allow", passed: r405.status === 405 && r405.headers.length > 0, detail: `status=${r405.status}` });

  const rOrigin = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", "https://evil.example", acceptPost, "application/json"), body: '{"jsonrpc":"2.0","id":1,"method":"ping"}', now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "origin_403", passed: rOrigin.status === 403, detail: `status=${rOrigin.status}` });

  const rHost = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("evil.example:8765", null, acceptPost, "application/json"), body: '{"jsonrpc":"2.0","id":1,"method":"ping"}', now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "host_403", passed: rHost.status === 403, detail: `status=${rHost.status}` });

  const r406 = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", null, "application/json", "application/json"), body: '{"jsonrpc":"2.0","id":1,"method":"ping"}', now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "accept_406", passed: r406.status === 406, detail: `status=${r406.status}` });

  const rInit = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", "http://127.0.0.1:8765", acceptPost, "application/json"), body: '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2026-07-28"}}', now_ms: nowMs, remote_is_loopback: true });
  const sid = rInit.session_id || "";
  checks.push({ name: "initialize_2026_07_28", passed: rInit.status === 200 && sid.length > 0, detail: `status=${rInit.status}, sid=${sid}` });

  const rBatch26 = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", null, acceptPost, "application/json", sid, PROTO_2026_07_28), body: '[{"jsonrpc":"2.0","id":2,"method":"ping"}]', now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "reject_batch_2026_07_28", passed: rBatch26.status === 400, detail: `status=${rBatch26.status}` });

  const rNotif = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", null, acceptPost, "application/json", sid, PROTO_2026_07_28), body: '{"jsonrpc":"2.0","method":"notifications/initialized"}', now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "notification_202", passed: rNotif.status === 202, detail: `status=${rNotif.status}` });

  const rSub = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", null, acceptPost, "application/json", sid, PROTO_2026_07_28), body: '{"jsonrpc":"2.0","id":3,"method":"subscriptions/listen","params":{"toolsListChanged":true,"includeTasks":true}}', now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "subscriptions_listen_sse", passed: rSub.status === 200 && rSub.content_type === "text/event-stream" && rSub.sse_events.length === 2, detail: `status=${rSub.status}, events=${rSub.sse_events.length}` });

  const q1 = eng.emitNotification(sid, "notifications/tools/list_changed", "{}", null);
  const q2 = eng.emitNotification(sid, "notifications/prompts/list_changed", "{}", null);
  checks.push({ name: "filtered_notifications", passed: q1 === 1 && q2 === 0, detail: `filtered=${q1 === 1 && q2 === 0}` });

  const rTc = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", null, acceptPost, "application/json", sid, PROTO_2026_07_28), body: '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"approval_task","arguments":{"action":"deploy"},"task":{"ttl":5000}}}', now_ms: nowMs, remote_is_loopback: true });
  const taskId = `task-${sid}-1`;
  checks.push({ name: "task_approval_input_required", passed: rTc.status === 200 && rTc.body.includes('"input_required"'), detail: `status=${rTc.status}` });

  const rTu = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", null, acceptPost, "application/json", sid, PROTO_2026_07_28), body: compactJson({ jsonrpc: "2.0", id: 5, method: "tasks/update", params: { taskId, input: { approved: true, reason: "looks good" } } }), now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "task_update_completed", passed: rTu.status === 200 && rTu.body.includes('"completed"'), detail: `status=${rTu.status}` });

  const rTi = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", null, acceptPost, "application/json", sid, PROTO_2026_07_28), body: compactJson({ jsonrpc: "2.0", id: 6, method: "tasks/cancel", params: { taskId } }), now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "task_illegal_terminal_transition", passed: rTi.status === 200 && rTi.body.includes("-32602"), detail: `body=${rTi.body}` });

  const rDel = eng.handleHttp({ method: "DELETE", path: "/mcp", headers: hdrs("127.0.0.1:8765", null, null, null, sid, PROTO_2026_07_28), body: "", now_ms: nowMs, remote_is_loopback: true });
  const rReuse = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", null, acceptPost, "application/json", sid, PROTO_2026_07_28), body: '{"jsonrpc":"2.0","id":7,"method":"ping"}', now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "delete_and_reuse_404", passed: rDel.status === 204 && rReuse.status === 404, detail: `del=${rDel.status}, reuse=${rReuse.status}` });

  const rInit03 = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", null, acceptPost, "application/json"), body: '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}', now_ms: nowMs, remote_is_loopback: true });
  const sid03 = rInit03.session_id || "";
  const rB03 = eng.handleHttp({ method: "POST", path: "/mcp", headers: hdrs("127.0.0.1:8765", null, acceptPost, "application/json", sid03), body: '[{"jsonrpc":"2.0","id":2,"method":"ping"},{"jsonrpc":"2.0","method":"notifications/initialized"}]', now_ms: nowMs, remote_is_loopback: true });
  checks.push({ name: "batch_2025_03_26_allowed", passed: rB03.status === 200 && rB03.body.startsWith("["), detail: `status=${rB03.status}` });

  const failed = checks.filter((c) => !c.passed).length;
  return { passed: failed === 0, total: checks.length, failed, checks };
}

function writeLine(obj) {
  process.stdout.write(compactJson(obj) + "\n");
}

function runSession() {
  let eng = new McpHttpEngine();
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  rl.on("line", (line) => {
    if (Buffer.byteLength(line, "utf8") > MAX_PAYLOAD_BYTES) {
      writeLine({ ok: false, exit_code: 2, error: `session line exceeds ${MAX_PAYLOAD_BYTES} byte limit` });
      return;
    }
    if (!line.trim()) return;
    try {
      const cmd = parseStrictJsonStr(line);
      if (!isPlainObject(cmd)) throw new CliInputErr("SessionCommand must be a JSON object");
      for (const k of Object.keys(cmd)) {
        if (!SESSION_CMD_FIELDS.has(k)) throw new CliInputErr(`unknown SessionCommand field: ${k}`);
      }
      const op = cmd.op;
      if (typeof op !== "string") throw new CliInputErr("missing required field: op");

      if (op === "http") {
        const req = normalizeHttpReq(cmd.req);
        const resp = eng.handleHttp(req);
        writeLine({ ok: true, exit_code: 0, response: resp });
      } else if (op === "validate_schema") {
        if (typeof cmd.schema_json !== "string" || typeof cmd.instance_json !== "string") {
          throw new CliInputErr("validate_schema requires schema_json and instance_json strings");
        }
        try {
          validateSchemaStr(cmd.schema_json, cmd.instance_json);
          writeLine({ ok: true, exit_code: 0, valid: true, detail: "ok" });
        } catch (err) {
          writeLine({ ok: false, exit_code: 1, valid: false, path: err.path || "", detail: err.detail || err.message });
        }
      } else if (op === "validate_jsonrpc") {
        if (typeof cmd.protocol_version !== "string" || typeof cmd.payload_json !== "string") {
          throw new CliInputErr("validate_jsonrpc requires protocol_version and payload_json strings");
        }
        try {
          const [isBatch, items] = parseJsonRpcPayload(cmd.payload_json, MAX_PAYLOAD_BYTES, cmd.protocol_version === PROTO_2025_03_26);
          let kind = "request";
          if (isBatch) kind = "batch";
          else if (items[0].is_notification) kind = "notification";
          else if (items[0].is_client_response) kind = "response";
          writeLine({ ok: true, exit_code: 0, valid: true, kind });
        } catch (err) {
          writeLine({ ok: false, exit_code: 1, valid: false, code: err.code || -32600, detail: err.detail || err.message });
        }
      } else if (op === "notify") {
        if (typeof cmd.session_id !== "string" || typeof cmd.method !== "string" || typeof cmd.params_json !== "string") {
          throw new CliInputErr("notify requires session_id, method, params_json strings");
        }
        const ruri = cmd.resource_uri === undefined ? null : cmd.resource_uri;
        if (ruri !== null && typeof ruri !== "string") throw new CliInputErr("resource_uri must be string or null");
        try {
          const queued = eng.emitNotification(cmd.session_id, cmd.method, cmd.params_json, ruri);
          writeLine({ ok: true, exit_code: 0, queued });
        } catch (err) {
          writeLine({ ok: false, exit_code: 1, error: err.detail || err.message });
        }
      } else if (op === "advance_task") {
        if (typeof cmd.session_id !== "string" || typeof cmd.task_id !== "string" || typeof cmd.status !== "string") {
          throw new CliInputErr("advance_task requires session_id, task_id, status strings");
        }
        const det = cmd.detail === undefined ? null : cmd.detail;
        if (det !== null && typeof det !== "string") throw new CliInputErr("detail must be string or null");
        try {
          const task = eng.advanceTask(cmd.session_id, cmd.task_id, cmd.status, det);
          writeLine({ ok: true, exit_code: 0, task });
        } catch (err) {
          writeLine({ ok: false, exit_code: 1, error: err.detail || err.message });
        }
      } else if (op === "reset") {
        eng = new McpHttpEngine();
        writeLine({ ok: true, exit_code: 0, reset: true });
      } else if (op === "conformance") {
        const summary = runSelfConformance(1000);
        const code = summary.passed ? 0 : 1;
        writeLine({ ok: summary.passed, exit_code: code, summary });
      } else {
        writeLine({ ok: false, exit_code: 2, error: `unknown op: ${op}` });
      }
    } catch (err) {
      writeLine({ ok: false, exit_code: 2, error: err.detail || err.message });
    }
  });
}

function runOneshot(subcmd) {
  const buf = fs.readFileSync(0);
  if (buf.length > MAX_PAYLOAD_BYTES) {
    writeLine({ ok: false, exit_code: 2, error: `input exceeds ${MAX_PAYLOAD_BYTES} byte limit` });
    process.exit(2);
  }
  const text = buf.toString("utf8");

  if (subcmd === "conformance") {
    if (text.trim()) {
      try {
        const obj = parseStrictJsonStr(text);
        if (!isPlainObject(obj) || Object.keys(obj).length > 0) {
          throw new CliInputErr("conformance input must be empty or {}");
        }
      } catch (err) {
        writeLine({ ok: false, exit_code: 2, error: err.detail || err.message });
        process.exit(2);
      }
    }
    const summary = runSelfConformance(1000);
    writeLine(summary);
    process.exit(summary.passed ? 0 : 1);
  }

  if (subcmd === "validate") {
    try {
      const obj = parseStrictJsonStr(text);
      if (!isPlainObject(obj) || !("kind" in obj)) throw new CliInputErr("validate input must be object with kind");
      const kind = obj.kind;
      if (kind === "http") {
        const req = normalizeHttpReq(obj.req);
        try {
          validateHttpSecurity(req, defaultEngineConfig());
          writeLine({ ok: true, exit_code: 0, status: 200, detail: "ok" });
          process.exit(0);
        } catch (err) {
          writeLine({ ok: false, exit_code: 1, status: err.status || 400, detail: err.detail || err.message });
          process.exit(1);
        }
      } else if (kind === "jsonrpc") {
        if (typeof obj.protocol_version !== "string" || typeof obj.payload_json !== "string") {
          throw new CliInputErr("jsonrpc validate requires protocol_version and payload_json");
        }
        try {
          const [isBatch, items] = parseJsonRpcPayload(obj.payload_json, MAX_PAYLOAD_BYTES, obj.protocol_version === PROTO_2025_03_26);
          writeLine({ ok: true, exit_code: 0, status: 200, detail: isBatch ? "batch" : items[0].method || "ok" });
          process.exit(0);
        } catch (err) {
          writeLine({ ok: false, exit_code: 1, status: err.status || 400, detail: err.detail || err.message });
          process.exit(1);
        }
      } else if (kind === "schema") {
        if (typeof obj.schema_json !== "string" || typeof obj.instance_json !== "string") {
          throw new CliInputErr("schema validate requires schema_json and instance_json");
        }
        try {
          validateSchemaStr(obj.schema_json, obj.instance_json);
          writeLine({ ok: true, exit_code: 0, status: 200, detail: "ok" });
          process.exit(0);
        } catch (err) {
          writeLine({ ok: false, exit_code: 1, status: 400, detail: `${err.path || ""}: ${err.detail || err.message}` });
          process.exit(1);
        }
      } else {
        throw new CliInputErr(`unknown validate kind: ${kind}`);
      }
    } catch (err) {
      writeLine({ ok: false, exit_code: 2, error: err.detail || err.message });
      process.exit(2);
    }
  }

  if (subcmd === "dispatch") {
    try {
      const obj = parseStrictJsonStr(text);
      if (!isPlainObject(obj)) throw new CliInputErr("dispatch input must be a JSON object");
      if ("requests" in obj) {
        for (const k of Object.keys(obj)) {
          if (!DISPATCH_ENVELOPE_FIELDS.has(k)) throw new CliInputErr(`unknown dispatch envelope field: ${k}`);
        }
        const cfg = obj.config !== undefined && obj.config !== null ? normalizeEngineConfig(obj.config) : defaultEngineConfig();
        if (!Array.isArray(obj.requests)) throw new CliInputErr("requests must be a JSON array");
        const reqs = obj.requests.map(normalizeHttpReq);
        const eng = new McpHttpEngine(cfg);
        const resps = reqs.map((r) => eng.handleHttp(r));
        const anyErr = resps.some(responseHasError);
        const code = anyErr ? 1 : 0;
        writeLine({ ok: code === 0, exit_code: code, responses: resps });
        process.exit(code);
      }
      const req = normalizeHttpReq(obj);
      const eng = new McpHttpEngine();
      const resp = eng.handleHttp(req);
      const code = responseHasError(resp) ? 1 : 0;
      writeLine(resp);
      process.exit(code);
    } catch (err) {
      writeLine({ ok: false, exit_code: 2, error: err.detail || err.message });
      process.exit(2);
    }
  }

  writeLine({ ok: false, exit_code: 2, error: `unknown subcommand: ${subcmd}` });
  process.exit(2);
}

function sendJsonBytes(res, method, status, bodyStr) {
  const buf = Buffer.from(bodyStr, "utf8");
  res.writeHead(status, {
    "Content-Type": "application/json",
    "Cache-Control": "no-cache",
    "Content-Length": String(buf.length),
  });
  if (method !== "HEAD") res.end(buf);
  else res.end();
}

function runHttp(host, port) {
  let cand = host.trim();
  if (cand.startsWith("[") && cand.endsWith("]")) cand = cand.slice(1, -1);
  if (cand !== "127.0.0.1" && cand !== "::1") {
    process.stderr.write("Error: host must be loopback 127.0.0.1 or ::1\n");
    process.exit(2);
  }
  const engine = new McpHttpEngine();

  const server = http.createServer((req, res) => {
    const method = req.method || "GET";
    const reqPath = req.url || "/";
    if (method === "GET" && reqPath === "/healthz") {
      sendJsonBytes(res, method, 200, '{"ok":true,"respawns":0}');
      return;
    }
    if (req.headers["transfer-encoding"] !== undefined) {
      sendJsonBytes(res, method, 400, '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Transfer-Encoding unsupported"}}');
      return;
    }
    const rawCl = req.headers["content-length"];
    if (Array.isArray(rawCl)) {
      sendJsonBytes(res, method, 400, '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Duplicate Content-Length"}}');
      return;
    }
    let expectedCl = 0;
    if (rawCl === undefined) {
      if (method === "POST") {
        sendJsonBytes(res, method, 400, '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Missing Content-Length"}}');
        return;
      }
    } else {
      const trimmed = String(rawCl).trim();
      if (!DIGITS_RE.test(trimmed)) {
        sendJsonBytes(res, method, 400, '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid Content-Length"}}');
        return;
      }
      expectedCl = Number.parseInt(trimmed, 10);
      if (expectedCl > MAX_PAYLOAD_BYTES) {
        sendJsonBytes(res, method, 413, '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Payload exceeds 1 MiB limit"}}');
        return;
      }
    }

    const chunks = [];
    let totalBytes = 0;
    let aborted = false;
    req.on("data", (chunk) => {
      if (aborted) return;
      totalBytes += chunk.length;
      if (totalBytes > MAX_PAYLOAD_BYTES) {
        aborted = true;
        sendJsonBytes(res, method, 413, '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Payload exceeds 1 MiB limit"}}');
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on("end", () => {
      if (aborted) return;
      const bodyBuf = Buffer.concat(chunks);
      if (rawCl !== undefined && bodyBuf.length !== expectedCl) {
        sendJsonBytes(res, method, 400, '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Body shorter than Content-Length"}}');
        return;
      }
      const headersList = [];
      for (let i = 0; i < req.rawHeaders.length; i += 2) {
        headersList.push({ name: req.rawHeaders[i], value: req.rawHeaders[i + 1] });
      }
      const remoteAddr = req.socket.remoteAddress || "";
      const cleanRemote = remoteAddr.startsWith("::ffff:") ? remoteAddr.slice(7) : remoteAddr;
      const remoteIsLoopback = cleanRemote === "127.0.0.1" || cleanRemote === "::1" || (net.isIP(cleanRemote) === 4 && cleanRemote.startsWith("127."));

      const httpReq = {
        method,
        path: reqPath,
        headers: headersList,
        body: bodyBuf.toString("utf8"),
        now_ms: Math.floor(performance.now()),
        remote_is_loopback: remoteIsLoopback,
      };
      const resp = engine.handleHttp(httpReq);
      const outHeaders = {};
      const seen = new Set();
      for (const h of resp.headers) {
        const name = h.name.trim();
        if (name && name.toLowerCase() !== "content-length" && name.toLowerCase() !== "transfer-encoding") {
          outHeaders[name] = h.value;
          seen.add(name.toLowerCase());
        }
      }
      if (resp.content_type && !seen.has("content-type")) outHeaders["Content-Type"] = resp.content_type;
      if (resp.session_id && !seen.has("mcp-session-id")) outHeaders["Mcp-Session-Id"] = resp.session_id;
      if (resp.protocol_version && !seen.has("mcp-protocol-version")) {
        outHeaders["MCP-Protocol-Version"] = resp.protocol_version;
      }
      if (resp.content_type === "text/event-stream" && !seen.has("cache-control")) {
        outHeaders["Cache-Control"] = "no-cache";
      }
      const respBuf = resp.body ? Buffer.from(resp.body, "utf8") : Buffer.alloc(0);
      if (resp.status !== 204) outHeaders["Content-Length"] = String(respBuf.length);
      res.writeHead(resp.status, outHeaders);
      if (resp.status !== 204 && method !== "HEAD" && respBuf.length > 0) res.end(respBuf);
      else res.end();
    });
  });

  const stop = () => {
    server.close(() => process.exit(0));
  };
  process.on("SIGINT", stop);
  process.on("SIGTERM", stop);

  server.listen(port, cand, () => {
    const addr = server.address();
    const fmtHost = addr.address.includes(":") ? `[${addr.address}]` : addr.address;
    process.stdout.write(`listening on http://${fmtHost}:${addr.port}/mcp\n`);
  });
}

// Parse args
const argv = process.argv.slice(2);
if (argv.includes("--session")) {
  runSession();
} else if (argv.includes("--http")) {
  let host = "127.0.0.1";
  let port = 8767;
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === "--host" && i + 1 < argv.length) host = argv[++i];
    else if (argv[i] === "--port" && i + 1 < argv.length) port = Number.parseInt(argv[++i], 10);
  }
  runHttp(host, port);
} else if (argv.length === 1 && (argv[0] === "dispatch" || argv[0] === "validate" || argv[0] === "conformance")) {
  runOneshot(argv[0]);
} else {
  writeLine({ ok: false, exit_code: 2, error: "expected mode: --session | dispatch | validate | conformance | --http" });
  process.exit(2);
}
