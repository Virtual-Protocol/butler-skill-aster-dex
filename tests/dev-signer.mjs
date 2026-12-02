// A developer's stand-in for the container's BEVO_SIGNER module, for running the skill with no
// Butler: the vault half only (vault.mjs uses nothing else). Never published (the hub ships
// SKILL.md, references/, scripts/) and never for more than a test amount.
//
//   export BEVO_SIGNER="$PWD/tests/dev-signer.mjs"
//   export DEV_SIGNER_VAULT=/some/where/vault.json   # default: .vault.json beside this file (git-ignored)
//   export DEV_VAULT_PENDING=1                       # optional: a vault not yet restored from the phone
//
// Same rules as the vault socket (virtuals-agent docs/skills-contract.md, "The vault"): names
// `<label>.<wallet>`, values of at most 4096 bytes, an etag per item and compare-and-swap saves.

import { createHash } from "node:crypto";
import { existsSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

export const isDev = true;
export const AGENT_KEY_STORE = "vault";
export const VENUE_KIND = "venue_credentials";

const VALUE_MAX_BYTES = 4096;
const file = () => process.env.DEV_SIGNER_VAULT || fileURLToPath(new URL("./.vault.json", import.meta.url));

export class VaultError extends Error {
  constructor(code, message) {
    super(message ?? code);
    this.name = "VaultError";
    this.code = code;
  }
}

export function venueCredentialName(label, wallet) {
  if (typeof label !== "string" || !/^[a-z0-9_-]{1,40}$/.test(label) || typeof wallet !== "string") return null;
  const part = /^0x[0-9a-fA-F]{40}$/.test(wallet) ? wallet.toLowerCase() : wallet;
  return /^[A-Za-z0-9]{1,64}$/.test(part) ? `${label}.${part}` : null;
}

const etagOf = (item) => createHash("sha256").update(JSON.stringify([item.label, item.kind, item.value])).digest("hex");

function load() {
  return existsSync(file()) ? JSON.parse(readFileSync(file(), "utf8")) : {};
}

function store(items) {
  const temp = `${file()}.${process.pid}.tmp`;
  writeFileSync(temp, JSON.stringify(items), { mode: 0o600 });
  renameSync(temp, file());
}

export async function getSecret(name) {
  const item = load()[name];
  if (!item) return { status: process.env.DEV_VAULT_PENDING ? "pending" : "not_found" };
  return { status: "ok", value: item.value, label: item.label, kind: item.kind, updatedAt: item.updatedAt, etag: etagOf(item) };
}

export async function saveSecret(name, value, { label = "", kind = "secret", ifMatch } = {}) {
  if (typeof value !== "string" || value === "") throw new VaultError("invalid", "the value is empty");
  if (Buffer.byteLength(value, "utf8") > VALUE_MAX_BYTES) throw new VaultError("invalid", "the value is over 4 KB");
  const items = load();
  const held = items[name];
  if (ifMatch === null && held) throw new VaultError("conflict", "the item already exists");
  if (typeof ifMatch === "string" && (!held || etagOf(held) !== ifMatch)) throw new VaultError("conflict", "the item changed");
  items[name] = { label, kind, value, updatedAt: new Date().toISOString() };
  store(items);
  return { state: "ok", etag: etagOf(items[name]) };
}

export async function deleteSecret(name) {
  const items = load();
  if (!items[name]) throw new VaultError("not_found", "no such item");
  delete items[name];
  store(items);
  return {};
}

export async function updateSecret(name, fn, { label, kind, tries = 3 } = {}) {
  for (let attempt = 1; ; attempt += 1) {
    const got = await getSecret(name);
    const prev = got.status === "ok" ? got : null;
    const next = await fn(prev?.value ?? null);
    if (next === undefined) return { status: "unchanged", value: prev?.value ?? null };
    if (next === null) {
      if (prev) await deleteSecret(name);
      return { status: "deleted" };
    }
    try {
      const saved = await saveSecret(name, next, {
        label: label ?? prev?.label ?? "",
        kind: kind ?? prev?.kind ?? "secret",
        ifMatch: prev?.etag ?? null,
      });
      return { status: "saved", ...saved };
    } catch (err) {
      if (!(err instanceof VaultError && err.code === "conflict") || attempt >= tries) throw err;
    }
  }
}
