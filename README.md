# Tarnfield submission triage

A working demo for a fictional insurer, Tarnfield Commercial Insurance. Brokers email requests for property and liability insurance. Four AI agents read each one, check it and prepare a recommendation. A person makes every decision.

All businesses, people and documents here are invented.

## What happens to a submission

| Step | Who | What it does |
|---|---|---|
| Receive | Code | Stores the email, checks each attachment's real type, opens zips, sets aside locked or unsafe files |
| Label | Intake agent | Says what each page is by its content, not its file name, and who the business and broker are |
| Read | Reading agent | Reads each file on its own and lists every fact with its page and exact place |
| Prove | Code | Finds each quote again in the file's own text, so a click can highlight it |
| Compare | Code | Adds up values, compares documents, measures dates, looks for gaps and duplicates |
| Investigate | Checking agent | Looks at pages again with tools, explains each problem, finds what the reading agent missed, drafts one message to the broker |
| Answer | **Person** | Settles a value, enters what's missing, approves the message, chooses between two brokers |
| Advise | Advising agent | Matches the business to the appetite guide, then explains the outcome and the open doubts |
| Apply the guide | Code | Works out the outcome and who may decide, from numbered rules |
| Decide | **Person** | Quotes, declines or refers, with a reason |
| Record | Code | Writes to the policy system and keeps a full record |

The split is deliberate. Agents do what needs reading and judgment. Code does what must be exact: sums, dates, limits and rules. An agent can't choose between two insured values, drop a problem, soften a rule or decide.

## Why it is built this way

Each choice comes from something the client told us.

- **"They couldn't see where a figure came from."** Every figure is a button. A click opens the page and marks the spot. If code can't find the quoted words in the file, the figure is flagged.
- **"A wrong insured value is the most serious error."** When documents disagree on it, everything stops until a person settles it. The screen says which building explains the gap.
- **$10M and $50M limits, exceptions referred.** Code enforces these on the server, not just on the screen.
- **"What information did they have, and why did they decide?"** Each submission has a record with the facts, sources, recommendation, decision and reason. The database refuses to change or delete timeline and decision rows.
- **"We work oldest first."** That is the default order. The policy start date and broker are shown and can be sorted by.

## Run it on your computer

You need Python 3.13 and a Postgres database.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                       # then fill it in
set -a && source .env && set +a
uvicorn app.main:app --reload
```

The tables are created on the first start. Open the inbox and receive the sample emails.

`python tests/run_samples.py 1 2` runs samples 1 and 2 through the real agents and prints every step. Leave the numbers out for all eight.

To look around without a Gemini key, `python tests/demo_without_key.py` runs the same app with canned answers instead of agents.

### Tests

```bash
pip install -r requirements-dev.txt
DATABASE_URL=postgresql://localhost:5432/tarnfield_test pytest
```

The tests run every sample through the real web pages, with stand-ins for the agents, so they are free and repeatable. They empty the database they use, so its address must contain the word `test`.

How well the real agents read is measured in the app itself, on the **Accuracy** page. It compares what they read from the samples with the answer key the samples were made from. On the last full run, on December 31, 2026, with the Flash-Lite models, 570 of 570 checked facts were right and all eight samples ended as they should. An earlier run the same day got 567, because it skipped one column of a schedule. The reading agent now has to look again when a building's details are incomplete. Results can differ a little from run to run.

## Put it online (Vercel and Supabase, both free plans)

1. **Supabase:** create a project in the East US (North Virginia) region. Press **Connect** and copy the **Transaction pooler** address (port 6543). Put your database password in it.
2. **Vercel:** import this repository at vercel.com/new. Before the first deploy, add these environment variables:

| Name | What it is |
|---|---|
| `DATABASE_URL` | The Supabase address from step 1 |
| `GEMINI_API_KEY` | From Google AI Studio |
| `GEMINI_MODELS` | Optional. The models to use, in order, separated by commas. The next one takes over when Google says a model is busy |
| `DEMO_PASSWORD` | The password you give to people who try the demo |
| `SESSION_SECRET` | A long random text that signs the sign-in cookie. `openssl rand -hex 32` makes one |
| `CRON_SECRET` | Another long random text. It protects the daily keep-alive call |

3. Deploy, sign in and receive the samples.

Supabase pauses a free project after about a week without use. `vercel.json` sets up one call a day so that doesn't happen.

## Where things are

| File | Job |
|---|---|
| `app/main.py` | Web pages and buttons |
| `app/pipeline.py` | Moves a submission through the steps |
| `app/agents/` | The four agents: their instructions, and the shape of their answers |
| `app/llm.py` | The only file that knows which AI model is used |
| `app/case.py`, `app/checks.py` | Puts the facts together and compares them |
| `app/rules.py`, `app/data/appetite_guide.json` | Applies the 157 rules |
| `app/actions.py` | Everything a person can do, and who may do it |
| `app/policy_system.py` | The stand-in for Tarnfield's policy system |
| `app/files.py`, `app/documents.py` | Opens files safely, splits them into pages, finds quotes |
| `app/schema.sql` | The database |
| `samples/` | The sample emails, the script that makes them, and the answer key |

**To change the AI provider,** rewrite `app/llm.py`. The agents only call its `ask()` function. **To connect the real policy system,** replace `read()` and `create()` in `app/policy_system.py`.

## Assumptions

**From the client:** 1,200 submissions a month, by email, mostly PDF and Excel with some scans. Five years of claims history, in reports no older than 90 days. Underwriters quote up to $10M in total insured value, seniors up to $50M, and the Chief Underwriting Officer above that. Any exception to the guide is referred. The policy system has an API to create and read records. Email is Microsoft 365.

**Ours, to check with the client:**

1. **The appetite guide is our own version.** Tarnfield's 22-page guide wasn't shared, and they asked us to write one for the demo. The business types follow public guides from insurers of mid-sized businesses. 55 of the 157 rules have no source, mostly those on buildings and claims.
2. An exception goes one level above the person who could normally quote that value.
3. Total insured value means buildings, contents and business income across all locations.
4. The claims limits (referred from $100K or three claims, declined above $500K or from five) are fixed amounts. Comparing claims with the premium may be fairer for larger businesses.
5. Report ages and building ages are measured from the day the submission arrived, so a result doesn't change with time.
6. A start date within 14 days counts as urgent. It is flagged and doesn't change the order or the rating.
7. The same tax ID, or the same name and address, means the same business. Only one of those is shown as a possible match, and nothing is merged.
8. When two brokers send the same business, both submissions stop until a person chooses. Neither broker is told who the other is.
9. When documents disagree on something other than the insured value, the schedule is used for buildings and the application form for the business. The disagreement is always shown.
10. A person may go on without a missing item, with a reason. That counts as an exception, so the submission is referred.
11. Our application form is an original design. The industry's standard ACORD forms are licensed.

## Stand-ins and limits

- **Mailbox:** the Inbox page holds real `.eml` files instead of a connection to Microsoft 365.
- **Sending:** approving a message records it as sent. No email leaves the demo.
- **Sign-in:** one shared password, then you pick a person. A real system would use Tarnfield's own accounts.
- **Policy system:** a table in the same database, behind two functions.
- **Clearing the demo:** the Inbox page can empty everything, so that reviewers can start over. A real system would not have this.
- **Files:** up to 4 MB per upload, because of Vercel's limit on requests. 40 pages per file. iPhone HEIC photos and older `.doc` files are set aside for a person. Attachments are checked for type, passwords and macros, but there is no virus scanner.
- **Links in emails** are reported and never opened.
- **Agents move while a page is open.** Vercel's free plan has no background workers, so the browser asks for each next step. If everyone closes the page, work continues when someone returns. A production version would use a queue.
- **Gemini's free plan** allows a small number of requests per model per day (20 for the newest Flash model when this was written), and models are often busy. One submission takes about 8 to 12 requests. The app starts with the lighter Flash-Lite models, which are quick, and moves to the next model when one is busy. For steady use, turn on billing in Google AI Studio.
- **Privacy:** Google may use what is sent on Gemini's free plan to improve its products. Use invented data only, or a paid plan.
- **On scans, faxes and photos the highlight is approximate.** The agent points at the figure, and on a tilted photo or a fax it can be about a line off. In files with their own text, code finds the exact words.
- **Accuracy on eight invented samples isn't proof.** Before real use, run it next to the current process on past submissions with known answers.

## Licences

The interface uses Public Sans. The samples use Kalam and Courier Prime. All three are under the SIL Open Font License.
