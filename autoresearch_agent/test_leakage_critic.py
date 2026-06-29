"""Data-leakage critic tests — static detector + vetting + orchestrator wiring.

Run from the autoresearch_agent/ directory:

    python3 test_leakage_critic.py

Exits 0 on success, non-zero on assertion failure. No external test deps — the
integration tests patch `ara.llm.query_llm` and `ara.sandbox.run_in_sandbox`
directly (callers reach them via module attribute access).
"""
import asyncio
import os
import sys
import tempfile

# Throwaway workdir so checkpoint/population files don't land in the source tree.
TMPDIR = tempfile.mkdtemp(prefix="leakage_critic_")
os.chdir(TMPDIR)
with open("program.md", "w") as f:
    f.write("Regression task: minimise val_loss.")
with open("train.py", "w") as f:
    f.write("print('val_loss 1.0')\n")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ara import config, llm, sandbox  # noqa: E402
from ara.critic import detect_data_leakage, vet_candidates  # noqa: E402
from ara.orchestrator import director_one_cycle  # noqa: E402
from ara.population import Population, PopulationMember  # noqa: E402
from ara.sandbox import CandidateResult  # noqa: E402


def _assert(cond, msg):
    if not cond:
        print(f"[FAIL] {msg}")
        sys.exit(1)


def _rules(code):
    return {f.rule for f in detect_data_leakage(code)}


# --- static detector cases -------------------------------------------------

CLEAN = """
import pandas as pd
from sklearn.model_selection import train_test_split
from sklearn.preprocessing import StandardScaler
from sklearn.linear_model import Ridge
df = pd.read_csv('dataset.csv')
X, y = df.drop(columns='target'), df['target']
X_train, X_val, y_train, y_val = train_test_split(X, y, test_size=0.2, random_state=0)
scaler = StandardScaler().fit(X_train)
m = Ridge().fit(scaler.transform(X_train), y_train)
pred = m.predict(scaler.transform(X_val))
print('val_loss', ((pred - y_val) ** 2).mean())
"""

FIT_ON_HOLDOUT = """
from sklearn.preprocessing import StandardScaler
from sklearn.model_selection import train_test_split
X_train, X_test, y_train, y_test = train_test_split(X, y)
scaler = StandardScaler()
scaler.fit(X_test)
print('val_loss 0.1')
"""

FIT_BEFORE_SPLIT = """
from sklearn.preprocessing import StandardScaler
from sklearn.model_selection import train_test_split
X_scaled = StandardScaler().fit_transform(X)
X_train, X_val, y_train, y_val = train_test_split(X_scaled, y)
print('val_loss 0.1')
"""

STAT_BEFORE_SPLIT = """
import pandas as pd
from sklearn.model_selection import train_test_split
df = pd.read_csv('d.csv')
df = df.fillna(df.mean())
X_train, X_val = train_test_split(df)
print('val_loss 0.1')
"""

NOT_LEAKAGE_VALUE = """
from sklearn.linear_model import Ridge
from sklearn.model_selection import train_test_split
X_train, X_val, y_train, y_val = train_test_split(X, y)
values = X_train.values
m = Ridge().fit(X_train, y_train)
print('val_loss 0.1')
"""


def test_static_detector():
    print("\n=== Test 1: static leakage detector ===")
    _assert(_rules(CLEAN) == set(), f"clean code should have no findings, got {_rules(CLEAN)}")
    _assert("fit_on_holdout" in _rules(FIT_ON_HOLDOUT),
            f"fit-on-test not detected: {_rules(FIT_ON_HOLDOUT)}")
    _assert("fit_before_split" in _rules(FIT_BEFORE_SPLIT),
            f"fit-before-split not detected: {_rules(FIT_BEFORE_SPLIT)}")
    _assert("stat_before_split" in _rules(STAT_BEFORE_SPLIT),
            f"stat-before-split not detected: {_rules(STAT_BEFORE_SPLIT)}")
    # ".values" attribute and "value"-like names must not trip the test regex.
    _assert(_rules(NOT_LEAKAGE_VALUE) == set(),
            f"false positive on correct code: {_rules(NOT_LEAKAGE_VALUE)}")
    _assert(detect_data_leakage("def (") == [],
            "unparseable code should return [] (let the sandbox surface it)")
    print("[PASS] clean=ok, 3 leakage classes detected, no false positives")


# --- vetting: repair-or-drop ----------------------------------------------

def test_vet_repair_then_drop():
    print("\n=== Test 2: vet_candidates repairs once, else drops ===")

    def fake_query(messages, stream=True, temp=0.3, quiet=False):
        # The leakage-repair prompt asks for corrected code; return clean code.
        return "```python\nfrom sklearn.preprocessing import StandardScaler\n```"

    llm.query_llm = fake_query
    original = config.LEAKAGE_CRITIC_REPAIR

    # One clean, one leaky-but-repairable candidate -> both survive.
    config.LEAKAGE_CRITIC_REPAIR = True
    survivors = asyncio.run(vet_candidates([CLEAN, FIT_ON_HOLDOUT], "task"))
    _assert(len(survivors) == 2, f"clean + repaired should survive, got {len(survivors)}")
    _assert(all(not detect_data_leakage(c) for c in survivors),
            "every survivor must be leakage-free")

    # Repair disabled -> the leaky candidate is dropped, only the clean one stays.
    config.LEAKAGE_CRITIC_REPAIR = False
    survivors = asyncio.run(vet_candidates([CLEAN, FIT_ON_HOLDOUT], "task"))
    config.LEAKAGE_CRITIC_REPAIR = original
    _assert(survivors == [CLEAN], f"leaky candidate should be dropped, got {survivors}")
    print("[PASS] repairable candidate recovered; unrepaired leaky candidate dropped")


def test_vet_unrepairable_dropped():
    print("\n=== Test 3: a candidate that stays leaky after repair is dropped ===")

    def stubborn_query(messages, stream=True, temp=0.3, quiet=False):
        return "```python\n" + FIT_ON_HOLDOUT + "\n```"  # repair still leaks

    llm.query_llm = stubborn_query
    original = config.LEAKAGE_CRITIC_REPAIR
    config.LEAKAGE_CRITIC_REPAIR = True
    survivors = asyncio.run(vet_candidates([FIT_ON_HOLDOUT], "task"))
    config.LEAKAGE_CRITIC_REPAIR = original
    _assert(survivors == [], f"unrepairable leaky candidate must be dropped, got {survivors}")
    print("[PASS] residual leakage after repair -> dropped")


# --- orchestrator integration ---------------------------------------------

def _fresh_population():
    pop = Population()
    pop.members.append(PopulationMember(code="print('val_loss 1.0')", loss=1.0, cycle=0))
    return pop


def fake_run_in_sandbox(code, workdir):
    import re
    m = re.search(r"val_loss ([0-9.]+)", code)
    return CandidateResult(loss=float(m.group(1)) if m else 0.5,
                           output="ok\n", code=code)


def test_orchestrator_blocks_leaky_champion():
    print("\n=== Test 4: leaky candidate can't become champion via director_one_cycle ===")
    # CodeGen emits a leaky script claiming a great loss; repair returns honest code.
    leaky = FIT_ON_HOLDOUT.replace("val_loss 0.1", "val_loss 0.01")
    honest = "print('val_loss 0.5')"

    def routed_query(messages, stream=True, temp=0.3, quiet=False):
        sys_text = " ".join(
            b.get("text", "") for m in messages if m["role"] == "system"
            for b in (m["content"] if isinstance(m["content"], list) else [{"text": m["content"]}])
        )
        user_text = " ".join(
            b.get("text", "") for m in messages if m["role"] == "user"
            for b in (m["content"] if isinstance(m["content"], list) else [{"text": m["content"]}])
        )
        if "code analysis" in sys_text.lower():
            return "1. weakness A"
        if "data leakage" in user_text.lower():  # leakage-repair prompt
            return f"```python\n{honest}\n```"
        return f"```python\n{leaky}\n```"  # every CodeGen emits the leaky script

    llm.query_llm = routed_query
    sandbox.run_in_sandbox = fake_run_in_sandbox

    new_loss, _, _ = asyncio.run(director_one_cycle(
        iteration=1, max_iterations=3, population=_fresh_population(),
        best_loss=1.0, baseline_code="print('val_loss 1.0')",
        started_at="2026-01-01T00:00:00Z", experiment_log=[], history_prefix="",
        program_instructions="task",
    ))
    # The leaky 0.01 must never be crowned; the honest repaired 0.5 wins instead.
    _assert(abs(new_loss - 0.5) < 1e-9,
            f"champion should be the honest repaired loss 0.5, got {new_loss}")
    print(f"[PASS] leaky 0.01 rejected; champion = honest {new_loss}")


if __name__ == "__main__":
    print(f"[critic] cwd={os.getcwd()}")
    test_static_detector()
    test_vet_repair_then_drop()
    test_vet_unrepairable_dropped()
    test_orchestrator_blocks_leaky_champion()
    print("\n[ALL PASSED]")
