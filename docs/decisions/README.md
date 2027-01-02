# Optimus decision log (ADRs)

**Why this exists.** On 2026-09-30 the operator said:

> "Importantly, I hope this context can be saved in some way - often my requirements gets lost or
> oversimplified losing the original context and reasoning. Architectural decisions should not be binary
> - must be supported by proper reasoning and tradeoff analysis"

Three recent examples show the problem. Agents set each of these values, and each was later treated as if
the operator had required it:

- the $0.05 per-turn budget;
- the "100K inside 128K" headroom;
- the 3-planning-turn cap.

Meanwhile a real operator requirement, "curbing unnecessary agent loops", survived only as one line in a
brainstorm diary.

**Where this log lives.** Here, in the repository, as the operator required on 2026-09-30: "These should be
in the repo and agreed by both you and Codex". Every agent reads the same versioned copy, and every change
goes through review. Earlier drafts in the operator's handoff folder (outside the repository) are superseded
by this folder.

## Rules for every record

1. **Keep the operator's words verbatim,** with the date and a shared source. A paraphrase is labelled as
   a paraphrase, with its source. An agent's private memory or paraphrase is never a verbatim source.
   - **Source S1.** Unless a record says otherwise, operator quotes dated 2026-09-30 come from the
     operator's messages in the Claude Code session "PYTHON - [PLAN 12] Context Engine compaction".
     - Its transcript export is kept outside the repository in the operator's handoff folder, at
       `optimus-handoff\decisions-sources\2026-09-30-claude-session-context-engine-compaction-export-4.zip`.
     - Its SHA-256 is `E3BCB3F6A9F0C706FF3E0BC46BE791490D871017D753ADB3B34BA44F33DC8A0F`.
     - This fourth export supersedes three earlier ones, which predate the operator's later messages:
       `...-export.zip` (SHA-256 `87CB74E5…`), `...-export-2.zip` (`1BC23372…`) and `...-export-3.zip`
       (`063BC3AF…`).
     - Quotes given after an export was taken need a fresh export, which is recorded the same way.
   - **Source S2.** Operator selections dated 2026-10-01 come from a later export of the same
     Claude Code session, `4162c45b-36f9-4cec-adb6-722ec3b28cb2`.
     - External raw transcript archive: `optimus-handoff\decisions-sources\2026-10-01-claude-session-context-engine-decisions-export.zip`.
     - SHA-256: `8769D433CB869362305E91525273E8CA7A19EBC2807B1CA726F5DC9D4A81F5C2`.
     - Covers Q1’s typed effort question and later Fold into Plan 12 selection; Q2’s guard/floor
       clarification; Q3’s removal-after-accounting sequence; and the later Package A and Docs PR first
       selections (`2026-10-01T06:09:37.747Z`). ADR-013–015 reproduce the decision evidence in tracked
       text. Codex verified the archive checksum and the scope/filing question-tool answers; Claude
       checked the exported selections. Raw S2 is archival provenance, not an operating/test/release input.
     - S1 remains the cited provenance for the frozen 2026-09-30 records; S2 adds later selections.
   - **Source S3.** Fresh Package A/cadence export, session `4162c45b-36f9-4cec-adb6-722ec3b28cb2`,
     taken on 2026-10-02 (Asia/Calcutta): `optimus-handoff\decisions-sources\2026-10-02-claude-session-context-engine-package-a-export.zip`.
     - SHA-256 `9B89272060555D1542B14F25C37807F21C5763222D0A93CF2C1ECC791D642A66`.
     - Covers the post-S2 local-commit selection, Task 3's narrow exception, standing checkpoint
       cadence and Package A PR then CP1 selections. Operator text/tool-result selections were
       checked directly inside the archive. Original UTC times are retained; the cadence/next-step
       answers on October 1 UTC occurred on October 2 in the operator's timezone.
     - S1/S2 remain the provenance of their frozen records. S3 is external archival provenance,
       not a build/test/runtime input; no raw transcript is added to the repository.
   - **Source S4.** CP4 offline-release export of session `4162c45b-36f9-4cec-adb6-722ec3b28cb2`,
     taken on 2026-10-07: `optimus-handoff\decisions-sources\2026-10-07-claude-session-context-engine-cp4-d7-export.zip`.
     - SHA-256 `4E1EA17C35BF0E0C6B744A579A911E9B769313969C19430CDCEF47F3FA20A862`.
     - It is a single-file ZIP of the session's raw transcript JSONL (71,505 records), made by the
       operator. The app's Export refuses sessions over 200 MB, and this one was 238 MB. Codex
       confirmed that the single-file ZIP is sufficient provenance (2026-10-07).
     - It covers the operator's 2026-10-04 offline release (`2026-10-04T11:26:55.284Z`, 16:56:55 IST;
       record `b34978ea-d159-41c0-bee3-ad74a26a5bb2`, line 57140), quoted in ADR-018.
       - Claude checked inside the archive that the message equals, unchanged, the "Offline and free
         release" block of Codex's sealed release text (SHA-256 `404354cf…`).
       - Codex independently confirmed the message.
     - S4 is external archival provenance, not a build/test/runtime input. No raw transcript is
       added to the repository.
   - **Source S5.** Plan 11.30 operator messages dated 2026-10-04 in Codex chat
     `01a10617-9940-72c0-a5e2-e3f8c3241055` (drafted as S3 on the Plan 11.30 branch before main filed S3/S4).
     - External transcript excerpt: `optimus-handoff\decisions-sources\2026-10-04-codex-plan-11-30-operator-decisions-export.json`.
     - SHA-256: `3DDD90F7FCB52DE88059E8A4582CFF37A6EF27BDA816A32A34E986E39CFB20D5`.
     - Four exact original messages: review/simplicity instruction (`10:02:14.535Z`), Codex approval
       question (`10:11:16.427Z`), operator approval (`10:14:05.341Z`) and Claude assignment
       (`10:17:01.533Z`), all 2026-10-04 UTC. Explicitly scoped excerpt, not a full export.
       ADR-020 reproduces operator words and authority boundaries. Raw S5 is archival provenance,
       never an operating, test or release dependency; S1–S4 retain their existing meanings.
   - **Source S6.** Plan 11.29 cutover-proposal request, operator message dated 2026-10-11 (23:29:18.943 IST;
     UTC 17:59:18.943) in Codex chat `01a1027e-9c55-7952-979b-af01fd93aa9f`.
     - External transcript excerpt: `optimus-handoff\decisions-sources\2026-10-11-codex-cutover-operator-excerpt.json`.
     - SHA-256: `D79F6A29713E7EC054F5BE567634F07D57001193269FEE171234364747964AF8`.
     - One exact original message (source line 3184, `2026-10-11T17:59:18.943Z`), extracted by Codex and checked
       by Claude against the quoted text. Explicitly scoped excerpt, not a full export. ADR-021 reproduces the
       operator's words and authority boundaries. Raw S6 is archival provenance, never an operating, test or
       release dependency; S1–S5 retain their existing meanings.
   - **Source S7.** Plan 11.29 mechanism acceptance, operator message dated 2026-10-12 (14:09:30.351 IST;
     UTC 08:39:30.351) in the Claude Desktop session `7c7198ea-e124-4199-ab9c-49de5eda155d`.
     - External transcript excerpt: `optimus-handoff\decisions-sources\2026-10-12-claude-cutover-mechanism-acceptance-excerpt.json`.
     - SHA-256: `7D199F098C4AF58BB588467D56E576589066DBD5D3816116BE7843FB85BB289A`.
     - One exact original record (source line 10327, `2026-10-12T08:39:30.351Z`): the operator's typed
       "Accepted per wording above", sent with Codex's pasted acceptance wording, which it adopts by
       reference. The pasted wording is agent text and the typed sentence is operator text. Extracted by
       Codex and checked by Claude against the session transcript (text, times, ids). Explicitly scoped
       excerpt, not a full export. ADR-021's index row records the acceptance and its limits. Raw S7 is
       archival provenance, never an operating, test or release dependency; S1–S6 retain their existing meanings.
   - **Source S8.** Plan 11.29 work-register clarification, operator message dated 2026-10-13 (02:41:22.999 IST;
     UTC 2026-10-12 21:11:22.999) in Codex chat `01a1027e-9c55-7952-979b-af01fd93aa9f`.
     - External transcript excerpt: `optimus-handoff\decisions-sources\2026-10-13-codex-work-register-operator-excerpt.json`.
     - SHA-256: `A5E20507490AC8A6D3258DB9C94BCD3EB54A4A845EB644EAE1A19106738D9AEC`.
     - One exact original message (source line 5653, `2026-10-12T21:11:22.999Z`, message `msg_01a131f4-b477-7df2-ad6d-30c73c402069`), extracted by Codex and checked by
       Claude against the original Codex session file (line, text, time and ids; the excerpt's record equals the session line in every field).
       Explicitly scoped excerpt, not a full export. ADR-022 reproduces the operator's words and authority boundaries. Raw S8 is
       archival provenance, never an operating, test or release dependency; S1–S7 retain their existing meanings.
   - **Source S9.** Plan 12.2 plan agreement and offline approval, operator messages dated 2026-10-18 (13:33:57.072 and
     16:37:49.501 IST; UTC 08:03:57.072 and 11:07:49.501) in Codex chat `01a102cf-53c7-7cb1-b470-0f0f4efcbb0e`.
     - External excerpt: `optimus-handoff\decisions-sources\2026-10-18-plan12-offline-approval-direct-chat-excerpt.md`.
     - SHA-256: `3609DCE2EDD757CA6993C33A41A2113ED0E31B161D6663C92C1FFFA1B5E871DF`.
     - A Codex-produced excerpt of two direct operator messages, the planning instruction and the answer "Approved", with
       Codex's approval question as recorded in its saved coordination state. It is not a raw transcript export or a signed
       operator receipt. The excerpt gives no message time or identifier; its `2026-10-18T11:10:02.175974Z` is Codex's
       recording time, not a message time.
     - Claude copied it byte-identically and checked both messages, read-only, against the original Codex session file: the
       instruction at line 52221 (`2026-10-18T08:03:57.072Z`, message `msg_01a14e09-f210-7413-ba88-5b28b5984d09`) and
       "Approved" at line 52406 (`2026-10-18T11:07:49.501Z`, message `msg_01a14eb2-497d-79f3-aa33-ff076ec5ad97`). Each text
       equals its quote apart from a trailing newline. Codex asked the question in chat at `2026-10-18T08:15:10.571Z`, and no
       other human message came before the answer.
     - The relay to Claude (#237 comment 6249169293, with its handoff and readback) is coordination evidence, not a direct
       source or a new approval. Explicitly scoped excerpt, not a full export. ADR-023 reproduces the operator's words and
       authority boundaries. Raw S9 is archival provenance, never an operating, test or release dependency; S1–S8 retain
       their existing meanings.
   - **Source S10.** Plan 12 decisions, operator messages dated 2026-10-22 and 2026-10-23 in the Claude session for
     the Plan 12 next-item thread (session `817f38ae-e1fb-432b-a2e9-d7827bd97aa3`): the memory discovery answers,
     scope freeze, M0a split, spec and plan approvals and memory filing approval; the loop-control decisions D1–D3;
     the Auto research request; the priority and Auto decisions P1 and A1–A5; and the filing approval for Plans 12.3
     and 12.4.
     - External transcript export: `optimus-handoff\decisions-sources\2026-10-23-claude-session-plan12-export.zip`, produced by the app's
       session Export, 16,998,203 bytes.
     - SHA-256: `B3B52E66E3E3AFA99034125AD690914B7F03610C41F5BDC63F27331EA1FAC2E1`.
     - Claude checked, read-only, that each quoted decision appears verbatim in a user turn of the export's main
       transcript. A full app export, not an excerpt. Raw S10 is archival provenance, never an operating, test or
       release dependency; S1–S9 retain their existing meanings.
   - **Source S11.** Plan 12.4 v7 decisions, operator messages dated 2026-10-25 in the Claude session for the Plan 12.4
     Auto thread (session `bbe75542-b5c9-4de6-92d1-5e865d05eece`): the request that tiers stay fixed and models be
     configuration, the instruction to draft v7, and the approval of v7 with decisions N1(a) and N2(a).
     - External transcript export: `optimus-handoff\decisions-sources\2026-10-25-claude-session-plan12-4-v7-export.zip`, produced
       by the app's session Export, 3,258,517 bytes.
     - SHA-256: `F72D0A6D3C3BEA81DEA5EEAB57BA714E16D3F2A591B65F8BE3AB763EB0623504`.
     - Claude checked, read-only, that each quoted decision appears verbatim in a user turn of the export's main
       transcript. A full app export, not an excerpt. Raw S11 is archival provenance, never an operating, test or
       release dependency; S1–S10 retain their existing meanings.
   - **Source S12.** The #400 (R-15) decision N3, the operator's message of 2026-10-26 in the Claude session for the
     Plan 12.4 Auto thread (session `bbe75542-b5c9-4de6-92d1-5e865d05eece`): the approval of option b1 with Codex round
     58's conditions and its residual risk, main-first delivery, and posting the round-58 review to #400.
     - External transcript export: `optimus-handoff\decisions-sources\2026-10-26-claude-session-400-b1-export.zip`, produced
       by the app's session Export, 10,476,954 bytes.
     - SHA-256: `08947E807171B0C3259BED316490567CE1E2B4A27867200DFDF6345029753618`.
     - Claude checked, read-only, that the quoted decision appears verbatim in a human user turn of the export's main
       transcript (`2026-10-26T04:17:04.480Z`). A full app export, not an excerpt. Raw S12 is archival provenance, never
       an operating, test or release dependency; S1–S11 retain their existing meanings.
   - **Source S13.** Two operator messages of 2026-10-26 in the Claude session for the Plan 12.4 Auto thread (session
     `bbe75542-b5c9-4de6-92d1-5e865d05eece`):
     - **Pilot deviation N4:** the classifier output reserve of 1,024, the unknown-cost call carried as a provision,
       and the follow-up issue.
     - **The ADR-007 acceptance:** arm H as Auto mode's judge per the pre-registered rule and Codex round 62, with its
       limitations, and the instruction to draft round 2.

     The source record:
     - External transcript export: `optimus-handoff\decisions-sources\2026-10-26-claude-session-plan12-4-adr027-export.zip`,
       produced by the app's session Export, 14,044,749 bytes.
     - SHA-256: `35187F1129264F5622926FA788747312B65EA11536337307288A9D9DA38FCECB`.
     - Claude checked, read-only, that each quoted decision appears verbatim in a human user turn of the export's main
       transcript (N4 `2026-10-26T06:54:23.146Z`; the acceptance `2026-10-26T12:49:38.157Z`). A full app export, not an
       excerpt. Raw S13 is archival provenance, never an operating, test or release dependency; S1–S12 retain their
       existing meanings.
   - **Source S14.** Two operator messages of 2026-10-26 in the same session:
     - **Plan 12.4 Checkpoint A:** the approval of the `auto` hash, manifest option (ii), and round 2's R1(a), R2(a)
       and R3, with the instruction to draft Plan 12.4 v9.
     - **The GitHub writes:** the approval to file the two Plan 12.4 follow-up issues and to post the v9 note on #395.

     The source record:
     - External transcript export: `optimus-handoff\decisions-sources\2026-10-26-claude-session-plan12-4-v9-export.zip`,
       produced by the app's session Export, 15,102,277 bytes.
     - SHA-256: `031879BDA071E83A75D986272B7DFCA94149CAA35E36AF82284377819749F8F2`.
     - Claude checked, read-only, that each quoted decision appears verbatim in a human user turn of the export's main
       transcript (`2026-10-26T13:16:56.400Z` and `2026-10-26T13:38:04.632Z`). A full app export, not an excerpt. Raw
       S14 is archival provenance, never an operating, test or release dependency; S1–S13 retain their existing
       meanings.
   - **Source S15.** Four operator messages of 2026-10-27 in the same session:
     - **Plan 12.4 Checkpoint B:** the live acpx slices, one per routable tier, and the merge after they pass (CB1);
       the HLD v2.22 / LLD v2.45 successor with `SKIP=check-added-large-files` for its PDFs (CB2).
     - **Round 2:** option (c), dropping the L and HL arms (R4); the turn sizes from the operator's Claude Code usage
       counts (N6); the reused two-call round-1 row (N7); the paid release.
     - **Checkpoint R2:** the acceptance of round 2, H staying, and #426 closed as not needed (CR2), with the
       close-out instruction.

     The source record:
     - External transcript export: `optimus-handoff\decisions-sources\2026-10-27-claude-session-plan12-4-r2-export.zip`,
       produced by the app's session Export, 34,129,684 bytes.
     - SHA-256: `8BFA4F333B462C157363A7E897639AD1DFE7322F899457E89343D6A03F1EDD85`.
     - Claude checked, read-only, that each quoted decision appears verbatim in a human user turn of the export's main
       transcript (`2026-10-27T06:54:07.529Z`, `2026-10-27T08:57:44.918Z`, `2026-10-27T13:47:50.587Z` and
       `2026-10-27T16:35:31.612Z`). A full app export, not an excerpt. Raw S15 is archival provenance, never an
       operating, test or release dependency; S1–S14 retain their existing meanings.
   - **Source S16.** Two operator messages of 2026-10-27 in the same session, for #397 (ADR-029):
     - **The priority:** "#397 - can we get this done first? Then test auto live inside Zed".
     - **E1, ADR-009 open item 4:** the answer "(a) Automatic (Recommended)", given through AskUserQuestion.

     The source record:
     - External transcript export: `optimus-handoff\decisions-sources\2026-10-29-claude-session-p397-adr029-export.zip`,
       produced by the app's session Export, 80,115,213 bytes.
     - SHA-256: `D7577AA62433E428207181BE3C9256101B3B1AC52421B417E2667B589884BE5C`.
     - Claude checked, read-only, that each quoted decision appears verbatim in a human user turn of the export's main
       transcript (`2026-10-27T17:55:19.733Z`, typed; `2026-10-27T18:39:44.925Z`, the AskUserQuestion answer). The
       question and each option's description, as shown to the operator, are in the assistant turn that asked it
       (`2026-10-27T18:38:35.950Z`). A full app export, not an excerpt. Raw S16 is archival provenance, never an
       operating, test or release dependency; S1–S15 retain their existing meanings.
   - **Source S17.** One operator message of 2026-11-01 in the Claude session for Plan 12.8 (#454), for ADR-033:
     "If the reviewer is happy to change it, then please change the status of ADR-032".

     The source record:
     - External transcript export: `optimus-handoff\decisions-sources\2026-11-01-claude-session-p128-adr033-export.zip`,
       produced by the app's session Export, 12,045,291 bytes.
     - SHA-256: `1C2FECA704902E5F2E61FA0392BE2C7BBAC2D792EB73A3808BDBD8909BB328B0`.
     - Claude checked, read-only, that the quoted decision appears verbatim in a human user turn of the export's main
       transcript (`2026-11-01T07:08:54.254Z`). A full app export, not an excerpt. Raw S17 is archival provenance,
       never an operating, test or release dependency; S1–S16 retain their existing meanings.
   - **Source S18.** The operator's answers of 2026-11-01 in the Claude session for Plan 12.9 (#248), for ADR-034:
     the plan number, "Plan 12.9 (Recommended)"; D1, "/savings in Zed (Recommended)"; D2, "Current session
     (Recommended)"; D3, "I recollect showing a tabular view that means showing cost savings against various options for
     e.g. against Claude Sonnet 5.5 , Opus 5.5 - it does not have to be models included in Optimus (vs comparison)"; the
     plan approvals, "Approve and file (Recommended)" (v1) and "Approve v2 and file (Recommended)" (v2).

     The source record:
     - External transcript export: `optimus-handoff\decisions-sources\2026-11-01-claude-session-p129-adr034-export.zip`,
       produced by the app's session Export, 2,728,877 bytes.
     - SHA-256: `67AA38D34E6B6DE1BCFAA90B11A3AD03B7B841DDB827E2C68EA4415EADFC7C51`.
     - Claude checked, read-only, that each quoted answer appears verbatim in a human user turn (the AskUserQuestion
       answers) of the export's main transcript: `2026-11-01T07:56:08.017Z` (plan number), `2026-11-01T09:05:11.882Z`
       (v1 approval, D1–D3) and `2026-11-01T10:29:04.909Z` (v2 approval). The questions and each option's description,
       as shown to the operator, are in the assistant turns that asked them. A full app export, not an excerpt. Raw S18
       is archival provenance, never an operating, test or release dependency; S1–S17 retain their existing meanings.
   - **Source S19.** One operator message of 2026-11-02 in the Claude session for Plan 12.9 (#248), for ADR-035:
     "please make necessary corrections and update the ADR abd any changes for closure".

     The source record:
     - External transcript export: `optimus-handoff\decisions-sources\2026-11-02-claude-session-p129-adr035-export.zip`,
       produced by the app's session Export, 37,757,468 bytes.
     - SHA-256: `D5A94DFCB511E62DA37C4E752A62EB81E12C9FC0EF56F170EAF32B27319ACA0F`.
     - Claude checked, read-only, that the quoted decision is the whole text of a human user turn of the export's main
       transcript (`2026-11-02T17:27:53.324Z`). A full app export, not an excerpt. Raw S19 is archival provenance, never
       an operating, test or release dependency; S1–S18 retain their existing meanings.
   - **Source S20.** Operator messages in the Claude session for Plan 12.10 (#469):
     - **For ADR-040,** 2026-11-16: "I accept ADR-036 to ADR-039."
     - **The earlier decisions recorded in ADR-036 to ADR-039:** the plan approval, "Approve this hash" (2026-11-03); the
       mechanism choice, "Build the prefix fix" (2026-11-05); and the v2 approval and releases, "Approved. Go ahead.
       #1 - #3" (2026-11-05).

     The source record:
     - External transcript export:
       `optimus-handoff\decisions-sources\p1210-adr-036-039-acceptance\session-export-1794825456966.zip`, produced by
       the app's session Export, 59,851,053 bytes.
     - SHA-256: `3E0EF9DA1574872517558232F9F7E393169E9C355081AB2AD297DC9E9DD7E4B6`.
     - Claude checked, read-only, that the acceptance appears verbatim in a human user turn of the export's
       `transcript.jsonl` (`2026-11-16T10:37:06.348Z`), and that each earlier quote is the whole text of one
       (`2026-11-03T05:22:24.633Z`, `2026-11-05T12:32:31.813Z` and `2026-11-05T14:51:09.445Z`). Codex checked the same
       in round 100. A full app export, not an excerpt. Raw S20 is archival
       provenance, never an operating, test or release dependency; S1–S19 retain their existing meanings.
   - **Source S21.** Operator messages in the Claude session for Plans 12.14 and 12.15 (#673), for ADR-049 (dates in the
     operator's timezone): "Let us go with the successor plan in that case", "Yes, 12.15 is fine" and "Approve hash +
     decisions" (2026-11-27), and "Adopt it" (2026-11-29).

     The source record:
     - External transcript export:
       `optimus-handoff\decisions-sources\2026-12-02-claude-session-p1215-adr049-export.zip`, 82,479,828 bytes, produced
       by the app's session Export on 2026-12-02. ADR-049 assigns the export to the operator. Claude ran the app's Export
       on the operator's behalf after the operator wrote "Please go ahead with teh export as you see fit" in a separate
       Claude session on 2026-12-02. That instruction is outside both archived transcripts (S21 and S24).
     - SHA-256: `F223120875C6D81F185F386C07BA33191FA7AC9E8481EBD0DF79228DEBDDCA42`.
     - Claude checked, read-only, that each of the four decision quotes above is the full text the operator entered in a
       human user turn of the export's `transcript.jsonl` (`2026-11-27T04:52:27.037Z`, `2026-11-27T04:58:59.049Z`,
       `2026-11-27T05:45:56.955Z` and `2026-11-28T20:09:15.448Z`). Codex checked both archives, the quotes and the times
       (session 01a23741-fb7c-7642-b0c4-e153249a9373). A full app export, not an excerpt. Raw S21 is archival provenance,
       never an operating, test or release dependency; S1–S20 retain their existing meanings. S22 and S23 were registered
       first.
   - **Source S22.** The operator's answers in the Claude session that planned Plan 12.16 (#738), for ADR-050
     (2026-11-30 in the operator's timezone):
     - **The six selections ADR-050 records:** "New ADR-050 (Recommended)", "Yes, 12.16 (Recommended)", "Archive in M6,
       plaintext (Recommended)", "Lean M6, file the rule (Recommended)", "Host-written summary (Recommended)" and "No
       item references (Recommended)".
     - **The filing approvals:** "Approve hash + decisions", then "Approve 523e1ac2…9d0c" for the plan's corrected hash.
     - **The decision to leave the reason open:** "Leave it open". The operator gave the reason later, in S23.

     The source record:
     - External transcript export:
       `optimus-handoff\decisions-sources\2026-12-02-claude-session-p1216-plan-adr050-export.zip`, produced by the app's
       session Export on 2026-12-02, 4,030,507 bytes.
     - SHA-256: `1E96C4E66B9268E8B59E8CD7B5E8DF05BE8E26E9CE27B6410C6BFF51C46CEAD2`.
     - Claude checked, read-only, that each answer is in a human user turn (the AskUserQuestion answers) of the export's
       `transcript.jsonl`: `2026-11-29T18:40:46.425Z` (the first three selections), `2026-11-29T19:06:15.741Z` (the next
       two), `2026-11-29T19:52:24.419Z` (the sixth), `2026-11-29T20:23:43.008Z` (the first approval and "Leave it open")
       and `2026-11-29T20:29:01.449Z` (the corrected hash). A full app export, not an excerpt. Raw S22 is archival
       provenance, never an operating, test or release dependency; S1–S20 retain their existing meanings, and S21 was
       reserved for ADR-049's export.
   - **Source S23.** Operator messages of 2026-12-02 in the Claude session that implemented Plan 12.16 (#738), for ADR-053
     and for ADR-050's scheduling reason. ADR-053 quotes them in full or as marked excerpts:
     - **The reason:** "Because Encryption is complex, so it will go last as I don't want to spend time on it when other
       features are pending".
     - **The order:** the message that asked for a preliminary analysis of M7, "Can M5a and M5b come before M7?" and
       "Yes, that order".

     The source record:
     - External transcript export:
       `optimus-handoff\decisions-sources\2026-12-02-claude-session-p1216-impl-adr053-export.zip`, produced by the app's
       session Export on 2026-12-02, 22,739,932 bytes.
     - SHA-256: `BF94B8C7127C84F16E0438A90BD11922804D791DA2AFB4066C22DCA95679C398`.
     - Claude checked, read-only, that the quotes are in human user turns of the export's `transcript.jsonl`:
       `2026-12-02T10:41:25.281Z` (the reason, answering the line ADR-053 quotes), `2026-12-02T10:50:34.386Z`,
       `2026-12-02T11:01:30.285Z` and `2026-12-02T11:02:22.495Z` ("Yes, that order"). The approval box is the wrap-up call
       at `2026-12-02T11:01:37.247Z`. Its recap said M5b should start with its probe, and its question asked the operator
       to approve the order. In the same turn, before the operator answered, Claude recommended moving straight to M7 if
       the probe showed no clear gain (`2026-12-02T11:01:44.217Z`). That choice remains open in ADR-053 item 2. The
       M7a-first recommendation is at `2026-12-02T10:51:52.644Z`. Codex checked both archives, the quotes and the times
       (session 01a23700-d18a-7653-8491-f6083e7683be). A full app export, not an excerpt. Raw S23 is archival provenance,
       never an operating, test or release dependency; S1–S22 retain their existing meanings.
   - **Source S24.** One operator message of 2026-11-16 in the Claude session for ADR-040 (#482), for ADR-041: "It should be
     turned on by default".

     The source record:
     - External transcript export:
       `optimus-handoff\decisions-sources\2026-12-02-claude-session-p1210-adr041-export.zip`, 2,567,958 bytes, produced by
       the app's session Export on 2026-12-02, which Claude ran on the same instruction as S21's.
     - SHA-256: `868307E91A82AAAA5AD9E7FFCF36D2AC4053D46194E80FF76925543AF5AF3757`.
     - Claude checked, read-only, that the quote is the full text the operator entered in the human user turn at
       `2026-11-16T12:37:54.449Z` in `transcript.jsonl`. The exported turn also contains a separate system-reminder block.
       The operator was answering Claude's explanation of ADR-039's `prefix` mode at `2026-11-16T12:37:35.512Z`. A full
       app export, not an excerpt. Raw S24 is archival provenance, never an operating, test or release dependency; S1–S23
       retain their existing meanings.
2. **Label the decider.** Each record says who decided: the operator, an agent (Claude or Codex), or an
   agent proposal still awaiting the operator. A value an agent chose must never read as an operator
   requirement.
3. **No binary decisions.** Every record lists the options considered, with their pros and cons, and the
   trade-off reasoning.
4. **Status** is one of Proposed, Accepted, Accepted-with-open-items, Deferred or Superseded.
5. **A record never changes once it has merged. A change is a new record.**
   - **Where this came from.** The operator assumed, on 2026-09-30: "I am assuming ADR will not change
     once written, we only have a new one that supersedes it?" Claude and Codex agreed to make that the
     rule.
   - **One publication-freeze rule:**
     - **Before its first merge to `main`,** a record is an unpublished draft. It may be revised during
       review, including when it records an operator decision that is already accepted.
     - **On first merge, every record is frozen byte for byte,** including records whose decision status is
       Proposed.
     - **After that,** corrections, completions, acceptance and supersession all use a **new** record that
       names what it affects ("Completes ADR-00N item X", "Accepts ADR-00N", "Corrects ADR-00N",
       "Supersedes ADR-00N").
     - The mutable index records the effective decision status and preserves links to unchanged
       predecessors.
   - Freezing defines when bytes stop changing. It does **not** turn a Proposed mechanism into an accepted
     decision.
   - The first batch (ADR-001 to 012) was revised in review before its first merge, after Codex's reviews
     on 2026-09-30.
   - **A fully superseded record moves unchanged to `archive/`** beside this folder's records, following
     the repository convention in `docs/README.md`.
     - This index, the only mutable part of the log, keeps its row, **links to its archived location** so
       the published link still resolves, and marks it "Superseded by ADR-0NN".
     - Its line in `docs/README.md` is removed, as the docs-index test requires.
     - Tools find documents by file name (`tools/doc_paths.py`), but a Markdown link in another document
       that points at the old path will not follow the move in a browser. Link to a record through this
       index where practical.
   - **The index Status column is mutable and shows the effective state,** for example
     "Accepted-with-open-items; item 1 completed by ADR-013". A frozen file keeps the status it had when
     it merged.
6. **Read before proposing.** Any agent working in an area reads the relevant records first and does not
   re-derive or contradict an Accepted one. If new evidence conflicts, raise it explicitly with the
   operator.
7. **Keep evidence separate from interpretation.** Facts carry their source: a file and line, a commit, a
   URL and date. Interpretations are labelled as such. Survey findings are stated as what the surveyed
   sources show, never as universal claims.
8. **State the authority boundary.** Keep these apart:
   - an operator's acceptance of a requirement or policy;
   - a proposed mechanism, default or number;
   - authority to implement, commit, publish, merge or make paid calls.

   A record accepted "with open items" may accept the requirement while its mechanism stays proposed.
   **No record commissions implementation** on its own.
9. **Work lives in its GitHub issue, not here.** GitHub Issues are the work register ([ADR-022](ADR-022-github-issues-as-the-work-register.md)); the consolidated
   deferred-followups backlog is transitional and holds work, owners, statuses and next gates only for records not yet marked `Moved`,
   whose GitHub issues own them. Filing a record does not close an existing owner or authorize implementation or paid calls.

## Index

| ADR | Title | Status | Decider | Date |
|---|---|---|---|---|
| [001](ADR-001-context-engine-separate-product.md) | The Context Engine is a separate, loosely coupled product; the Optimus floor stays | Accepted | Operator; details agreed by Claude and Codex | 2026-09-28 to 09-30 |
| [002](ADR-002-history-strategies-and-picker.md) | History strategies (compaction default, hybrid, sliding window) and the IDE picker | Accepted; effect-repair placement clarified by [ADR-013](ADR-013-plan12-effect-producer-repair.md); offline repair evidence accepted in Package A; main publication/live gates remain | Operator; definitions agreed by Claude and Codex | 2026-09-29 to 09-30 |
| [003](ADR-003-context-ceiling-and-history-limits.md) | Context ceiling of about 256K for all models; history may exceed 512 KiB while the engine is attached; Haiku removed | Accepted-with-open-items; D7 interpretation completed by [ADR-014](ADR-014-all-session-request-guard-floor-clarification.md); measurement obligations remain | Operator | 2026-09-30 |
| [004](ADR-004-curated-model-registry.md) | Curated model registry (YAML), tiers, origin rule, per-token selection among eligible models | Accepted-with-open-items; option C (the operator override) completed by [ADR-025](ADR-025-models-are-configuration-per-model-admission.md) | Operator; mechanism proposed by Claude, reviewed by Codex | 2026-09-30 |
| [005](ADR-005-cost-alerts-not-limits.md) | Cost policy: alerts and warnings, not limits | Accepted; sequencing completed by [ADR-015](ADR-015-cost-stop-removal-sequencing.md); runtime migration still owed | Operator | 2026-09-30 |
| [006](ADR-006-summarizer-model.md) | The summarizer comes from the ultra-cheap tier | Accepted-with-open-items | Operator | 2026-09-30 |
| [007](ADR-007-auto-mode-tier-routing.md) | Auto mode: classify each request into a tier | Accepted by [ADR-028](ADR-028-accepts-adr-007-auto-judge-h.md), with arm H (rules, then Jev) as the judge; ADR-009's bounded escalation, the exception to the turn binding that ADR-007 anticipates, is a present safeguard since [ADR-029](ADR-029-accepts-adr-009-rung-2-one-escalation.md) | Operator direction; design by Claude; pilot reviewed by Codex | 2026-09-30 |
| [008](ADR-008-final-review-step-and-modes.md) | A final review step, with Standard and Thorough modes | Proposed | Operator idea; design pending | 2026-09-30 |
| [009](ADR-009-loop-control-without-stopping-the-user.md) | Loop control that is never open-ended and never silently stops the user | Accepted as scoped by [ADR-024](ADR-024-accepts-adr-009-loop-control-phase-1-scope.md) (detector, one nudge, check-in; escalation after Auto); rung 2 (one move to the escalation model, in Auto) accepted by [ADR-029](ADR-029-accepts-adr-009-rung-2-one-escalation.md); interim cost-removal dependency clarified by [ADR-015](ADR-015-cost-stop-removal-sequencing.md) | Operator requirement; architecture by Claude, awaiting Codex | 2026-09-30 |
| [010](ADR-010-data-handling-for-chinese-model-routes.md) | Data handling on Chinese-model routes: no restriction now | Deferred | Operator | 2026-09-30 |
| [011](ADR-011-how-decisions-are-recorded.md) | How decisions are recorded | Accepted | Operator (requirement and repository home); mechanism agreed by Claude and Codex | 2026-09-30 |
| [012](ADR-012-cost-savings-report.md) | A cost-savings report is a Plan 12 feature | Accepted-with-open-items (requirement accepted; design in [ADR-034](ADR-034-cost-savings-report-read-and-presentation.md), accepted by [ADR-035](ADR-035-accepts-adr-034-cost-savings-report.md); B2, B3 and paid authority open in #463) | Operator; design by Claude, reviewed by Codex (Plan 12.9) | 2026-09-30 |
| [013](ADR-013-plan12-effect-producer-repair.md) | Effect/cancellation repair as Plan 12’s first code step; completes [ADR-002](ADR-002-history-strategies-and-picker.md) delivery prerequisite, relates to [ADR-001](ADR-001-context-engine-separate-product.md) | Accepted-with-open-items; Package A offline repair accepted; main publication/live gates remain | Operator; narrow mechanisms agreed by Claude/Codex | 2026-10-01 |
| [014](ADR-014-all-session-request-guard-floor-clarification.md) | All-session request guard and unchanged source floor; completes [ADR-003](ADR-003-context-ceiling-and-history-limits.md) D7 interpretation | Accepted-with-open-items; full-floor/estimator evidence owed | Operator | 2026-10-01 |
| [015](ADR-015-cost-stop-removal-sequencing.md) | Cost-stop removal after accounting/D6; completes [ADR-005](ADR-005-cost-alerts-not-limits.md) sequencing, clarifies [ADR-009](ADR-009-loop-control-without-stopping-the-user.md) dependency | Accepted-with-open-items; D6 and migration owed | Operator | 2026-10-01 |
| [016](ADR-016-checkpoint-review-cadence.md) | At most four checkpoint reviews; Fable then Codex; local focused-test commits and Package A publication | Accepted | Operator | 2026-10-02 |
| [017](ADR-017-package-a-coverage-exception.md) | Exact four-statement coverage residual at 38a465f | Accepted; terminal result remains NOT MET | Operator | 2026-10-01 |
| [018](ADR-018-plan12-cp4-numeric-policy.md) | Plan 12 CP4 measured numeric policy, whole-turn availability limitation and the D7 request-capacity exception; completes [ADR-003](ADR-003-context-ceiling-and-history-limits.md) numeric policy within Plan 12.2 | Accepted-with-open-items; numeric policy, one repack and whole-turn/D7 limitation accepted on 2026-10-04 (S4); on that date route qualification, summary-quality evidence and real-editor Task 13 remained open and activation/publication was held. Published through PR #276 (`c509fc8`, 2026-10-08); the shipped ordinary activation is decided by [ADR-023](ADR-023-plan12-shipped-empirical-admission-and-default-planner.md), which partially supersedes the earlier activation portions, and the current gates are tracked in #237 | Operator (2026-10-04, source S4); drafted by Codex, filed by Claude | 2026-10-04 |
| [019](ADR-019-plan12-task1-policy-integration.md) | Plan 12 accepted Task 1 mechanisms and governed integration; partial completion/clarification of [ADR-003](ADR-003-context-ceiling-and-history-limits.md) to [ADR-006](ADR-006-summarizer-model.md) | Proposed governed integration; the Task 1 mechanisms keep their 2026-10-02 acceptance in the archived first editions | Operator (2026-10-02 acceptance); integration proposed by Codex | 2026-10-04 |
| [020](ADR-020-test-cadence-product-coverage-and-staged-delivery.md) | Test cadence, product coverage, registry mechanisms and staged turnaround delivery | Accepted-with-open-items; Tasks 0–3 locally accepted/delivered; progress/command dispositions approved; local Task 6 accepted with approved checkout exception; report/docs delivered at 1c7be2d; Stage B Task 4/C/G accepted and local delivery verified at `43eb190`; Task 5/D accepted and local delivery verified at `66ddabf`; Stage B governance and local Task 6 accepted at measured `3cece0a`; results delivered at `26bd667`; Claude/Codex shared coverage responsibility clarified; v5 approved; I1 bootstrap local delivery verified at `6f1935d`; PR279 main-push baseline accepted at `4ed9b25`; current (2026-10-11): I1 merged on main via PR #279 (`4ed9b25`) and its main-push baseline accepted; I2/I3 integration merge committed locally at `ea88814e` (tree `9048bc8d`) and accepted, with I3 evidence including the WSL platform discharge; I4 exact-source finals accepted at `ea88814e` (Windows/WSL canonical gates and validation pass); S1 reader correction delivered at `343b233a` and accepted, with corrected-source I4 finals accepted at that pin (Windows/WSL canonical gates and validation pass; WSL platform obligation discharged at that pin only); documentary delivery `281f8ce7` accepted and its forward WSL platform obligation discharged; PR #280 published at `281f8ce7`, with its candidate Linux CI and seven-module safety comparison (no regression) accepted at merge ref `1946713e`; D3 documentary delivery `228b5f6f` accepted and its WSL platform obligation discharged; new-head CI accepted at merge ref `789586d7`; **effective status (2026-10-11, after Codex's 13:19:00 UTC acceptance): first merged to main by PR #280 at `3dc85529`, with its actual main-push CI and seven-module safety comparison accepted; the record is now byte-frozen.** Its dated "unpublished review draft until first merge" and status wording is historical and is not edited; a later policy or decision correction needs a new record. Current (2026-10-11, after Codex's 17:11:44 UTC acceptance): the terminal-docs PR #281 merged to main at `d5b4bec3` and its main-push CI accepted; the record's bytes are unchanged; Plan 11.30 v5 completed and archived (operator grant "YES", a direct operator reply in Codex chat on client date 2026-10-12, recorded by Codex at 2026-10-11 19:05:47 UTC, answering the exact question that approved closing Plan 11.30, archiving v5 and the kickoff, Checkpoint A, Checkpoint B dated 2026-10-05 and Task 3 records byte-for-byte, and one normal-hook closing commit). Cleanup held | Operator policy; mechanisms agreed by Claude/Codex | 2026-10-04 |
| [021](ADR-021-bounded-github-authority-switch.md) | Bounded GitHub authority switch for 49 Optimus work records; no frozen ADR is changed | Accepted. The operator accepted the mechanism on 2026-10-12 at 14:09:30 IST (source S7: "Accepted per wording above", adopting the pasted wording): GitHub issues become authoritative at the separately approved cutover merge, the backlog keeps compact pointers and pinned history, unmigrated work keeps its existing authority, and the reviewed 49 pre-merge and 49 post-merge update sequence is accepted. The acceptance authorizes no further writes, merge, A2A, P11-FU-42 delivery or cleanup. The 49 pre-merge issue updates were published and verified on 2026-10-12. Activated by the merge of PR #285 at `f4f0e2f8` (2026-10-12 19:39:01 IST); the 49 post-merge issue updates were then published and verified the same day, so the 98 updates are complete (release record: [`reports/github-work-tracking-migration.md`](../../reports/github-work-tracking-migration.md)). The 87 pending records, #33 and the A2A pilot (#225) were outside this decision and keep their existing authority. **Correction (2026-10-13, proposed):** its retained pool-first intake for new work is superseded by [ADR-022](ADR-022-github-issues-as-the-work-register.md); the rest of this record stands | Operator (requirements and activation authority; words verbatim, source S6; mechanism accepted 2026-10-12, source S7); mechanism proposed by Claude and accepted by Codex with clarifications; drafted by Codex, filed by Claude | 2026-10-12 |
| [022](ADR-022-github-issues-as-the-work-register.md) | GitHub Issues are the work register for all non-A2A Optimus work; the backlog is transitional; corrects only ADR-021's pool-first intake paragraph and sets the migration rules for the remaining open work | Operator requirement accepted. The operator's own message (source S8, verbatim in the record) says that open items migrate to GitHub Issues and that new plans and follow-ups are not recorded in the backlog; the rest of the relayed directive (documents keep scope, design, history and pointers; A2A stays deferred) is Codex's relay. The mechanism (unfinished work only, ownership-based exclusions, dependency-bounded execution groups) is agent-proposed by Claude; Codex reviewed the delivery and technically accepted it on 2026-10-13, subject to wording corrections made in the same delivery. The operator's acceptance of the mechanism is not recorded here; the executed migration groups ran under the operator's typed write approvals (see the record's migration record). Unpublished until its delivery merges; this record grants no further migration, write, commit, archival or cleanup | Operator (requirement; words verbatim in source S8 for the migration of open items and for keeping new plans and follow-ups out of the backlog); mechanism proposed by Claude, reviewed by Codex | 2026-10-13 |
| [023](ADR-023-plan12-shipped-empirical-admission-and-default-planner.md) | Plan 12.2 shipped empirical admission exception (Haiku 5.5, exact registry hash, `verified: false`) and medium-then-easy default planner; partially supersedes the verified-only admission and medium-only default/activation portions of earlier contracts and the related [ADR-003](ADR-003-context-ceiling-and-history-limits.md), [ADR-004](ADR-004-curated-model-registry.md) and [ADR-006](ADR-006-summarizer-model.md) integration claims | Accepted-with-open-items: the policy is accepted for the approved offline implementation, which ships with the Plan 12.2 delivery merge; the ordinary-launch proof for the shipped candidate is tracked in #237. The exception's binding to one hash and one model is superseded by [ADR-025](ADR-025-models-are-configuration-per-model-admission.md) | Operator (policy: the direct answer "Approved" in Codex chat, source S9; relayed to Claude in #237 6249169293, which is coordination evidence, not a new approval); drafted by Codex, filed by Claude | 2026-10-18 |
| [024](ADR-024-accepts-adr-009-loop-control-phase-1-scope.md) | Accepts [ADR-009](ADR-009-loop-control-without-stopping-the-user.md) as scoped for loop control Phase 1 (Plan 12.3): a detector, one nudge and a Continue/Stop check-in; thresholds 3, one nudge, Continue +3; the legacy goal loop retired; escalation after Auto | Accepted | Operator (D1–D3, source S10); mechanism details by Claude, reviewed by Codex | 2026-10-23 |
| [025](ADR-025-models-are-configuration-per-model-admission.md) | Models are configuration: per-model admission evidence in each registry entry, a conservative default estimator, per-model stops and the operator override; partially supersedes [ADR-023](ADR-023-plan12-shipped-empirical-admission-and-default-planner.md) and completes [ADR-004](ADR-004-curated-model-registry.md) option C | Accepted | Operator (N1(a) and N2(a), source S11); mechanism details by Claude, reviewed by Codex | 2026-10-25 |
| [026](ADR-026-exception-routes-accept-one-unflagged-guardrail-stage.md) | Exception routes accept exactly one unflagged `guardrail` router stage (`flagged` false; no detection, decision, action, conflict or scope); every other stage and fact still refuses; residual risk accepted (#400 option b1) | Accepted | Operator (decision N3, source S12); recommended by Codex (round 58); drafted and filed by Claude | 2026-10-26 |
| [027](ADR-027-idle-client-mcp-lifetime-contract.md) | Idle client-MCP suspension with in-memory ACP continuity and fresh identity-bound renewal of the former permission set | Operator-approved policy; core delivered via [#429](https://github.com/vibhanshu-agarwal/optimus-cost-agent/pull/429); the [ordering contract](2026-10-27-ordering-lifecycle-signals-queue-contract.md) partially supersedes ADR-027's secondary-failure chaining. Remaining issue-specific work is tracked in [#427](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/427) | Operator (policy); Codex (delivery); Claude (review) | 2026-10-26 |
| [028](ADR-028-accepts-adr-007-auto-judge-h.md) | Accepts [ADR-007](ADR-007-auto-mode-tier-routing.md) with arm H as Auto mode's per-turn judge: the rules when confident (≥ 0.8), otherwise Jev `choice`, routing one tier up below 0.95; selected by the Plan 12.4 pilot's pre-registered rule, with its limitations; round 2 (2026-10-27) kept H under the same rule (Checkpoint R2, source S15; [plan v10](../superpowers/plans/archive/2026-10-23-plan-12-4-auto-mode_v10.md)) | Accepted | Operator (source S13); recommended by Codex (round 62); drafted and filed by Claude | 2026-10-26 |
| [029](ADR-029-accepts-adr-009-rung-2-one-escalation.md) | Accepts [ADR-009](ADR-009-loop-control-without-stopping-the-user.md)'s rung 2 and settles its open item 4: in an interactive Auto session, once a recovery episode's nudge has not helped, the turn moves once to the escalation role's first routable model, with a live notice and price line, before the Continue/Stop check-in; the exception to the turn binding that [ADR-007](ADR-007-auto-mode-tier-routing.md) anticipates (#397) | Accepted; a real model stuck enough to escalate is still owed in #397 (scripted evidence stands in) | Operator (E1 option (a) and the priority, source S16); mechanism by Claude, reviewed by Codex (round 75 and follow-ups) | 2026-10-27 |
| [030](ADR-030-approval-records-in-bounded-keyring-parts.md) | Approval records larger than one Windows credential blob (2,560 UTF-16-LE bytes) are stored as at most two authenticated, generation-specific parts; the 1,800-byte policy and its rejection stay; one service-wide lock serializes the approvals keyring service (#433) | Accepted; its 1,800-byte limit, two-part maximum and R1 residual are partly superseded by [ADR-048](ADR-048-approval-capacity-and-legacy-retirement.md) | Operator (2026-10-28, AskUserQuestion in the Plan 12.4 session); recommended by Codex (rounds 76 and 78); drafted by Claude | 2026-10-28 |
| [031](ADR-031-project-memory-and-evidence.md) | Plan 12.x memory architecture as designed in v4; one includable-files policy for automatic context, indexing and anchor reads (security denials including #385's secret rule first, then `.gitignore`/`.optimusignore` via a pinned `pathspec`, no negation of a denial); registered project identity per Git common directory (Plan 12.6, #390); its automatic user admission is narrowly superseded by [ADR-044](ADR-044-explicit-user-actions-for-user-memory.md). Its delivery-order sentence is superseded by [ADR-050](ADR-050-memory-m6-before-m5a-m7-and-m3-part-3.md). [ADR-071](ADR-071-java-token-package-paths.md) narrows its secret-path rule for qualifying Java token files | Accepted | Operator (product decisions, source S10; #385 absorption and plan approval 2026-10-30); mechanisms by Claude, reviewed by Codex | 2026-10-30 |
| [032](ADR-032-durable-usage-capture-and-gateway-drain.md) | Durable usage capture (memory design v4 section 7): an fsynced host outbox uploaded with the existing Gateway URL and key; only the Gateway holds the Postgres credential and drains into an Optimus-owned, database-immutable ledger with committed cursors and per-turn coverage epochs (Plan 12.8, #454) | Accepted by [ADR-033](ADR-033-accepts-adr-032-durable-usage-capture.md) | Operator (credential boundary, 2026-10-31, with the Plan 12.8 plan-hash approval); mechanisms by Claude, reviewed by Codex | 2026-10-31 |
| [033](ADR-033-accepts-adr-032-durable-usage-capture.md) | Accepts [ADR-032](ADR-032-durable-usage-capture-and-gateway-drain.md) as merged: its decision, options and consequences and limits, unchanged (Plan 12.8, #454) | Accepted | Operator (source S17), through Codex's acceptance under the standing rule (round 91); drafted by Claude | 2026-11-01 |
| [034](ADR-034-cost-savings-report-read-and-presentation.md) | The cost-savings report (#248, ADR-012): an authenticated Gateway read route over the M0b ledger, one dated B1 column per configured reference model (registry or not), explicit Auto attribution and `/savings` in Zed; B2/B3 shown unavailable (Plan 12.9) | Accepted by [ADR-035](ADR-035-accepts-adr-034-cost-savings-report.md) | Operator (D1–D4, source S18); mechanisms by Claude, reviewed by Codex | 2026-11-01 |
| [035](ADR-035-accepts-adr-034-cost-savings-report.md) | Accepts [ADR-034](ADR-034-cost-savings-report-read-and-presentation.md) as merged: its decision, options and consequences and limits, unchanged; delivery evidence stays qualified (Plan 12.9, #248) | Accepted | Operator (source S19 as interpreted; acceptance takes effect only on the operator-approved merge of ADR-035); reviewed by Codex (round 97); drafted by Claude | 2026-11-02 |
| [036](ADR-036-local-gateway-attach-identity.md) | A launch reuses a local Gateway only when it proves this launch's configuration: an authenticated identity route, request binding and a visible refusal in the Agent Panel (#465, Plan 12.10) | Accepted by [ADR-040](ADR-040-accepts-adr-036-to-039-plan-12-10-memory-m1.md); the plan's exact hash approved by the operator on 2026-11-03 | Operator (plan approval and record acceptance, source S20); drafted by Claude; Codex review at CP1 | 2026-11-03 |
| [037](ADR-037-context-index-storage-setup-and-worker.md) | The context index lives behind a Gateway route on a dedicated Redis set up once in a terminal: host-asserted scopes, numbered epochs, fenced writers, B1 persistence and a resumable worker. | Accepted by [ADR-040](ADR-040-accepts-adr-036-to-039-plan-12-10-memory-m1.md); the plan's exact hash approved by the operator on 2026-11-03 | Operator (plan approval and record acceptance, source S20); drafted by Claude; Codex review at CP2 | 2026-11-03 |
| [038](ADR-038-context-index-retrieval-tools-and-caching.md) | A turn gets ranked context whose bodies are verified against disk, four read-only tools in Chat and Agent, opt-in provider caching per route, and the named files' unsaved text in that turn's memory only. A stale record is left out, and absence covers only what was inspected. | Accepted by [ADR-040](ADR-040-accepts-adr-036-to-039-plan-12-10-memory-m1.md); the plan's exact hash approved by the operator on 2026-11-03. Task 5 delivery evidence supersedes the record's implementation and "not yet proved" notes, whose bytes are kept: `reports/plan12-memory-m1/qualification.json`, `qualify-6.json`, `retrieval-fresh2-held-out.json` and `zed-ui.json` key `task5`. Its pack budget is qualified for the Haiku 5.5 entry by [ADR-049](ADR-049-model-aware-context-budget-for-haiku-5-5.md) | Operator (plan approval and record acceptance, source S20); drafted by Claude; Codex review at CP3 | 2026-11-04 |
| [039](ADR-039-provider-cache-breakpoint-after-the-map.md) | Provider caching marks only the stable start of a request, through the repository map, in a new opt-in route mode, because a measured changed question reads nothing under root caching. Changes how ADR-038's opt-in caching is delivered for M1; `top_level` stays for compatibility, unselected. | Accepted by [ADR-040](ADR-040-accepts-adr-036-to-039-plan-12-10-memory-m1.md); on by default on the shipped Haiku route by [ADR-041](ADR-041-prefix-prompt-caching-on-by-default.md); the operator chose the mechanism and approved Plan 12.10 v2's hash on 2026-11-05 (v3, bound by Codex review 37, is now the plan of record) | Operator (mechanism choice, plan v2 approval and record acceptance, source S20); drafted by Claude; Codex review 17 | 2026-11-05 |
| [040](ADR-040-accepts-adr-036-to-039-plan-12-10-memory-m1.md) | Accepts [ADR-036](ADR-036-local-gateway-attach-identity.md) to [ADR-039](ADR-039-provider-cache-breakpoint-after-the-map.md) as merged: their decisions, options and consequences and limits, unchanged (Plan 12.10, #469, #482) | Accepted | Operator (source S20; acceptance takes effect on the operator-approved merge of ADR-040); drafted by Claude; reviewed by Codex (round 100) | 2026-11-16 |
| [041](ADR-041-prefix-prompt-caching-on-by-default.md) | Prefix prompt caching (ADR-039) is on by default on the shipped Haiku 5.5 route; the shipped and test-profile hashes move, and launches re-approve once (#485). Completes ADR-039's open item | Accepted | Operator (2026-11-16, Claude's ADR-040 session, source S24; takes effect on the operator-approved merge of ADR-041); drafted and implemented by Claude; reviewed by Codex | 2026-11-16 |
| [042](ADR-042-memory-store-topology-commit-and-recovery.md) | Accepted memory lives in one fenced stream per project on its own durable Redis behind a Gateway route, set up once in a terminal; a change is served only once `WAITAOF` confirms it on the appending connection. Records D2, D5 and D8 of Plan 12.11; completed by [ADR-045](ADR-045-completes-adr-042-deletion-journal-and-recovery-copy.md) (purge's deletion journal and the recovery copy, as delivered). | Proposed; the plan's exact hash approved by the operator on 2026-11-16 ([#490](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/490)) | Operator (plan approval); drafted by Claude; Codex review at CP1 | 2026-11-17 |
| [043](ADR-043-durable-acp-session-retention-and-replay.md) | Durable ACP sessions for #240 (Plan 11.7 v5 D1–D13): schema 2 over the existing Redis runtime; only sealed history resumes and interrupted state refuses; healthy uncommitted UI replays exactly; sliding TTL with no purge API; agent-selected, unmeasured numbers. Specifies the durable resume that [ADR-027](ADR-027-idle-client-mcp-lifetime-contract.md) left to [#240](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/240) | Accepted-with-open-items. The operator adopted D1–D13 on 2026-11-14. The current-Zed gate and P2 resource qualification remain open. Published through [PR #476](https://github.com/vibhanshu-agarwal/optimus-cost-agent/pull/476). | Operator (plan adoption, 2026-11-14, shared Codex #240 coordination chat; no source export filed); mechanisms proposed by Codex; drafted by Claude; reviewed locally by Codex | 2026-11-16 |
| [044](ADR-044-explicit-user-actions-for-user-memory.md) | User memory requires an explicit user action: fresh, version-bound host commands create, change or withdraw user items; automatic extraction captures off metadata (D9 stays); switch-on admits only an exact whole source statement and never an inferred update or withdrawal; agent lessons stay automatic; no review queue. Narrowly supersedes the automatic-user-admission part of [ADR-031](ADR-031-project-memory-and-evidence.md)'s “automatic memory” policy | Accepted: the operator chose option A and approved Plan 12.11 v4's exact hash on 2026-11-18 ([#490](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/490)); v5 is its conformance-only successor; the record's own status line still reads Proposed, as authored, and its provenance line was corrected by Codex before first merge | Operator (Claude chat, 2026-11-18); authored by Codex (CP3 gate review 1); Claude concurred | 2026-11-18 |
| [045](ADR-045-completes-adr-042-deletion-journal-and-recovery-copy.md) | Completes [ADR-042](ADR-042-memory-store-topology-commit-and-recovery.md) as delivered: purge's payload-free, fsynced, HMAC-checked deletion journal outside the Redis volume (CP2), and the same-drive plaintext recovery copy in the Agent Memory Repo layout, sealed by the Gateway and restored only into an empty project (CP3). ADR-042 stays frozen | Proposed; Codex review at CP4 ([#490](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/490)); operator acceptance separate | Mechanisms by Claude under the operator's D5 and D8 (quoted in ADR-042); drafted by Claude | 2026-11-20 |
| [046](ADR-046-context-why-ranked-ambiguity-and-6-10-partition.md) | `/why` explains this session's last context preparation from a RAM snapshot (D2); an ambiguous reference stops with its candidates ranked and never chosen, settled only by an exact path in the person's own prompt (D3, #242); planning evidence is split 6 KiB/10 KiB (D4, #245); a turn that did not complete selects by its prompt and plan only; visible workspace stops end as `end_turn` | Proposed; Codex review at CP3 ([#545](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/545)); operator acceptance separate | Mechanisms by Claude under the operator's D2–D4 (Plan 12.13 v3, approved "Approve hash + D1-D4"); drafted by Claude | 2026-11-23 |
| [047](ADR-047-acp-error-selection-at-request-boundaries.md) | Distinguish missing ACP dependencies, unavailable sessions and active-turn contention | [Independent review accepted](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/240#issuecomment-7190581260). Delivery tracked in [#304](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/304) | Operator approved implementation. Codex selected the available application code. | 2026-11-26 |
| [048](ADR-048-approval-capacity-and-legacy-retirement.md) | Approval records up to 6,400 bytes in at most five even parts (#289); legacy (identity v2) approvals are no longer promoted, and `revoke` deletes the workspace's current legacy address and an unauthenticated entry (#433 R1). Partly supersedes [ADR-030](ADR-030-approval-records-in-bounded-keyring-parts.md) (its 1,800-byte limit, two-part maximum and R1 residual) and closes the archived identity design's compatibility window | Accepted | Operator (2026-11-29, in the orchestrator session's chat: "ADR-048 accepted"); rulings relayed by the orchestrator under the operator's standing rule; recommended by Codex (Bundle L round 1); drafted by Claude | 2026-11-29 |
| [049](ADR-049-model-aware-context-budget-for-haiku-5-5.md) | One registry entry, Haiku 5.5, packs to a cost target (ceiling 32,768, target 19,660 at the registry's price) above [ADR-038](ADR-038-context-index-retrieval-tools-and-caching.md)'s 16,384-token budget and never below it, keeping the legacy selection and only adding; every other entry keeps ADR-038's budget (Plan 12.15, #673, successor to #243). [ADR-069](ADR-069-added-one-line-entries-for-haiku-5-5.md) replaces its target, policy version and pinned hashes | Accepted (effective on the operator-approved merge of ADR-049). Source S21 completes item 1, the session export for the quoted words | Operator (2026-11-29, Claude chat for Plan 12.15: "Adopt it"); mechanism by Claude and Codex through Plan 12.15, reviewed by Fable 5.2 and Codex CLI; drafted by Claude | 2026-11-29 |
| [050](ADR-050-memory-m6-before-m5a-m7-and-m3-part-3.md) | Schedules memory M6 after M2 and ahead of M5a, M7, M3 part 3 and M5b, superseding [ADR-031](ADR-031-project-memory-and-evidence.md)'s delivery-order sentence; M6's episode archive is plaintext task history (checkpoint facts and a host-written summary, no memory item references) with its own purge (Plan 12.16, #738) | Accepted-with-open-items. When [ADR-053](ADR-053-memory-slice-order-after-m6.md) takes effect, it completes item 1 (the operator's verbatim reason) and settles the order after M6. Item 2 (the session export) is completed by sources S22 and S23 | Operator (2026-11-30, Claude chat for Plan 12.16); drafted by Codex, reviewed by Fable 5.2 and Codex CLI | 2026-11-30 |
| [051](ADR-051-approvals-signing-key-rule-repair-and-rotation.md) | The approvals signing key has one validity rule (a `str` equal to the URL-safe Base64 of 32 bytes, one function every reader calls); `optimus-trust rotate-key` is the only repair of a malformed key; every locked store operation and client-MCP trust lookup uses the key read under that lock, so a rotation takes effect at once; evidence tools take the per-user lock and never create the key (#712, #713, #714). [#730](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/730) moves the session-start and renewal trust lookups to a dedicated worker and retains the locked key and record read. Does not change [ADR-030](ADR-030-approval-records-in-bounded-keyring-parts.md) or [ADR-048](ADR-048-approval-capacity-and-legacy-retirement.md) | Accepted | Operator (2026-11-30, orchestrator session for Bundle M: "Yes, merge and accept"); rulings by the orchestrator session under the operator's standing rule; reviewed by Codex (Bundle M design-note round and code rounds 1 to 3); drafted by Claude | 2026-11-30 |
| [052](ADR-052-parallel-ci-jobs-and-documentary-route.md) | Linux CI runs product tests (with coverage) and a reviewed list of tool tests (without) in parallel jobs, keeps every main push's evidence, and gives documentary PRs a fail-closed route without the coverage run (#785 pieces 3 and 4). Changes only Linux CI's execution rule from [ADR-020](ADR-020-test-cadence-product-coverage-and-staged-delivery.md) and #735 | Accepted; the CI changes wait for the record's acceptance conditions | Operator (2026-12-02, orchestrator chat: "Accept all eight", relayed verbatim by the orchestrator session); reviewed by Fable 5.2; drafted by Claude | 2026-12-02 |
| [053](ADR-053-memory-slice-order-after-m6.md) | Order after memory M6: M5a, M5b, M7, then M3 part 3 (encryption, #491) last. Completes [ADR-050](ADR-050-memory-m6-before-m5a-m7-and-m3-part-3.md) open item 1 and settles the order it left open | Accepted-with-open-items: item 1 (the session exports) is completed by sources S22 and S23; item 2 (the M5b probe disposition) is answered by [ADR-066](ADR-066-memory-m5b-scope-and-conditional-skip.md), with the actual disposition recorded in #937 (2026-12-25: M5b closed after its probe, M7 next); acceptance takes effect on the operator-approved merge | Operator (2026-12-02, Claude chat for Plan 12.16); drafted by Codex, reviewed by Fable 5.2 and Codex CLI | 2026-12-02 |
| [054](ADR-054-tool-tests-in-three-ci-shards.md) | The Linux tool tests run in three CI shards, without coverage, beside the one product job; the full-PR target becomes a 12 to 16 minute range to be confirmed by shadow runs (#785). Amends only [ADR-052](ADR-052-parallel-ci-jobs-and-documentary-route.md)'s Decision 1 job count and its full-PR target | Accepted | Operator (2026-12-02, orchestrator chat: "Tool tests in 3 shards", confirmed in the implementer chat); mechanisms and range by Claude | 2026-12-02 |
| [055](ADR-055-product-tests-in-two-ci-shards.md) | The Linux product tests run in two CI shards by path hash, with coverage combined before the floors are applied once (#785). Supersedes only [ADR-054](ADR-054-tool-tests-in-three-ci-shards.md)'s whole product job | Accepted | Operator, 2026-12-03 ("Approved - \"acceptance of ADR-055\""); work commissioned the same day ("Start the product job split") | 2026-12-03 |
| [056](ADR-056-memory-m5a-split-and-dependency-policy.md) | Memory M5a split and dependency policy: Plan 12.17 (M5a-1, Maven and Spring, #836) and an unnumbered M5a-2 (Gradle, uv, C1, #258); the C3 platform-baseline policy and the C4 read-only dependency tools are confirmed by the operator | Accepted-with-open-items: item 1 (the session export) is owed, tracked in #894; item 2 (the M5a-2 scheduling disposition) is closed by ADR-061 (Plan 12.18, #875); acceptance takes effect on the operator-approved merge | Operator (2026-12-04, Claude chat for Plan 12.17: "Two plans (Recommended)", and "Confirm (Recommended)" for C3 and for C4); drafted by Codex, reviewed by Fable 5.2 and Codex | 2026-12-04 |
| [057](ADR-057-acp-invalid-parameters.md) | ACP method input checks return `INVALID_PARAMS`, and Plan 11.7 v7 binds the changed first-prompt reply to exact trust inputs (#765) | Accepted for the offline scope. Live and merge authority stay separate | Operator (2026-12-05, Codex chat: “Adopt v7 and implement”); plan drafted by Codex and reviewed by Claude CLI | 2026-12-05 |
| [058](ADR-058-plan-chat-web-permission-matrix.md) | Plan/Chat WEB follows the current mode guard; the LLD matrix is corrected under #841 | Accepted for documentation correction; Codex and Claude content review complete; Claude review posted on #841; local commit, push and draft PR authorized | Operator (2026-12-07, Codex chat `01a24cc1-fead-7b01-a018-38f720db9913`: “Keep the runtime guard and correct the LLD”); drafted by Codex; Claude Opus 5.5 High CLI review (session `c3036e07-fb51-4001-aa7b-ec4ac6def75f`) accepted the decision and wording edits | 2026-12-07 |
| [059](ADR-059-m5a-gold-re-seal-as-a-recorded-plan-deviation.md) | The M5a qualification gold is retired unopened and re-sealed with the codec's form and vocabulary, as a recorded deviation from Plan 12.17 v2's sealing order (#836) | Accepted by the operator; content review complete (Fable 5.2, then Gemini Neon High standing in for Codex) | Operator (2026-12-10, Claude Code session `415aa65e-ae62-47a2-bdba-bad95a82d3b3`: “Re-seal (Recommended)” and “Recorded deviation (Recommended)”); drafted by Claude Opus 5.5 with Fable 5.2's recommendation | 2026-12-10 |
| [060](ADR-060-m5a-not-qualified-case-4-attributed-to-gold-convention.md) | M5a is not qualified; case 4's core differences are attributed to the gold's every-occurrence convention (real Maven agrees with the product), superseding the diagnosis's `fix_first`; requalification belongs to #869 (#836) | Accepted by the operator; content review complete (Fable 5.2, then Gemini Neon High standing in for Codex). Its outcome is Plan 12.17's; Plan 12.18 requalified M5a on 2026-12-24, 17 of 17 ([closure](../../reports/plan12-memory-m5a2/closure.json)) | Operator (2026-12-10, Claude Code session `415aa65e-ae62-47a2-bdba-bad95a82d3b3`: “Diagnose once (Recommended)”, “Fix from public corpus (Recommended)”, “One-bit check (Recommended)”; accepted: “Accept (Recommended)”); drafted by Claude Opus 5.5 with Fable 5.2's recommendation | 2026-12-10 |
| [061](ADR-061-memory-m5a-2-scope-and-requalification.md) | Memory M5a-2 scope and requalification: Plan 12.18 (#875) picks up M5a-2 now, before M5b, and folds in M5a's requalification (#869) and the M5a-1 follow-ups; closes ADR-056 open item 2 | Accepted-with-open-items: the operator settled item 1 (#870: nearest-wins, option C kept as #876) and item 3 (the estimate: 15–24 working days) on 2026-12-11; item 2 (the session export) is owed, tracked in #894; acceptance takes effect on the operator-approved merge | Operator (2026-12-11, Claude Code session `415aa65e-ae62-47a2-bdba-bad95a82d3b3`: “Yes, fold them in”; #870: “We go with A, but lets keep C as a option to explore later”; “Accept 15–24 days (Recommended)”); drafted by Codex, reviewed by Fable 5.2 and Codex | 2026-12-11 |
| [062](ADR-062-client-mcp-definition-rule-id-in-the-answer.md) | For a typed `ClientMcpConfigError`, `session/new` may name the fixed rule ID as `data.reason`; code -32602, the message and every other no-data answer stay (#881). Changes one answer that [ADR-057](ADR-057-acp-invalid-parameters.md) took from Plan 11.7 v7 | Accepted-with-open-items: item 1 (the session export) is owed. Accepts the requirement only; implementation and merge authority stay separate | Operator (2026-12-13, Claude Code orchestrator session: “Yes, draft ADR-062”); decision wording drafted by Claude | 2026-12-13 |
| [063](ADR-063-diagnostic-host-after-early-gateway-exit.md) | Applies ADR-036's diagnostic host to an ordinary auto-start launch whose own local Gateway exits before readiness and no compatible listener is available (#726) | Operator accepted the behavior. Technical review and delivery are tracked in #726 | Operator (2026-12-22 UTC, [shared approval](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/726#issuecomment-7959506199)); drafted by Codex | 2026-12-22 |
| [064](ADR-064-expired-dependency-audit-exceptions.md) | Expired dependency-audit exceptions give zero credit while the full audit continues ([#919](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/919)) | Operator decision accepted for Plan 12.20 | Operator, #917 delivery discussion. Exact wording in the record and the [approval receipt](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/919#issuecomment-7996417739) | 2026-12-23 |
| [065](ADR-065-independent-dependency-audit-and-static-results.md) | Requires independent dependency-audit and static results in the Guardrails aggregate and permits concurrent installation ([#918](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/918)). Amends the static-job boundary and aggregate dependencies in [ADR-052](ADR-052-parallel-ci-jobs-and-documentary-route.md) | Accepted for Plan 12.19 | Operator, #917 delivery discussion. Exact wording in the record and the [approval receipt](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/919#issuecomment-7996417739) | 2026-12-23 |
| [066](ADR-066-memory-m5b-scope-and-conditional-skip.md) | Memory M5b is Plan 12.21 ([#937](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/937)), implemented by Claude. A valid probe miss closes M5b after the probe and makes M7 next, once the operator has read the verdict. Answers [ADR-053](ADR-053-memory-slice-order-after-m6.md) open item 2 | Accepted-with-open-items: item 1 (the session export) is owed; item 2 (the probe disposition) is completed in [#937](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/937): the verdict was `INCONCLUSIVE`, and on 2026-12-25 the operator chose “Close, go to M7”; acceptance takes effect on the operator-approved merge | Operator (2026-12-25, Claude Code session `3f2df919-e57f-4889-ad66-7cab7ee33caf`: the selected option “Approve and file”, “Approve hash, 12.21, Claude implements, skip rule; file issue and docs PR, no merge”); drafted by Claude Opus 5.6, reviewed by the Codex CLI | 2026-12-25 |
| [067](ADR-067-memory-m7-first-plan-scope.md) | Memory M7's first plan is Plan 12.22 ([#940](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/940)), implemented by Claude. It leaves out the reranker the operator had confirmed, moves the Q&A answer keys to the start of the map plan, and stops at checkpoint 1 for the operator. Pack detail and size are measured now and shipped only by separate decision ([ADR-049](ADR-049-model-aware-context-budget-for-haiku-5-5.md)) | Accepted-with-open-items: item 1 (the session export) and item 2 (whether predictive context is its own plan) are owed; item 3 (the checkpoint 1 disposition) is answered for v1 by [ADR-068](ADR-068-memory-m7-search-successor-plan.md), which also replaces the approved plan with its v2, and for v2 by [ADR-069](ADR-069-added-one-line-entries-for-haiku-5-5.md); acceptance takes effect on the operator-approved merge | Operator (2026-12-25, Claude Code session `22052453-2e58-4a5b-af84-e76ccf4330e2`: “Yes, estimate them”, “Start with plan 1”, and the selected option “Approve and file”); drafted by Claude Opus 5.6, reviewed by the Codex CLI | 2026-12-25 |
| [068](ADR-068-memory-m7-search-successor-plan.md) | Plan 12.22 v2 ([#940](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/940)) replaces v1 after its screening found no qualifying change. It tests one candidate, today's search result plus up to 8,192 tokens of one-line entries, with v1's pass marks. The operator released the sealed questions separately; the candidate met every mark, peak memory in a later run on known questions, and stayed off until [ADR-069](ADR-069-added-one-line-entries-for-haiku-5-5.md) | Accepted-with-open-items: item 1 (the session export) is owed; item 2 (whether to turn the candidate on) is answered by [ADR-069](ADR-069-added-one-line-entries-for-haiku-5-5.md), yes for Haiku 5.5; acceptance takes effect on the operator-approved merge | Operator (2026-12-26, Claude Code session `22052453-2e58-4a5b-af84-e76ccf4330e2`: “Prepare it”, “Approve v2”, “Open them” and “Run it”); drafted by Claude Opus 5.6, reviewed by Fable 5.2 and the Codex CLI at checkpoint 1 | 2026-12-26 |
| [069](ADR-069-added-one-line-entries-for-haiku-5-5.md) | Haiku 5.5's context pack gains up to 8,192 tokens of one-line entries, the change [ADR-068](ADR-068-memory-m7-search-successor-plan.md) tested. The pack's cost target rises from USD 0.012288 to USD 0.017408; the 32,768-token ceiling and every other model stay as they were. Replaces [ADR-049](ADR-049-model-aware-context-budget-for-haiku-5-5.md)'s target, policy version and pinned hashes, and every launch approval must be renewed once (Plan 12.22 v2, [#940](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/940)) | Accepted-with-open-items: item 1 (the session export) is owed; acceptance takes effect on the operator-approved merge | Operator (2026-12-27, Claude Code session `22052453-2e58-4a5b-af84-e76ccf4330e2`: “Approve all three”); drafted by Claude Opus 5.6, reviewed by Fable 5.2 and the Codex CLI at checkpoint 2 | 2026-12-27 |
| [070](ADR-070-memory-m7-project-map-plan.md) | Memory M7's second plan is Plan 12.23 ([#959](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/959)), implemented by Claude: a project map held in memory that gives Chat cited answers and a free `/map` page. Checkpoint 1 requires both the free comparison and the Windows scale check to pass. Checkpoint 3 has a USD 8 cap. Turning the map on requires a checkpoint 3 pass and separate operator approval. Linking saved decisions needs nothing from [#491](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/491), which answers the check in [ADR-053](ADR-053-memory-slice-order-after-m6.md) and [ADR-067](ADR-067-memory-m7-first-plan-scope.md) decision 3 | Accepted-with-open-items: item 1 (the session export) and item 2 (the checkpoint dispositions, recorded in #959) are owed; checkpoint 1's timing missed one mark, and [ADR-073](ADR-073-memory-m7-second-timing-attempt.md) allows one second attempt, now under v5; acceptance takes effect on the operator-approved merge | Operator (2026-12-28, Claude Code session `22052453-2e58-4a5b-af84-e76ccf4330e2`: “Start planning”, “Draft it”, and the selected option “Approve and file”); drafted by Claude Opus 5.6, reviewed by the Codex CLI | 2026-12-28 |
| [071](ADR-071-java-token-package-paths.md) | A narrow Java token package path exception for workspace context, indexing and guarded file access, with eligibility reporting ([#943](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/943)) | Operator accepted the requirement. Delivery and review tracking are in #943 | Operator (2026-12-31, [shared decision](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/943#issuecomment-8246884623)); Codex drafted the mechanism | 2026-12-31 |
| [072](ADR-072-one-shot-launch-handles.md) | Uses a private stdin pipe and the pinned acpx runtime for one intended agent launch in the evidence runners ([#772](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/772)) | Operator accepted the boundary. Review and delivery are tracked in #772 | Operator (2026-12-31, [shared ruling](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/772#issuecomment-8256056502)); Codex drafted the mechanism | 2026-12-31 |
| [073](ADR-073-memory-m7-second-timing-attempt.md) | Plan 12.23 v5 ([#959](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/959)) replaces v4, the fourth text after v1 to v3, after the project map's Hadoop timing missed one mark: a change took up to 16.4 seconds, and 15 are allowed. The listing of admitted file names gets faster, with the same results. The first trial then showed every change within 10.52 seconds, but one lookup took 253.4 ms, and 250 are allowed, so automatic garbage collection is held back during a lookup. A first check of 30,000 lookups failed, with a collection inside two of them, so it now comes back about 220 ms after the last lookup instead of 50. One new check and two new trials at or below 12.0 seconds come first, and the marks and the sealed questions stay. If a new trial or the second timing misses, is invalid or does not finish, checkpoint 1 ends as evidence only. All of them passed, and the sealed questions were opened once on 2027-01-01: the map passed | Accepted-with-open-items: item 1 (the session export) is owed, and item 2 (whether checkpoint 2 starts) is the operator's; acceptance takes effect on the operator-approved merge | Operator (Claude Code session `22052453-2e58-4a5b-af84-e76ccf4330e2`; 2026-12-29: “Allow it”; 2026-12-30: “We need the fix but the computer would be busy during this time. A quiet period will not be possible until the end of the day”, “Approve version 4” and “Approve version 5”; 2027-01-01: “Open them”); drafted by Claude Opus 5.6, plan text agreed with the Codex CLI, v2 and a draft of v5 also with Fable 5.2 | 2027-01-01 |
| [074](ADR-074-pypi-publication-and-uv-index-inheritance.md) | PyPI project JSON has a 16 MiB cap with the existing three-second attempt deadline and retry rules. A verified uv member may reference a named index declared at the workspace root. | The operator accepted both decisions and deferred nested publication lookup. Review and delivery are tracked in [#878](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/878). | Operator ([shared decision](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/878#issuecomment-8304712636)); Codex drafted the mechanism | 2027-01-02 |
| [ACP launch-audit append and recovery](2026-12-05-acp-launch-audit-recovery.md) | Serializes complete audit events, permits proven current-attempt rollback, and reserves torn-tail recovery authority to the operator ([#849](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/849)) | Operator selected option A for implementation | Operator (decision); Codex (proposal); Claude (technical review) | 2026-12-05 |
| [Memory Store timed waits that expire before the request clock](2026-11-25-memory-store-timed-wait-classification.md) | Records when a full-budget wait reports `MEMORY_TIMEOUT` at the read lock, fsync recheck, capabilities reply, verification startup, and lease confirmation. Genuine early disconnects and deadline-less lock contention preserve their classifications. Clarifies ADR-042. | Accepted by the operator ([#614](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/614)) | Operator in the #325 remediation chat; mechanism by Codex | 2026-11-25 |
| [Ordering/lifecycle/signals and queue contract](2026-10-27-ordering-lifecycle-signals-queue-contract.md) | Progress admission, owned stop and later finite queues; supersedes only ADR-027 secondary chaining | Operator-approved mechanisms; checkpoint review pending; unpublished draft | Operator; Codex developer, actual Claude reviewer | 2026-10-27 |

**Package A delivery:** [local accepted implementation and evidence](../superpowers/reviews/2026-10-02-plan-12-2-package-a-delivery.md);
the Plan 12.2 issue (#237), to which the backlog row now points, records current publication/next gates. The frozen ADR-013 repair decision and
Plan 11.25 correction remain unchanged; the repair reached `main` with Package A through PR #276 (`c509fc8`, 2026-10-08).

**Evidence in the repository:** [industry practice and model catalog, 2026-09-30](2026-09-30-industry-context-cost-and-model-evidence.md).
It holds the survey of how eight coding agents handle context and spend, the OpenRouter catalog snapshot
of the tier models, and their sources.

**Related filed contract:** [Plan 12.2 design](../superpowers/specs/2026-10-01-plan-12-2-context-engine-design_v3.md) (v3), [implementation plan](../superpowers/plans/archive/2026-10-01-plan-12-2-context-engine-implementation_v4.md) (v4; archived with its earlier editions after Plan 12.2 closed on 2026-10-22), [Task 1 contracts](../superpowers/specs/2026-10-02-plan-12-2-task1-contracts_v3.md) (v3; the operator's 2026-10-02 acceptance belongs to the archived [first contracts](../superpowers/specs/archive/2026-10-02-plan-12-2-task1-contracts.md) and [v2 plan](../superpowers/plans/archive/2026-10-01-plan-12-2-context-engine-implementation_v2.md)) and [Plan 11.25 correction note](../superpowers/reviews/2026-10-01-plan-11-25-effect-instrumentation-correction.md). The predecessors are only partially completed/clarified, so ADR-001–012 remain current and unchanged; none moves to archive.

**Working papers outside the repository** (the operator's handoff folder,
`optimus-handoff\plan-12-discovery\`). They are kept for provenance only; the records above are
authoritative.

- `2026-09-30-claude-review-context-engine-direction.md`, `...-claude-reply-2-...` and
  `...-claude-reply-3-...`, with Codex's replies under `Documents\Codex\2026-09-30\...\outputs\`:
  rounds 1–3 of the Context Engine direction.
- `2026-09-30-claude-four-decisions-pros-cons.md`.
- `2026-09-30-claude-model-registry-and-cost-alerts-input.md`.

## Idle client-MCP policy, 2026-10-26

[ADR-027](ADR-027-idle-client-mcp-lifetime-contract.md) records #427: retained in-memory ACP continuity, standalone idle limit and fresh atomic permission renewal. The linked receipt preserves the direct operator role assignment and review qualifications.
