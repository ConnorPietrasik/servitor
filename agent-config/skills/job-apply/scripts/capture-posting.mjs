#!/usr/bin/env node
/**
 * capture-posting.mjs — save a job posting into the application dossier.
 *
 *   node capture-posting.mjs <job-url> <out-dir>
 *   node capture-posting.mjs --from-file <text-file|-> <out-dir> [flags]

 * Writes, into <out-dir> (created if absent):
 *
 *   post.md         the posting in the employer's own words — the cover-letter
 *                   source and the interview reference (never a paraphrase)
 *   post.json       normalized fields (title, req id, location, comp, dates)
 *   post.raw.html   the raw HTML body, when there was one to keep
 *   capture.json    how it was captured: method, sha256 of the text, timestamp
 *
 * Design contract: capture, never interpret. Absent fields are recorded as
 * "not stated" and listed under "Not stated" — this file is evidence that has
 * to survive the posting being taken down before the interview, so nothing in
 * it may be inferred. Targeting/keyword analysis belongs in job.yaml, where the
 * reasoning sits next to the resume selection it drives.
 *
 * Two capture routes, and the difference is real:
 *
 *  1. Board JSON API (Greenhouse, Ashby, Lever, SmartRecruiters): the posting
 *     text plus metadata the page hides — req id, board timestamps, Ashby
 *     compensation. This is the route to prefer when it answers.
 *  2. --from-file: the text pulled out of the OPEN TAB (snapshot /
 *     eval on the description container). Required for every board
 *     that renders with JS — Workday answers a plain fetch with a ~7 KB shell
 *     and no text at all, as do Phenom, iCIMS, SuccessFactors and Oracle.
 *
 * A URL capture that yields little text is NOT a silent success: it writes what
 * it got, says RENDER-REQUIRED, and exits 3 so the caller finishes the job from
 * the tab — `playwright-cli eval "() => …innerText" --filename=post.txt` against
 * the open tab, then the same command again with --from-file (same out-dir, same
 * format, same hash) rather than hand-editing post.md.
 *
 * Exit: 0 usable capture · 3 captured, too little text — capture from the tab ·
 * 1 nothing retrievable.
 */

import { mkdir, writeFile, readFile } from "node:fs/promises";
import { createHash } from "node:crypto";

const UA =
  "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";
const NOT_STATED = "not stated";
const MIN_USABLE_CHARS = 1200; // below this, the board rendered a shell, not a posting

/** Text piped in as `--from-file -`. `readFile(0)` is not a thing: fs/promises
 * rejects a numeric fd, so "-" has to actually drain the stream. A terminal is a
 * usage error, not a hang. */
async function readStdin() {
  if (process.stdin.isTTY) {
    throw new Error("--from-file - needs piped or redirected text (stdin is a terminal)");
  }
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk)));
  }
  return Buffer.concat(chunks).toString("utf8");
}

// ---------------------------------------------------------------- fetch ----

async function fetchBody(url, { method = "GET", body, accept, timeoutMs = 20000 } = {}) {
  const res = await fetch(url, {
    method,
    headers: {
      "User-Agent": UA,
      Accept: accept || "text/html,*/*",
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    ...(body ? { body: JSON.stringify(body) } : {}),
    signal: AbortSignal.timeout(timeoutMs),
    redirect: "follow",
  });
  if (!res.ok) throw new Error(`${url} -> ${res.status}`);
  return await res.text();
}

// ------------------------------------------------------- html -> text ------
// Deliberately small and deterministic: a posting's structure IS its headings
// and lists, so those survive; everything else collapses to text. Lossy by
// design — post.raw.html keeps the body it came from.

const BLOCK_TAGS = "p|div|section|article|li|ul|ol|table|tr|dl|blockquote|pre|figure";

function looksLikeHtml(s) {
  return /<[a-z!/][^>]*>/i.test(s);
}

function htmlToText(html) {
  let s = String(html || "").replace(/<!--[\s\S]*?-->/g, " ");
  // Some boards hand back escaped markup (Greenhouse's `content`). Decode it
  // FIRST: decoding after tag stripping would re-grow the tags as text.
  if (!/<[a-z!/]/i.test(s) && /&lt;[a-z!/]/i.test(s)) s = decodeEntities(s);
  s = s.replace(/<(script|style|noscript|svg)[\s\S]*?<\/\1>/gi, " ");
  s = s.replace(/<br\s*\/?>/gi, "\n");
  s = s.replace(/<li[^>]*>/gi, "\n- ");
  s = s.replace(/<h([1-6])[^>]*>/gi, (_, n) => `\n\n${"#".repeat(Math.min(Number(n) + 1, 6))} `);
  s = s.replace(/<\/h[1-6]>/gi, "\n");
  s = s.replace(new RegExp(`</(?:${BLOCK_TAGS})>`, "gi"), "\n");
  s = s.replace(/<[^>]+>/g, " ");
  return decodeEntities(s)
    .replace(/[ \t\u00a0]+/g, " ")
    .replace(/ ?\n ?/g, "\n")
    .replace(/^-\s*$/gm, "") // empty list items (nav menus) are not content
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

const decodeEntities = (s) =>
  s
    .replace(/&#(\d+);/g, (_, n) => String.fromCodePoint(Number(n)))
    .replace(/&#x([0-9a-f]+);/gi, (_, n) => String.fromCodePoint(Number.parseInt(n, 16)))
    .replace(/&nbsp;/g, " ")
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/(&apos;|&#0*39;)/g, "'")
    .replace(/&rsquo;|&lsquo;/g, "'")
    .replace(/&ldquo;|&rdquo;/g, '"')
    .replace(/&ndash;|&mdash;/g, "-")
    .replace(/&hellip;/g, "...");

// ------------------------------------------------------------- sources -----
// detect() maps a posting URL to the board's JSON endpoint (null = page only).
// `pick` selects this posting when the endpoint returns a whole board.

const slugOf = (t) =>
  String(t).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");

function detect(rawUrl) {
  const u = new URL(rawUrl);
  const host = u.hostname.toLowerCase();
  const path = u.pathname;
  let m;

  // Greenhouse — boards-api answers one posting, description included
  m =
    host === "job-boards.greenhouse.io" || host === "boards.greenhouse.io"
      ? path.match(/^\/([^/]+)\/jobs\/(\d+)/)
      : host.endsWith(".greenhouse.io")
        ? path.match(/^\/jobs\/(\d+)/)
        : null;
  if (m) {
    const [board, id] = m[2] ? [m[1], m[2]] : [host.split(".")[0], m[1]];
    return {
      ats: "greenhouse",
      api: `https://boards-api.greenhouse.io/v1/boards/${board}/jobs/${id}`,
      hint: { board, job_id: id },
    };
  }

  // Ashby — the board endpoint lists every posting with descriptionHtml/plain
  m = host === "jobs.ashbyhq.com" ? path.match(/^\/([^/]+)\/([0-9a-f-]{36})/i) : null;
  if (m) {
    const jobUuid = m[2];
    return {
      ats: "ashby",
      api: `https://api.ashbyhq.com/posting-api/job-board/${m[1]}?includeCompensation=true`,
      hint: { organization: m[1], job_id: jobUuid },
      pick: (d) => (d.jobs || []).find((j) => String(j.id) === jobUuid) || null,
    };
  }

  // Lever — api.lever.co/v0/postings/<company>?mode=json
  // jobs.lever.co/<company>/<posting-id>: the company is the PATH's first
  // segment (the host is the shared jobs.lever.co) and the id is the second,
  // which is also the API's `id`.
  m = host.startsWith("jobs.") && host.includes(".lever.co")
    ? path.match(/^\/([^/?#]+)\/([^/?#]+)/)
    : null;
  if (m) {
    const [, company, postId] = m;
    return {
      ats: "lever",
      api: `https://api.lever.co/v0/postings/${company}?mode=json`,
      hint: { company, slug: company, posting_id: postId },
      pick: (d) =>
        (Array.isArray(d) ? d : []).find(
          (j) => String(j.id) === postId || String(j.hostedUrl || "").endsWith(`/${postId}`),
        ) || null,
    };
  }

  // SmartRecruiters — api.smartrecruiters.com/v1/companies/<co>/postings/<id>
  m = host === "jobs.smartrecruiters.com" ? path.match(/^\/([^/]+)\/(\d+)/) : null;
  if (m) {
    return {
      ats: "smartrecruiters",
      api: `https://api.smartrecruiters.com/v1/companies/${m[1]}/postings/${m[2]}`,
      hint: { company: m[1], posting_id: m[2] },
    };
  }

  // JS-rendered career sites (Workday CXS, Phenom, iCIMS, SuccessFactors,
  // Oracle HCM, Greenhouse-hosted pages behind a company domain): the req id
  // is still readable out of the URL, which is worth keeping even when the
  // text has to come from the tab.
  const req = path.match(/_([A-Z]{1,6}\d{4,}(?:-\d+)?)$/) || path.match(/\/job[-\w]*\/(\d{5,})/);
  return {
    ats: host.endsWith(".myworkdayjobs.com")
      ? "workday"
      : host.includes("icims.com")
        ? "icims"
        : host.includes("successfactors")
          ? "successfactors"
          : host.includes("oraclecloud.com")
            ? "oracle-hcm"
            : host.includes("phenom") || host.includes("phenompeople")
              ? "phenom"
              : "other",
    api: null,
    hint: { req_id: req ? req[1] : null },
  };
}

// ------------------------------------------------------------ normalize ----

const orNone = (v) =>
  v === null || v === undefined || String(v).trim() === "" ? null : String(v).trim();
const list = (xs) => (xs || []).map(orNone).filter(Boolean);

const emptyRec = (url) => ({
  source_url: url ? url.href : null,
  apply_url: url ? url.href : null,
  ats: null,
  title: null,
  company: null,
  req_id: null,
  board_job_id: null,
  locations: [],
  workplace_type: null,
  employment_type: null,
  compensation: null,
  department: null,
  team: null,
  hiring_manager: null,
  posted_at: null,
  updated_at: null,
  deadline: null,
  description_html: null,
  extras: {},
});

function normalize(ats, job, hint, url) {
  const rec = { ...emptyRec(url), ats, extras: {} };

  if (ats === "greenhouse") {
    Object.assign(rec, {
      apply_url: orNone(job.absolute_url) || rec.apply_url,
      title: orNone(job.title),
      company: orNone(job.company_name),
      req_id: orNone(job.requisition_id),
      board_job_id: orNone(job.id),
      locations: list((job.offices || []).map((o) => o.name)),
      department: list((job.departments || []).map((d) => d.name)).join("; ") || null,
      posted_at: orNone(job.first_published),
      updated_at: orNone(job.updated_at),
      deadline: orNone(job.application_deadline),
      description_html: orNone(job.content),
      extras: { location: job.location, metadata: job.metadata, ai_disclaimer: job.ai_disclaimer },
    });
  } else if (ats === "ashby") {
    Object.assign(rec, {
      apply_url: orNone(job.applyUrl) || orNone(job.jobUrl) || rec.apply_url,
      title: orNone(job.title),
      company: hint.organization ? `${hint.organization} (Ashby)` : null,
      board_job_id: orNone(job.id),
      locations: [orNone(job.location), ...list((job.secondaryLocations || []).map((l) => l.location))],
      workplace_type: orNone(job.workplaceType),
      employment_type: orNone(job.employmentType),
      compensation: orNone(job.compensation?.compensationTierSummary),
      department: orNone(job.department),
      team: orNone(job.team),
      posted_at: orNone(job.publishedAt),
      description_html: orNone(job.descriptionHtml),
      extras: { description_plain: orNone(job.descriptionPlain), is_remote: job.isRemote, address: job.address },
    });
  } else if (ats === "lever") {
    const c = job.categories || {};
    Object.assign(rec, {
      apply_url: orNone(job.hostedUrl) || rec.apply_url,
      title: orNone(job.text),
      company: orNone(hint.company),
      board_job_id: orNone(job.id),
      locations: [orNone(c.location)],
      workplace_type: orNone(c.workplaceType),
      employment_type: orNone(c.commitment),
      department: orNone(c.team),
      team: orNone(c.department),
      posted_at: job.createdAt ? new Date(job.createdAt).toISOString() : null,
      description_html: orNone(job.description) || orNone(job.descriptionPlain),
      extras: { categories: c, requirements: job.requirements },
    });
  } else if (ats === "smartrecruiters") {
    const sections = [...(job.jobAd?.sections || []), ...(job.sector?.sections || [])].filter(
      (s) => s && s.content,
    );
    Object.assign(rec, {
      apply_url: orNone(job.applyUrl?.url) || rec.apply_url,
      title: orNone(job.name),
      company: orNone(job.company?.name),
      req_id: orNone(job.id),
      locations: [orNone(job.location?.city), orNone(job.location?.country)],
      workplace_type: orNone(job.remoteTypeAvailability?.[0] || job.remote),
      employment_type: orNone(job.employmentType),
      posted_at: orNone(job.publishDate),
      updated_at: orNone(job.modificationDate),
      department: orNone(job.sector?.department),
      team: orNone(job.sector?.team),
      description_html: sections.map((s) => `<h3>${s.label || ""}</h3>${s.content}`).join("\n"),
      extras: { reference: job.reference },
    });
  } else if (ats) {
    // Metadata-only boards: the URL is the record. Text arrives via --from-file.
    Object.assign(rec, { req_id: orNone(hint.req_id) });
  }
  return rec;
}

// --------------------------------------------------------------- render ----

function renderMd(rec, text, meta) {
  const rows = [
    ["posting URL", rec.source_url],
    ["apply URL", rec.apply_url],
    ["ATS", rec.ats],
    ["requisition id", rec.req_id],
    ["board job id", rec.board_job_id],
    ["company", rec.company],
    ["locations", rec.locations.join("; ") || null],
    ["workplace type", rec.workplace_type],
    ["employment type", rec.employment_type],
    ["compensation", rec.compensation],
    ["department", rec.department],
    ["team", rec.team],
    ["hiring manager", rec.hiring_manager],
    ["posted", rec.posted_at],
    ["updated", rec.updated_at],
    ["application deadline", rec.deadline],
    ["captured at", meta.captured_at],
    ["capture method", `${meta.method} (confidence: ${meta.confidence})`],
    ["sha256 of the text below", meta.sha256],
  ];

  const L = [`# ${rec.title || "(title not captured)"}${rec.company ? ` — ${rec.company}` : ""}`, ""];
  for (const [k, v] of rows) L.push(`- **${k}:** ${v || NOT_STATED}`);

  L.push("", "## Posting (verbatim)", "");
  L.push(text || "*(no posting text captured)*");

  const missing = rows.filter(([, v]) => !v).map(([k]) => k);
  L.push(
    "",
    "## Not stated",
    "",
    ...(missing.length ? missing.map((k) => `- ${k}`) : ["- nothing above was blank"]),
    "",
    "## Questions this posting leaves open",
    "",
    "*(fill in: team size, stack detail, on-call, level, growth path — what the posting does not say that you would want to know; this seeds interview prep)*",
    "",
  );
  return L.join("\n");
}

async function emit(outDir, rec, text, meta) {
  await mkdir(outDir, { recursive: true });
  const extras = { ...rec.extras };
  delete extras.description_plain; // the twin of description_html, not a second record
  await writeFile(`${outDir}/post.md`, renderMd(rec, text, meta), "utf8");
  await writeFile(
    `${outDir}/post.json`,
    JSON.stringify({ record: { ...rec, extras }, capture: meta }, null, 2) + "\n",
    "utf8",
  );
  await writeFile(`${outDir}/capture.json`, JSON.stringify(meta, null, 2) + "\n", "utf8");
  if (rec.description_html) {
    await writeFile(`${outDir}/post.raw.html`, rec.description_html, "utf8");
  }
}

const report = (meta, rec, outDir) =>
  `captured (${meta.method}, ${meta.confidence}): ${rec.title || "?"} — ${rec.locations.join("; ") || "location not stated"}\n` +
  `  ${meta.text_chars} chars, sha256 ${meta.sha256.slice(0, 16)}…\n` +
  `  wrote post.md, post.json, capture.json${rec.description_html ? ", post.raw.html" : ""} → ${outDir}`;

// ----------------------------------------------------------------- main ----

const argv = process.argv.slice(2);
const flags = {};
const positional = [];
for (let i = 0; i < argv.length; i += 1) {
  const a = argv[i];
  if (a === "--help") {
    console.error(
      "usage: node capture-posting.mjs <job-url> <out-dir>\n" +
        "       node capture-posting.mjs --from-file <text-file|-> <out-dir> " +
        "[--url U --ats A --title T --company C --req-id R --locations L --compensation X " +
        "--posted P --deadline D --workplace W --employment E --department P --team T --hiring-manager H]",
    );
    process.exit(2);
  }
  if (a.startsWith("--")) {
    const eq = a.indexOf("=");
    if (eq > -1) flags[a.slice(2, eq)] = a.slice(eq + 1);
    else {
      flags[a.slice(2)] = true;
      const next = argv[i + 1];
      if (next !== undefined && !next.startsWith("--")) {
        flags[a.slice(2)] = next;
        i += 1;
      }
    }
  } else positional.push(a);
}

const sha256Of = (s) => createHash("sha256").update(s).digest("hex");

// ---- route 2: text captured from the open tab -----------------------------
if (flags["from-file"]) {
  const src = flags["from-file"] === true ? positional.shift() : flags["from-file"];
  const [outDirArg] = positional;
  if (!src || !outDirArg) {
    console.error("usage: capture-posting.mjs --from-file <text-file|-> <out-dir> [--url …]");
    process.exit(2);
  }
  const raw = src === "-" ? await readStdin() : await readFile(src, "utf8");
  const text = looksLikeHtml(raw) ? htmlToText(raw) : raw.replace(/\r\n/g, "\n").trim();
  const url = flags.url ? new URL(flags.url) : null;
  const rec = normalize(flags.ats || (url ? detect(url.href).ats : null) || "snapshot", {}, {}, url);
  const fill = (key, flag) => {
    if (orNone(flags[flag])) rec[key] = flags[flag];
  };
  fill("title", "title");
  fill("company", "company");
  fill("req_id", "req-id");
  fill("compensation", "compensation");
  fill("posted_at", "posted");
  fill("deadline", "deadline");
  fill("workplace_type", "workplace");
  fill("employment_type", "employment");
  fill("department", "department");
  fill("team", "team");
  fill("hiring_manager", "hiring-manager");
  if (orNone(flags.locations)) rec.locations = String(flags.locations).split(/;\s*/).filter(Boolean);
  if (looksLikeHtml(raw)) rec.description_html = raw;

  const meta = {
    captured_at: new Date().toISOString(),
    method: "snapshot",
    confidence: text.length >= MIN_USABLE_CHARS ? "high" : "low",
    sha256: sha256Of(text),
    text_chars: text.length,
    ats: rec.ats,
    source_url: rec.source_url,
    hints: {},
  };
  await emit(outDirArg, rec, text, meta);
  console.log(report(meta, rec, outDirArg));
  if (meta.confidence === "low") console.error("  RENDER-REQUIRED: the text given is too short to be a posting.");
  process.exit(meta.confidence === "high" ? 0 : 3);
}

// ---- route 1: capture by URL ----------------------------------------------
const [rawUrl, outDirArg] = positional;
if (!rawUrl || !outDirArg) {
  console.error("usage: node capture-posting.mjs <job-url> <out-dir>   (or --from-file, see --help)");
  process.exit(2);
}
const outDir = outDirArg.replace(/\/+$/, "");
// a stack dump over a usage line is a bad way to tell an agent it guessed a
// subcommand (the sibling scripts have subcommands; this one takes a URL first)
let url;
try {
  url = new URL(rawUrl);
} catch {
  console.error(`not a URL: ${rawUrl}    (usage: node capture-posting.mjs <job-url> <out-dir>)`);
  process.exit(2);
}
const found = detect(rawUrl);

let method = "page-html";
let apiJob = null;
if (found.api) {
  try {
    const data = JSON.parse(await fetchBody(found.api, { accept: "application/json" }));
    apiJob = found.pick ? found.pick(data) : data;
    if (!apiJob) throw new Error("posting not in the board list (closed or moved?)");
    method = "api";
  } catch (e) {
    console.error(`board API failed (${e.message}); trying the page`);
  }
}

const rec = normalize(found.ats, apiJob || {}, found.hint, url);
let text = rec.description_html ? htmlToText(rec.description_html) : "";

if (text.length < MIN_USABLE_CHARS) {
  // Either no API, or the API gave metadata without the text (Workday's search
  // endpoint does). A plain fetch still works on server-rendered career sites.
  try {
    const html = await fetchBody(rec.apply_url || rawUrl);
    const pageText = htmlToText(html);
    if (pageText.length > text.length) {
      text = pageText;
      rec.description_html = html;
      method = method === "api" ? "api+page" : "page-html";
    }
  } catch (e) {
    console.error(`page fetch failed: ${e.message}`);
  }
}

const confidence =
  method === "api" && text.length >= MIN_USABLE_CHARS
    ? "high"
    : text.length >= MIN_USABLE_CHARS
      ? "medium"
      : "low";
const meta = {
  captured_at: new Date().toISOString(),
  method,
  confidence,
  sha256: sha256Of(text),
  text_chars: text.length,
  ats: found.ats,
  source_url: url.href,
  hints: found.hint,
};

await emit(outDir, rec, text, meta);
console.log(report(meta, rec, outDir));
if (confidence === "low") {
  console.error(
    "  RENDER-REQUIRED: this board renders with JS (or blocked the fetch). Take the\n" +
      "  posting text from the open tab, then re-run with --from-file into the same dir:\n" +
      '    $PW eval "() => document.querySelector(<description container>).innerText" --filename=post.txt\n' +
      `    node capture-posting.mjs --from-file post.txt ${outDir} --url ${rawUrl} --ats ${found.ats} …\n` +
      `  For a dated PDF copy of the posting (the form that survives takedown):\n` +
      `    lib/jobs/apply/resume/render-pdf.sh "${rawUrl}" ${outDir}/post.pdf`,
  );
}
process.exit(text.length === 0 ? 1 : confidence === "low" ? 3 : 0);
