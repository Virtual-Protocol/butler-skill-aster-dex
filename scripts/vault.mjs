#!/usr/bin/env node
// Aster's agent key for one wallet, kept in the Butler's private vault as the venue credential
// `aster.<wallet>`: the key Butler trades that wallet's Aster futures account with, which the
// wallet approved for futures trading only (no spot, no withdrawal). The wallet's own key is never
// here: it signs through Butler. Run by aster.py only: every answer goes to the descriptor aster.py
// opens for it (--fd), never to stdout, so nothing is printed.
//
//   read --owner 0x... --fd N           the credential, {} when there is none, and the vault's
//                                       `state` (ok, not_found, pending)
//   set  --owner 0x... [--duty] --fd N  a JSON patch on stdin; null removes a field
//
// No dependencies: the vault is reached through the container's own module (BEVO_SIGNER).

import { realpathSync, writeSync } from "node:fs";
import { isAbsolute } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const LABEL = "aster";
const DISPLAY = "Aster";
const AGENT_FIELD = "agent";
const AGENT_KEYS = new Set(["key", "address", "name", "expiresMs", "approved", "multiAssetsOff"]);
const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;

class Fail extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

const isObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

function parseItem(value) {
  try {
    const doc = JSON.parse(value);
    return isObject(doc) ? doc : {};
  } catch {
    return {};
  }
}

// A label is shown in lists, so it names the kind of wallet and never an address.
const displayLabel = (duty) => `${DISPLAY} trading key (${duty ? "duty" : "trading"} wallet)`;

async function loadVault() {
  // ASTER_DEX_SIGNER is a developer's stand-in (tests/); a Butler sets only BEVO_SIGNER.
  const path = process.env.ASTER_DEX_SIGNER || process.env.BEVO_SIGNER;
  if (!path || !isAbsolute(path)) throw new Fail("signer_missing", "this Butler sets no BEVO_SIGNER, so its vault cannot be reached");
  let mod;
  try {
    mod = await import(pathToFileURL(path).href);
  } catch (err) {
    throw new Fail("signer_missing", `BEVO_SIGNER could not be loaded (${err?.code ?? "import failed"})`);
  }
  const usable = mod.AGENT_KEY_STORE === "vault" && typeof mod.getSecret === "function" &&
    typeof mod.updateSecret === "function" && typeof mod.venueCredentialName === "function";
  if (!usable) throw new Fail("signer_outdated", "this Butler's image keeps no venue credentials in its vault; it must be redeployed");
  return mod;
}

// A vault still waiting for the owner's phone answers `pending`: no key here now. A save works in
// that state, and setup then approves a new key.
async function read(vault, name) {
  const got = await vault.getSecret(name);
  const doc = got.status === "ok" ? parseItem(got.value) : {};
  return { agent: isObject(doc[AGENT_FIELD]) ? doc[AGENT_FIELD] : {}, state: got.status };
}

async function set(vault, name, duty, patch) {
  if (!isObject(patch) || Object.keys(patch).some((k) => !AGENT_KEYS.has(k))) {
    throw new Fail("bad_args", "the patch is an object of known agent fields");
  }
  await vault.updateSecret(
    name,
    (prev) => {
      const doc = prev === null ? {} : parseItem(prev);
      const agent = { ...(isObject(doc[AGENT_FIELD]) ? doc[AGENT_FIELD] : {}) };
      for (const [k, v] of Object.entries(patch)) {
        if (v === null) delete agent[k];
        else agent[k] = v;
      }
      return JSON.stringify({ ...doc, [AGENT_FIELD]: agent });
    },
    { label: displayLabel(duty), kind: vault.VENUE_KIND ?? "venue_credentials" },
  );
  return {};
}

async function stdinText() {
  let text = "";
  process.stdin.setEncoding("utf8");
  for await (const chunk of process.stdin) text += chunk;
  return text;
}

function parseArgs(argv) {
  const args = { cmd: argv[0], owner: null, duty: false };
  for (let i = 1; i < argv.length; i += 1) {
    const flag = argv[i];
    if (flag === "--owner") args.owner = argv[++i] ?? null;
    else if (flag === "--duty") args.duty = true;
    else if (flag === "--fd") i += 1;
    else throw new Fail("bad_args", `unknown argument ${flag}`);
  }
  return args;
}

async function run(argv) {
  const args = parseArgs(argv);
  if (typeof args.owner !== "string" || !ADDRESS_RE.test(args.owner)) throw new Fail("bad_args", "--owner is the wallet's 0x address");
  const owner = args.owner.toLowerCase();
  const vault = await loadVault();
  const name = vault.venueCredentialName(LABEL, owner);
  if (!name) throw new Fail("bad_args", "--owner is not a wallet the vault can name");
  if (args.cmd === "read") return read(vault, name);
  if (args.cmd === "set") {
    let patch;
    try {
      patch = JSON.parse(await stdinText());
    } catch {
      throw new Fail("bad_args", "the patch is not JSON");
    }
    return set(vault, name, args.duty, patch);
  }
  throw new Fail("bad_args", `unknown command ${args.cmd ?? ""}`.trim());
}

function failure(err) {
  if (err instanceof Fail) return { ok: false, code: err.code, error: err.message };
  // A VaultError carries a code and a message that never holds a value.
  if (err?.name === "VaultError" && typeof err.code === "string") return { ok: false, code: `vault_${err.code}`, error: err.message };
  return { ok: false, code: "unexpected", error: String(err?.message ?? err).slice(0, 200) };
}

function invokedDirectly() {
  try {
    return realpathSync(process.argv[1] ?? "") === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return false;
  }
}

if (invokedDirectly()) {
  const byHand = () => {
    console.error("error: vault.mjs is run by aster.py, never by hand; it prints nothing");
    process.exit(2);
  };
  const at = process.argv.indexOf("--fd");
  const fd = at > 0 ? Number(process.argv[at + 1]) : NaN;
  if (!Number.isInteger(fd) || fd < 3) byHand();
  let reply;
  try {
    reply = { ok: true, ...(await run(process.argv.slice(2))) };
  } catch (err) {
    reply = failure(err);
  }
  try {
    writeSync(fd, JSON.stringify(reply));
  } catch {
    byHand();
  }
  process.exit(reply.ok ? 0 : 1);
}
