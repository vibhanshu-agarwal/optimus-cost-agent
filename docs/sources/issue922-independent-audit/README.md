# #922 independent dependency audit sources

The paired HLD v2.28 and Test Strategy v1.13 reflect the required dependency audit and static results in Guardrails at main `be7f7c3`. [Issue #922](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/922) owns approvals and delivery. The [#831 bundle](../issue831-ci-job-split/) remains the source of the v2.27 and v1.12 predecessors.

## Edition scope

- Test Strategy §8A describes independent audit and static results, locked scans and exception expiry, both CI routes and the required aggregate. The Test Strategy cover and §16.3 identify the source of the reported evidence. §16.2 clarifies that its historical measurements refer to Test Strategy v1.12; the measurements and qualifications are carried unchanged.
- HLD §12 summarizes the required CI checks. The governing references in §§12–13 point to Test Strategy v1.13. Its cover documents the paired update.
- The prior PDFs are preserved byte for byte. [Issue #733](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/733#issuecomment-7417457502) owns the LLD §11A Test Strategy pointer and Guardrails v1.5 §6.2 wording.

## Reproduce and validate

Use Python 3.14.4 with ReportLab 5.0.0, pypdf 6.10.2 and the Windows Arial fonts, separate from the locked project environment. Run from the repository root with new output directories.

```bash
python -X utf8 -I docs/sources/issue922-independent-audit/tools/derive_sources.py . <derived-dir>
python -X utf8 -I docs/sources/issue922-independent-audit/tools/build_successors.py . <output-dir>
python -X utf8 -I docs/sources/capability-evidence-correction/tools/validate_corrections.py . <output-dir>
python -X utf8 -I docs/sources/issue922-independent-audit/tools/validate_receipt.py <output-dir>/document-validation.json
```

The derivation pins the #831 source bytes, requires each old target to occur exactly once and checks the result against the filed sources. The build reproduces the #831 PDFs and their page maps, checks the predecessor bytes, uses the same filed renderer and compares every carried page body. The filed validator's process exit alone is insufficient. The receipt check requires overall PASS, one PASS row for each document and an empty failures list.

The raw manifests, validation JSON and Poppler renders belong in ignored evidence storage. [The validation record](validation-record.md) lists the public source and PDF digests, page ranges and verification results. The repository binding tests use the project lock and need no PDF libraries.
