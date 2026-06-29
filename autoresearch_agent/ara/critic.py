"""Data-Leakage Critic — vets generated candidates before evaluation (Phase 10+).

What this module does
---------------------
Sits between the CodeGen agents and the EvalWorker/SelfHealer in the per-cycle
flow. Every freshly generated candidate script is audited for *data leakage* —
information from the validation/test split bleeding into training — so a leaked,
artificially low ``val_loss`` can never become the champion:
  - ``detect_data_leakage``  — deterministic AST/regex scan for the high-signal
    leakage classes (fit on the holdout split; preprocessing fit BEFORE the
    train/test split; full-data statistic imputation before the split).
  - ``critic_agent``         — per-candidate verdict (static scan + opt-in LLM
    reasoning pass for subtle cases the static scan can't see).
  - ``vet_candidates``       — repair-or-drop loop: a flagged candidate gets ONE
    leakage-specific LLM repair attempt, is re-scanned, and is kept only if it
    comes back clean — otherwise it is dropped before it can be evaluated.

Why it exists
-------------
The whole loop optimises ``val_loss``. If a candidate leaks, that number is a
mirage: it looks like a breakthrough but fails on real out-of-sample data. The
critic enforces the invariant that everything reaching evaluation is, as far as
we can statically prove, leakage-free.

How it fits the architecture
----------------------------
Lives at the ``agents`` layer: depends on ``config`` (flags via attribute
access), ``llm`` (``query_llm`` via attribute access — the canonical patch
point), ``parsing`` (``extract_code_block``) and ``prompts``
(``LEAKAGE_CRITIC_SYSTEM_PROMPT``, ``SYSTEM_PROMPT``). Driven by
``orchestrator.director_one_cycle``, which calls ``vet_candidates`` on the
CodeGen output before dispatching EvalWorkers.
"""

import ast
import asyncio
import re
from dataclasses import dataclass, field
from typing import List, Optional, Set

from ara import config, llm
from ara.parsing import extract_code_block
from ara.prompts import LEAKAGE_CRITIC_SYSTEM_PROMPT, SYSTEM_PROMPT

# Variable-name heuristics. Match a whole token (bounded by start/underscore and
# end/underscore/digit) so "interval"/"value"/"evaluate" are NOT mistaken for
# validation/test data, while "X_test", "y_val", "X_validation" are.
_TEST_RE = re.compile(r"(^|_)(test|val|valid|validation|holdout|oos|eval)(\d*)($|_)", re.I)
_TRAIN_RE = re.compile(r"(^|_)(train|training)(\d*)($|_)", re.I)

# Methods that learn parameters from their argument — the leakage surface.
_FIT_METHODS = {"fit", "fit_transform", "fit_predict", "fit_resample"}
# Statistic methods that, computed over the full frame before a split, leak.
_STAT_METHODS = {"mean", "median", "std", "var", "quantile", "mode", "min", "max"}


@dataclass
class LeakageFinding:
    """One detected leakage problem: which rule fired, where, and a fix hint."""
    rule: str
    line: int
    message: str


@dataclass
class CriticVerdict:
    """Outcome of auditing one candidate. ``clean`` gates whether it may run."""
    clean: bool
    findings: List[LeakageFinding] = field(default_factory=list)
    source: str = "static"  # "static" | "llm"


def _looks_like_test(name: str) -> bool:
    return bool(_TEST_RE.search(name))


def _looks_like_train(name: str) -> bool:
    return bool(_TRAIN_RE.search(name))


def _identifier_names(node: ast.AST) -> Set[str]:
    """Every identifier token appearing inside an expression node.

    Covers ``Name`` ids and ``Attribute`` attrs so ``X_test``, ``data.X_val`` and
    ``X[test_idx]`` all surface their telling tokens.
    """
    names: Set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            names.add(n.id)
        elif isinstance(n, ast.Attribute):
            names.add(n.attr)
    return names


def _call_func_name(call: ast.Call) -> str:
    """The bare function/method name of a call (``foo`` / ``obj.foo`` → ``foo``)."""
    f = call.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return ""


def _contains_stat_call(node: ast.AST) -> bool:
    """True if the subtree computes a frame-wide statistic (``df.mean()`` …)."""
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and _call_func_name(n) in _STAT_METHODS:
            return True
    return False


def detect_data_leakage(code: str) -> List[LeakageFinding]:
    """Statically scan ``code`` for data leakage; return the findings (possibly []).

    Deterministic and dependency-free. Unparseable code returns ``[]`` — the
    sandbox will surface the SyntaxError on its own, and the SelfHealer owns
    crashes. The three rules target the most common, highest-confidence leakage
    forms; subtler cases (e.g. scaling outside cross-validation) are left to the
    opt-in LLM critic.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    split_lines = [n.lineno for n in ast.walk(tree)
                   if isinstance(n, ast.Call) and _call_func_name(n) == "train_test_split"]
    first_split: Optional[int] = min(split_lines) if split_lines else None

    findings: List[LeakageFinding] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        method = node.func.attr

        # Rule 1 — fit/fit_transform on the validation/test split itself.
        if method in _FIT_METHODS:
            for arg in node.args:
                names = _identifier_names(arg)
                leaky = sorted(n for n in names if _looks_like_test(n))
                if leaky and not any(_looks_like_train(n) for n in names):
                    findings.append(LeakageFinding(
                        rule="fit_on_holdout", line=node.lineno,
                        message=(f".{method}(...) is called on validation/test data "
                                 f"({', '.join(leaky)}); estimators and transformers "
                                 "must be fit on the training split only — use "
                                 ".transform() on the holdout.")))
                    break

        # Rule 2 — preprocessing fit on full data BEFORE the train/test split.
        if (method in ("fit", "fit_transform") and first_split is not None
                and node.lineno < first_split and node.args):
            arg0 = _identifier_names(node.args[0])
            if arg0 and not any(_looks_like_train(n) or _looks_like_test(n) for n in arg0):
                findings.append(LeakageFinding(
                    rule="fit_before_split", line=node.lineno,
                    message=(f".{method}(...) at line {node.lineno} fits on full data "
                             f"before train_test_split (line {first_split}); fit "
                             "transformers AFTER splitting, on the training split only.")))

        # Rule 3 — imputation/normalisation statistic over full data before split.
        if (method == "fillna" and first_split is not None
                and node.lineno < first_split and node.args
                and _contains_stat_call(node.args[0])):
            findings.append(LeakageFinding(
                rule="stat_before_split", line=node.lineno,
                message=(f"fillna(...) at line {node.lineno} uses a statistic computed "
                         f"over the full dataset before train_test_split (line "
                         f"{first_split}); compute imputation values from train only.")))

    return findings


def _parse_llm_verdict(text: str) -> List[LeakageFinding]:
    """Parse the LLM critic reply into findings ([] == clean / unparseable)."""
    m = re.search(r"VERDICT:\s*(CLEAN|LEAK)", text, re.IGNORECASE)
    if not m or m.group(1).upper() == "CLEAN":
        # No verdict line → don't block on critic confusion; treat as clean.
        return []
    reasons = [ln.strip(" \t-*•") for ln in text.splitlines()
               if ln.strip().startswith(("-", "*", "•"))]
    reasons = [r for r in reasons if r]
    if not reasons:
        reasons = ["LLM critic flagged data leakage."]
    return [LeakageFinding(rule="llm", line=0, message=r) for r in reasons]


async def _llm_critic(code: str, program_instructions: str, agent_id) -> List[LeakageFinding]:
    """Opt-in LLM reasoning pass for leakage the static scan can't see."""
    messages = [
        {"role": "system", "content": LEAKAGE_CRITIC_SYSTEM_PROMPT},
        {"role": "user", "content": (
            f"Task context:\n{program_instructions}\n\n"
            f"Script to audit:\n```python\n{code}\n```"
        )},
    ]
    try:
        response = await asyncio.to_thread(llm.query_llm, messages, True, 0.0, True)
    except Exception as e:
        print(f"[!] Critic {agent_id}: LLM pass failed ({e}) — trusting static scan.")
        return []
    return _parse_llm_verdict(response)


async def critic_agent(code: str, program_instructions: str, agent_id) -> CriticVerdict:
    """Audit one candidate: deterministic static scan first, then opt-in LLM pass."""
    findings = detect_data_leakage(code)
    if findings:
        for f in findings:
            print(f"[-] Critic {agent_id}: leakage [{f.rule}] line {f.line}: {f.message}")
        return CriticVerdict(clean=False, findings=findings, source="static")

    if config.LEAKAGE_CRITIC_USE_LLM:
        llm_findings = await _llm_critic(code, program_instructions, agent_id)
        if llm_findings:
            for f in llm_findings:
                print(f"[-] Critic {agent_id}: leakage [llm]: {f.message}")
            return CriticVerdict(clean=False, findings=llm_findings, source="llm")

    print(f"[+] Critic {agent_id}: no data leakage detected.")
    return CriticVerdict(clean=True)


async def _leakage_repair(code: str, findings: List[LeakageFinding], agent_id) -> Optional[str]:
    """One leakage-specific LLM repair attempt. Returns repaired code or None."""
    finding_list = "\n".join(f"- {f.message}" for f in findings)
    repair_messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": (
            "The following script has DATA LEAKAGE. Rewrite it so the "
            "validation/test split is never seen during fitting: split first, then "
            "fit every scaler/encoder/imputer/feature-selector/model on the TRAINING "
            "split only and apply .transform() to the holdout. Keep the algorithm and "
            "the final val_loss print unchanged.\n\n"
            f"=== LEAKAGE FOUND ===\n{finding_list}\n\n"
            f"=== CODE ===\n```python\n{code}\n```\n\n"
            "Return the complete, corrected Python script in a ```python block."
        )},
    ]
    print(f"[*] Critic {agent_id}: requesting leakage repair…")
    try:
        response = await asyncio.to_thread(llm.query_llm, repair_messages, True, 0.2, True)
    except Exception as e:
        print(f"[-] Critic {agent_id}: repair call failed ({e}).")
        return None
    return extract_code_block(response)


async def _repair_and_recheck(agent_id, code: str,
                              findings: List[LeakageFinding]) -> Optional[str]:
    """Repair a leaky candidate once and re-scan; keep only if now clean."""
    repaired = await _leakage_repair(code, findings, agent_id)
    if not repaired:
        print(f"[-] Critic {agent_id}: no repaired code — dropping candidate.")
        return None
    residual = detect_data_leakage(repaired)
    if residual:
        print(f"[-] Critic {agent_id}: leakage persists after repair — dropping candidate.")
        return None
    print(f"[+] Critic {agent_id}: candidate repaired and now leakage-free.")
    return repaired


async def vet_candidates(candidates: List[str], program_instructions: str) -> List[str]:
    """Return the leakage-free subset of ``candidates`` (repair-or-drop).

    Audits all candidates in parallel. Clean ones pass through unchanged; flagged
    ones get one parallel repair attempt (when ``LEAKAGE_CRITIC_REPAIR`` is on)
    and are kept only if they come back clean. Order is not significant — the
    Director ranks the survivors purely by evaluated loss.
    """
    verdicts = await asyncio.gather(*[
        critic_agent(code, program_instructions, i + 1)
        for i, code in enumerate(candidates)
    ])

    clean: List[str] = []
    repair_jobs = []  # (agent_id, code, findings)
    for i, (code, verdict) in enumerate(zip(candidates, verdicts)):
        if verdict.clean:
            clean.append(code)
        elif config.LEAKAGE_CRITIC_REPAIR:
            repair_jobs.append((i + 1, code, verdict.findings))
        else:
            print(f"[-] Critic {i + 1}: candidate dropped (data leakage, repair disabled).")

    if repair_jobs:
        repaired = await asyncio.gather(*[
            _repair_and_recheck(aid, code, findings)
            for aid, code, findings in repair_jobs
        ])
        clean.extend(c for c in repaired if c)

    return clean
