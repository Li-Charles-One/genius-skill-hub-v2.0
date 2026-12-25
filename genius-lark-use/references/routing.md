# Routing

Use this table to choose which official embedded skill and `lark-cli` domain to inspect. Embedded skills change between CLI versions; if a named skill is missing, run `lark-cli skills list` and pick the closest match by description (for example, `lark-meeting` needs `lark-cli` 1.0.89+; older versions split it into `lark-vc`, `lark-minutes`, `lark-note`; in 1.0.101 `lark-vc`, `lark-vc-agent`, and `lark-minutes` were removed, leaving only `lark-note` as an alias redirecting to `lark-meeting`). For CLI domains without a dedicated embedded skill (such as `application`), inspect `lark-cli <domain> --help` directly.

| User intent | Read official skill | CLI domain |
| --- | --- | --- |
| Auth, login, profile, scopes, `_notice`, permission errors, current identity | `lark-shared` | `auth`, `config`, `profile`, `doctor`, `whoami` |
| Feishu Docs / Docx / Wiki document content, create or edit docs, document media, mindnotes (思维笔记) | `lark-doc` | `docs`, `mindnotes` |
| Cloud Drive files, folders, upload/download, import local files, permissions, comments, versions, secure labels | `lark-drive` | `drive` |
| Drive-native Markdown file read/create/patch/overwrite | `lark-markdown` | `markdown` |
| Wiki spaces, nodes, node tree, space members | `lark-wiki` | `wiki` |
| Base / Bitable / multi-dimensional tables, records, fields, views, dashboards, forms, workflows, BaseApp / AppMode, template center | `lark-base` | `base` |
| Sheets / spreadsheet cells, worksheets, formulas, charts, filters, pivots, financial modeling (DCF, 3-statement) | `lark-sheets` | `sheets` |
| Slides / presentations, pages, slide content | `lark-slides` | `slides` |
| Whiteboard content, export image, edit board nodes | `lark-whiteboard` | `whiteboard` |
| IM messages, groups, chat search, reactions, interactive cards, urgent messages, feed pins, card callbacks | `lark-im` | `im` |
| Mail, drafts, send/reply/forward, mailbox search, folders, labels, mail contacts, mail rules | `lark-mail` | `mail` |
| Calendar agenda, events, attendees, free/busy, meeting rooms | `lark-calendar` | `calendar` |
| Tasks, task lists, subtasks, assignment, reminders, task attachments, task agents (register, homepage data, task records) | `lark-task` | `task` |
| Contacts, user lookup by name/email/open_id, profile details, search visible bots / agents | `lark-contact` | `contact` |
| Approval tasks, instances, approve/reject/transfer/cancel/CC | `lark-approval` | `approval` |
| Video meetings, meeting records, summaries, minutes (妙记), notes, transcripts, live meeting participation & Q&A (also `lark-note` alias) | `lark-meeting` | `vc`, `minutes`, `note` |
| OKR objectives, key results, alignments, progress | `lark-okr` | `okr` |
| Personal attendance check-in records | `lark-attendance` | `attendance` |
| Spark/Miaoda apps, full-stack local/cloud dev, interactive prototype / mockup / deck, deploy, monitoring, collaborators/roles, env vars, automation triggers | `lark-apps` | `apps` |
| Open Platform app slash commands (`/` commands) for the currently bound app | none (use `lark-cli application --help`) | `application` |
| Real-time events, websocket subscriptions, bounded event consumption | `lark-event` | `event` |
| API not covered by existing CLI domain or skill | `lark-openapi-explorer` | `api`, `schema` |
| Build a reusable custom Lark skill | `lark-skill-maker` | varies |
| Meeting summary workflow across a date range | `lark-workflow-meeting-summary` | `vc`, `minutes`, `docs` |
| Standup/day plan from calendar plus tasks | `lark-workflow-standup-report` | `calendar`, `task` |

## URL and Token Hints

- `/docx/`, `/docs/`, document token, or Wiki document content: start with `lark-doc`.
- `/drive/`, file token, folder token, upload/download intent: start with `lark-drive`.
- `/base/`, `bitable`, app token, table ID, field ID, record ID: start with `lark-base`.
- `/sheets/` or spreadsheet token: start with `lark-sheets`.
- `/wiki/` plus space or node management: start with `lark-wiki`; if the user wants document body content inside a wiki node, use `lark-doc` after resolving the node.
- `/slides/`: start with `lark-slides`.
- `/app/app_xxx` or `/page/<token>` (Spark/Miaoda app, not Feishu Docs): start with `lark-apps` (note: BaseApp `/app/` or `/base/` links belong to `lark-base`).
- Chat ID, open ID, message ID, group, robot, card callback: start with `lark-im`.

Do not route by domain name alone. Some `doubao.com` URLs may still represent Lark-compatible doc, wiki, sheet, or slide resources; route by path pattern and token type.
