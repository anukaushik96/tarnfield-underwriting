# Technical document

## Stack

| Part | Choice |
|---|---|
| Web app | Python 3.12, FastAPI, server-rendered pages, a little JavaScript |
| Agents | Pydantic AI with Google Gemini |
| Database | Postgres (Neon) |
| Email | Resend |
| Hosting | Vercel |

## How work moves

There is no background worker. Every open page calls `/api/tick`, and each call does at most one piece of work: screen one email, or move one submission through one stage (`read`, `analyse`, `review`). A file that matches another broker's open submission stops at `hold` after reading, and goes on to `analyse` only when a person keeps it or the match no longer applies. At most two pieces of work run at once. A lease on each row stops two calls taking the same one. The optional Resend webhook (`/api/inbound`) reads mail when nobody is signed in.

A step that fails is retried. After the allowed attempts, the file goes to a person marked unfinished (or the email is held). An email is approved in the same database transaction that saves its submission, so it cannot be lost in between. If more files arrive while an agent works, that step is not saved and the new round is read from the start. An email that the email service cannot hand over does not stop the others; after 30 minutes it is held with what is known.

## Agents

| Agent | Input | Output | Check on it |
|---|---|---|---|
| Security | Email text, headers, links, attachment names | Legitimate, suspicious or phishing | Can only add a reason to hold |
| Reader | Documents, including scans | Details, each with page and quote | Code finds the quote on the page |
| Analyst | Record, documents, guide clauses; tools for rules, policies, similar files and re-reading a page | Outcome, reasons both ways, findings, broker draft | Must use the tools; code overrules a forbidden outcome |
| Reviewer | Documents, record, analysis, rule findings, and what the policy system and similar files returned to the Analyst | Agree or challenge | Starts on a different model; code sends it back if it calls a policy on record invented |

Each agent returns a structured answer. Every run is stored with its model, prompt, steps, output and token count.

## Models and limits

Models are listed in `GEMINI_MODELS` and tried in turn. Security and Reader start on the light models. A model that is busy or at its limit goes to the back of the line. If all are busy, work pauses and resumes on its own. `DAILY_RUN_CAP` (default 300) limits agent runs in 24 hours.

## Code and judgement

`app/rules.py` handles totals, dates, limits, exclusions and authority. Phishing checks on sender, links, request and attachments are in `app/phishing.py`. Hidden text and text written to an AI is removed by `app/documents.py` before an agent reads a file.

## Data and security

- The schema is in `app/schema.sql`. The diagram is in the main README.
- Roles are checked on the screen, on the server and, for decisions, in the database.
- Passwords are stored as salted scrypt hashes, with a pause after eight wrong tries.
- The policy system stand-in has its own schema and API, protected by a key.

## Environment variables

| Variable | Needed? | What it is |
|---|---|---|
| `DATABASE_URL` | Yes | Postgres connection (Neon sets it) |
| `GOOGLE_GENERATIVE_AI_API_KEY` | Yes, for agents | Gemini key |
| `RESEND_API_KEY` | For the real inbox | Resend key |
| `RESEND_WEBHOOK_SECRET` | No | Lets Resend start work when mail arrives |
| `GEMINI_MODELS` | No | Models to try, in order |
| `DAILY_RUN_CAP` | No | Agent runs allowed per day |
| `INBOX_ADDRESS` | No | Receiving address (can be set under Admin) |
| `MAIL_FROM` | No | Sender address, once a domain is verified |
| `POLICY_API_URL`, `POLICY_API_KEY` | No | Where the policy system is, and its key |

## Tests

`uv run pytest` needs a local Postgres. Gemini is scripted in the tests, so they check the system around the agents. The Agent tests page checks the agents themselves.
