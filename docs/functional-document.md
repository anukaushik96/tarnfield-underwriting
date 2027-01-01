# Functional document

What the app does, for underwriting and compliance readers.

## Purpose

Brokers email insurance submissions for US commercial property and liability. The app prepares each one for an underwriter: it checks the email is safe, reads the documents, tests them against the appetite guide and suggests a next step. It never decides, prices or sends anything by itself.

## Users

| Role | Does | Cannot |
|---|---|---|
| Underwriting assistant | Takes a case, reviews it, corrects details, adds files, asks the broker, passes files on | Decide |
| Underwriter | Decides files passed to them, up to a personal limit of $10 million or $50 million | Decide above the limit |
| Higher authority | Decides referred files, sees insights and records | |
| Super user | Manages people, limits, the guide and samples; releases held email; moves a case to another assistant | Decide |

## The journey of a submission

1. **Email arrives.** Coded checks and the Security agent look for phishing. Anything doubtful is held for a person, and its attachments are not opened. Files that an assistant adds by hand skip the Security agent, but code still checks them. When an email with files opens a submission, the broker gets an automatic receipt with its reference. If the email service is busy it is tried again, and an assistant can send it again. A later email that gives the reference, in the subject or the message, joins the same submission if the same broker sent it. Quoted text does not count. If it names two submissions, answers a finished one, or says it is new business, it waits under Held email and a person decides where it belongs. Out-of-office replies and bounces are set aside there, and a person can send one through the checks if it was a real message.
2. **Reading.** The Reader agent pulls out the details, each with its page and exact words.
3. **Analysis.** The Analyst agent runs the rules, looks up past policies and similar submissions, and recommends quote, decline, refer or ask the broker.
4. **Review.** The Reviewer agent tries to prove the analysis wrong. A challenge sends it back once.
5. **Assistant.** Takes the case, settles open points, approves any message to the broker and passes the file to an underwriter.
6. **Decision.** The underwriter decides with a written reason. Above their limit, they refer it.
7. **Record.** The decision is saved and the policy system is updated.

## Rules that always hold

- A person makes every quote, decline and refer decision.
- A quote cannot be approved while a serious point is open.
- Only the assistant who has a case can work on it. The super user can move it, with a reason, and the record shows who took it and who moved it.
- The person who refers a file cannot also decide it.
- If two brokers send the same business, both files are paused until a person chooses. A file that has not been analysed yet waits for that choice first.
- If one broker sends the same business again, the second email is held and gets no submission ID. An assistant downloads anything new and adds it to the first file. This also works without an application form, if the files, the subject or the message name the business. If only a scan names it, only the Reader can tell, so a person chooses between the two files instead.
- A plain thank-you is kept with the file and changes nothing. Any other reply makes the agents read the file again.
- If a broker uses an old reference to send an application for another business, it gets its own file.
- Brokers are never told about each other.
- Links to shared drives are never opened by an agent.
- The audit trail, decisions and guide versions cannot be edited. The one exception is the super user's "Clear the demo" button.

## What a submission needs

An application, a schedule of values and five years of loss runs valued within 90 days. PDF, Word (.docx), Excel (.xlsx), CSV, text and picture files are accepted, up to 8 MB each.

## Screens

| Screen | What it is for |
|---|---|
| Work | Each person's list of files |
| A submission | Details, sources, open points, recommendation and the next action |
| Held email | Messages stopped as unsafe, and second emails for a business that is already here |
| Businesses | One history for each tax ID |
| Guide | The clauses of the appetite guide |
| Insights | Figures across submissions |
| Records | The decision record, with export |
| Agent tests | Agent answers compared with expected ones |
| Admin | Samples, people, limits, inbox, brokers and the guide |
| Policy system | A stand-in for Tarnfield's existing system |

## Out of scope

Renewals, mid-term changes, claims handling and pricing.

## Limits of this demo

- The appetite guide and all data are invented. An underwriter needs to replace the guide before real use. The underwriter limits ($10 million and $50 million) come from the client.
- Google's free plan may use data to improve its products, so only invented data belongs here.
- No antivirus scanning or single sign-on yet.
- The app does not yet test for unfair patterns across many decisions.

The full list of assumptions is in the main README.
