# Scenario tests and CI revamp: change record

Date: 2026-12-28 · Branch: `mira-sales`

```
CHANGE               35 capability scenarios replace the 13 property-specific ones, with tool, database and WhatsApp checks.
WHERE                backend/eval/{scenarios,suite.yaml,checks.py,run_suite.py,fake_whatsapp.py,seed.py}: added or rewritten
                     backend/eval/manifest.yaml, eval/scenarios (old), tests/test_eval_sales_scenarios.py: removed
                     backend/scripts/{run_eval_bot,eval_baseline}.py: fake WhatsApp, {date:+N} rendering
                     backend/tests/test_eval_suite.py, .github/workflows/eval.yml: added or rewritten
NOT DONE ON PURPOSE  Scenarios for unbuilt features are listed in the feature queue. No product code changed. No outbound scenarios (not in this build).
WHY THIS WAY         Owner's plan of 2026-12-28: test capabilities, run smoke or full, full nightly, five repeats weekly.
PROOF                unit tests of the suite pass. First run: 14 passed, 12 failed on agent behaviour (marked known_failing),
                     9 not verified: 6 refused by Groq ("spend alert threshold was met"), 3 whose scenario was corrected afterwards.
WATCH                Nightly and weekly start only once eval.yml is on main. CI needs the GROQ_API_KEY secret.
```
