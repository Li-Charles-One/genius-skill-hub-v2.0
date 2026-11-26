#!/usr/bin/env node
/**
 * weplaning-write.cjs — patch CURRENT.md and/or append CHANGES/DECISIONS.
 *
 * Does not create sessions. Trivial oral notes (完成了/done/搞定) with no
 * CURRENT patches and no decision are a no-op.
 */

"use strict";

const fs = require("fs");
const path = require("path");
const {
  agentTag,
  checkMemory,
  emitResult,
  formatSectionItems,
  isNoTask,
  isTrivialNote,
  isUnknown,
  ITEM_MAX,
  parseArgs,
  parseCurrentMd,
  readMemory,
  replaceField,
  required,
  resolveRoot,
  runCheck,
  SCHEMA_VERSION,
  section,
  setSection,
  toList,
  truncateSummary,
  uniqueStamp,
  usage,
  utcNow,
  validateKnownMarkdown,
  withMemoryLock,
  writeMemory,
} = require("./weplaning-utils.cjs");

const help = `
Usage:
  node weplaning-write.cjs <project-root> --agent <name> --changed <text> [options]

Append the ledger and patch accepted project state. One event, one command.
<project-root> may be any directory inside the project (default: current directory).

Options:
  --agent <name>         Required. Your runtime: claude-code, codex, opencode, grok, cursor, zcode, hermes or antigravity
  --changed <text>       Ledger line(s). Repeat or separate with ";;". Required with any CURRENT patch
  --replace <old>        Exact CURRENT.md text that occurs once; pair with --with
  --with <new>           Replacement for the matching --replace (repeat in order)
  --drop <text>          Remove the single CURRENT.md line containing this text
  --add-state <text>     Append Current State bullet(s) (";;")
  --add-next <text>      Append Accepted Next Steps item(s) (";;")
  --next-step <text>     Replace Accepted Next Steps
  --blockers <text>      Replace Open Blockers
  --goal <text>          Replace Active Goal
  --understanding <text> Replace Current Understanding
  --decision <text>      Also append DECISIONS.md
  --rationale <text>     Rationale for --decision
  --supersedes <text>    Mark the one active decision containing this text as superseded by --decision
  --file <path>          Optional files touched (repeat / ";;")
  --verification <text>  Optional verification notes (repeat / ";;")
  --note <text>          Extra ledger notes (repeat / ";;")
  --json                 Machine-readable JSON on stdout
`;

const args = parseArgs(process.argv.slice(2));
usage(!args.help, "", help);

const valueFlags = ["agent", "changed", "replace", "with", "drop", "add-state", "add-next", "next-step", "blockers", "goal", "understanding", "decision", "rationale", "supersedes", "file", "files", "verification", "note", "time"];
// Only these may span lines; every other value becomes one Markdown line or list item.
const multiLineFlags = ["goal", "understanding", "replace", "with"];
const HEADING = /^[ \t]{0,3}#{1,6}([ \t]|$)/m;
for (const [key, value] of Object.entries(args)) {
  if (key === "_") continue;
  usage(valueFlags.includes(key) || ["json", "help"].includes(key), `Unknown option: --${key}`, help);
  if (valueFlags.includes(key)) {
    const values = Array.isArray(value) ? value : [value];
    usage(values.every((item) => typeof item === "string" && toList(item).length > 0), `Missing value for --${key}`, help);
    if (["agent", "goal", "understanding", "decision", "rationale", "time"].includes(key)) {
      usage(values.length === 1, `--${key} accepts one value`, help);
    }
    usage(values.every((item) => !HEADING.test(item)), `--${key} must not contain Markdown headings`, help);
    if (!multiLineFlags.includes(key)) {
      usage(values.every((item) => !/[\r\n]/.test(item)), `--${key} must be one line; separate items with ";;"`, help);
    }
  } else {
    usage(value === true, `--${key} does not take a value`, help);
  }
}
usage(args._.length <= 1, "Unexpected positional arguments: pass what happened with --changed", help);

const root = resolveRoot(args._[0]);
const changed = toList(args.changed);

const replaces = [].concat(args.replace ?? []);
const withs = [].concat(args.with ?? []);
const drops = [].concat(args.drop ?? []);
usage(replaces.length === withs.length, "Each --replace needs exactly one --with", help);

const hasPatch = Boolean(args["next-step"] || args.blockers || args.goal || args.understanding || args["add-state"] || args["add-next"] || replaces.length || drops.length);
const hasDecision = Boolean(args.decision && args.decision !== true);
const supersedes = [].concat(args.supersedes ?? []);
usage(!supersedes.length || hasDecision, "--supersedes needs --decision", help);
const trivialOnly = changed.length > 0 && changed.every(isTrivialNote);

if (!hasPatch && !hasDecision && changed.length === 0) {
  usage(false, "Nothing to write. Pass --changed, a CURRENT patch flag, or --decision.", help);
}
// The ledger records what happened in the writer's words, not a copy of the CURRENT diff.
usage(!hasPatch || (changed.length > 0 && !trivialOnly), "A CURRENT patch needs --changed: say what happened in one line.", help);

const agent = agentTag(required(args, "agent", help));
const now = args.time || utcNow();
const files = toList(args.file || args.files);
const verification = toList(args.verification);
const extraNotes = toList(args.note);
const currentPath = path.join(root, ".agent-memory", "CURRENT.md");
const changesPath = path.join(root, ".agent-memory", "CHANGES.md");

if (!fs.existsSync(currentPath) || !fs.existsSync(changesPath)) {
  console.error(`No project memory at or above ${root} (.agent-memory/CURRENT.md or CHANGES.md missing). Create one with init-memory.cjs only when the user asks.`);
  process.exit(1);
}

if (!hasPatch && !hasDecision && trivialOnly) {
  emitResult(args, "nothing-to-persist", {
    persisted: false,
    reason: "trivial-note",
    message: "nothing to persist",
  });
  process.exit(0);
}

const patched = [];
let original = "";
const changeId = `${now} change ${uniqueStamp()}`;
let decisionRecorded = false;

// Empty ledger fields are left out instead of written as "none".
function listField(label, items) {
  return items.length ? `- ${label}:\n${items.map((item) => `  - ${item}`).join("\n")}\n` : "";
}

// Appending to a section that only holds a placeholder (none / unknown) replaces the placeholder.
function appendItems(text, heading, added) {
  const kept = section(text, heading).split("\n").filter((line) => {
    const item = line.replace(/^\s*(\d+\.|[-*])\s+/, "").trim();
    return !isNoTask(item) && !isUnknown(item);
  });
  return setSection(text, heading, [...kept, added].join("\n"));
}

withMemoryLock(root, () => {
  runCheck(root);
  original = readMemory(root, "CURRENT.md").replace(/\r\n/g, "\n");
  // Only text this write adds is held to the limit; an old long item may be resent unchanged.
  for (const flag of ["add-state", "add-next", "next-step", "blockers"]) {
    const long = toList(args[flag]).find((item) => item.length > ITEM_MAX && !original.includes(item));
    usage(!long, `--${flag} item is ${long?.length} characters (limit ${ITEM_MAX}): one fact per item; say what happened in --changed and keep detail in the doc that owns it.`, help);
  }
  const basedOn = section(original, "Based On");
  // Based On is regenerated below, so exact edits must not match its copied summary.
  let currentText = setSection(original, "Based On", "");
  const descriptions = [];

  // Exact edits first: the same contract as an editor's old/new string replacement.
  replaces.forEach((oldText, index) => {
    const count = currentText.split(oldText).length - 1;
    usage(count === 1, `--replace text must occur exactly once in CURRENT.md (found ${count}): ${oldText}`, help);
    if (withs[index] === oldText) return;
    currentText = currentText.replace(oldText, () => withs[index]);
    if (!patched.includes("replace")) patched.push("replace");
  });
  for (const text of drops) {
    const lines = currentText.split("\n");
    const hits = lines.flatMap((line, index) => (line.includes(text) ? [index] : []));
    usage(hits.length === 1, `--drop text must match exactly one CURRENT.md line (found ${hits.length}): ${text}`, help);
    lines.splice(hits[0], 1);
    currentText = lines.join("\n");
    if (!patched.includes("drop")) patched.push("drop");
  }

  const current = parseCurrentMd(currentText);
  const fields = {
    goal: ["activeGoal", "Active Goal"],
    understanding: ["currentUnderstanding", "Current Understanding"],
    "next-step": ["acceptedNextSteps", "Accepted Next Steps"],
    blockers: ["openBlockers", "Open Blockers"],
  };
  for (const [flag, [field, heading]] of Object.entries(fields)) {
    if (args[flag] === undefined) continue;
    const value = ["goal", "understanding"].includes(flag)
      ? args[flag].trim()
      : formatSectionItems(args[flag], { numbered: flag === "next-step" });
    if (value === current[field]) continue;
    currentText = setSection(currentText, heading, value);
    patched.push(flag);
  }
  if (args["add-state"] !== undefined) {
    currentText = appendItems(currentText, "Current State", formatSectionItems(args["add-state"]));
    patched.push("add-state");
  }
  if (args["add-next"] !== undefined) {
    currentText = appendItems(currentText, "Accepted Next Steps", formatSectionItems(args["add-next"], { numbered: true }));
    patched.push("add-next");
  }
  // Dropping the last step leaves nothing pending, which is recorded, not left empty.
  if (!section(currentText, "Accepted Next Steps").trim()) currentText = setSection(currentText, "Accepted Next Steps", "1. none");
  const steps = section(currentText, "Accepted Next Steps");
  if (steps !== section(original, "Accepted Next Steps")) {
    let number = 0;
    const renumbered = steps.replace(/^\d+\.(?=\s)/gm, () => `${(number += 1)}.`);
    if (renumbered !== steps) currentText = setSection(currentText, "Accepted Next Steps", renumbered);
  }

  let decisionsText = "";
  const superseded = [];
  if (hasDecision) {
    const decisionsPath = path.join(root, ".agent-memory", "DECISIONS.md");
    decisionsText = fs.existsSync(decisionsPath)
      ? fs.readFileSync(decisionsPath, "utf8").replace(/\r\n/g, "\n").replace(/\s*$/, "")
      : `# Decisions\nSchema version: ${SCHEMA_VERSION}`;
    if (!/^Schema version:/m.test(decisionsText)) {
      decisionsText = `# Decisions\nSchema version: ${SCHEMA_VERSION}\n${decisionsText}`;
    }
    // Old decisions stay in place; a superseded one only gains a pointer to its replacement.
    for (const text of supersedes) {
      const blocks = decisionsText.split(/\n(?=## )/);
      const hits = blocks.flatMap((block, index) => (index > 0 && block.includes(text) && !/^- Superseded by:/m.test(block) ? [index] : []));
      usage(hits.length === 1, `--supersedes text must match exactly one active decision (found ${hits.length}): ${text}`, help);
      const block = blocks[hits[0]].trimEnd();
      superseded.push(block.split("\n")[0].replace(/^## /, ""));
      descriptions.push(`Superseded decision: ${truncateSummary((block.match(/^- Decision: (.*)$/m) || [])[1] || superseded.at(-1))}`);
      blocks[hits[0]] = `${block}\n- Superseded by: ${now} decision\n`;
      decisionsText = blocks.join("\n").replace(/\s*$/, "");
    }
  }

  const ledgerItems = trivialOnly ? [] : [...changed];
  if (!ledgerItems.length) {
    ledgerItems.push(...descriptions);
    if (hasDecision) ledgerItems.push(`Decision: ${args.decision}`);
  }

  const keptBasedOn = basedOn
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line && !/^- Last change:/.test(line));
  currentText = setSection(currentText, "Based On", [`- Last change: ${now} ${truncateSummary(ledgerItems[0])}`, ...keptBasedOn].join("\n"));
  currentText = /^Last updated:/m.test(currentText)
    ? replaceField(currentText, "Last updated", now)
    : currentText.replace(/^(Schema version:[^\n]*)/m, (line) => `${line}\nLast updated: ${now}`);

  const existing = readMemory(root, "CHANGES.md").replace(/\s*$/, "\n");
  const entry = `
## ${changeId}
- Agent: ${agent}
${listField("Changed", ledgerItems)}${listField("Files touched", files)}${listField("Verification", verification)}${listField("Notes", extraNotes)}`;
  const outputs = [["CURRENT.md", currentText], ["CHANGES.md", `${existing}${entry}`]];

  if (hasDecision) {
    const entry = `
## ${now} decision
- Agent: ${agent}
- Decision: ${args.decision}
- Rationale: ${args.rationale ? String(args.rationale) : "none"}
${superseded.length ? `- Supersedes: ${superseded.join("; ")}\n` : ""}`;
    outputs.push(["DECISIONS.md", `${decisionsText}\n${entry}`]);
    decisionRecorded = true;
  }
  for (const [file, content] of outputs) validateKnownMarkdown(file, content);
  for (const [file, content] of outputs) writeMemory(root, file, content);
  runCheck(root);
});

// Warn about what this write added; warnings never block the write.
for (const warning of checkMemory(root, { audit: true, before: original }).warnings) console.error(`[audit] ${warning}`);

emitResult(args, changeId, {
  persisted: true,
  changeId,
  patched,
  decision: decisionRecorded,
  message: `weplaning-write done: ${changeId}`,
});
