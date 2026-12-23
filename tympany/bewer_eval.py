"""Evaluate (reference, generated) pairs with the ``bewer`` library directly.

This replaces shelling out to the Corti Canal CLI and scraping its HTML. We call
bewer in-process and serialise a small, stable JSON *envelope* that the rest of
Tympany consumes (see ``tympany.parser.from_bewer``):

    {
      "metrics":  {"wer": "12.50%", "cer": "3.64%", "mtr": "50.00%"|None,
                   "per": "9.09%"|None, "mer": ..., "wip": ..., "wil": ...,
                   "ir": ...},
      "settings": {"normalization": true, "medical_terms": true, "key_terms": [...]},
      "examples": [
        {"example": 1, "ref": "...", "hyp": "...", "ops": [<bewer Op.to_dict()>, ...],
         # token-index [start, stop) slices of located key terms (when terms given)
         "ref_key_terms": [[2, 4], ...], "hyp_key_terms": [[2, 4], ...]}
      ]
    }

The ``ops`` are bewer alignment operations (MATCH / SUBSTITUTE / DELETE /
INSERT), which map cleanly onto Tympany's DiffGroup model — far more reliable
than parsing Canal's colour-coded HTML.

bewer is an early-stage (alpha) dependency; pin it in pyproject and treat its API
as liable to change.
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import Optional, Sequence


class BewerError(RuntimeError):
    """Raised when bewer evaluation fails."""


def _pct(value: Optional[float]) -> Optional[str]:
    """Format a 0–1 metric value as a percentage string, e.g. 0.25 -> '25.00%'."""
    if value is None:
        return None
    try:
        return f"{float(value) * 100:.2f}%"
    except (TypeError, ValueError):
        return None


def run_bewer(
    rows: Sequence[tuple[str, str]],
    *,
    normalization: bool = True,
    medical_terms: Optional[Sequence[str]] = None,
) -> dict:
    """Evaluate (ref, gen) ``rows`` with bewer and return the JSON envelope.

    ``medical_terms`` enables the key-term-found (MTR) metric. ``normalization``
    is recorded in settings; with Bewer 0.2+ the metrics compare under the
    config's default normalizer, or with ``normalizer="none"`` (standardized,
    unnormalized tokens) when normalization is disabled.
    """
    try:
        from bewer import Dataset, Vocabulary, get_config, set_pipeline
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise BewerError("The 'bewer' package is not installed.") from exc

    # Vocabularies attach to the dataset's config (Bewer 0.2+); registered
    # configs are frozen, so extend a clone of the base config.
    config = get_config("base").clone()
    if medical_terms:
        vocab = Vocabulary(name="medical")
        vocab.add_terms(list(medical_terms))
        config.add_vocabulary(vocab)

    ds = Dataset(config=config)
    for ref, gen in rows:
        ds.add(ref=ref, hyp=gen)

    metric_kwargs: dict = {} if normalization else {"normalizer": "none"}

    try:
        align = ds.metrics.get("error_align")(**metric_kwargs)
        wer = ds.metrics.get("wer")(**metric_kwargs).value
        cer = ds.metrics.get("cer")(**metric_kwargs).value
    except Exception as exc:
        raise BewerError(f"bewer evaluation failed: {exc}") from exc

    mtr: Optional[float] = None
    if medical_terms:
        try:
            mtr = ds.metrics.get("key_term_recall")(vocab="medical", **metric_kwargs).value
        except Exception:
            mtr = None  # alpha API; degrade gracefully rather than fail the run

    # Collect per-example alignment ops. Bewer 0.2+ metrics are iterable; each
    # example-level metric exposes ``alignment``.
    per_example_ops: list[list[dict]] = []
    for em in align:
        per_example_ops.append([op.to_dict() for op in em.alignment])

    # Native Bewer 0.2+ metrics surfaced alongside WER/CER; each degrades
    # gracefully (displayed as "—") rather than failing the run.
    native: dict[str, Optional[float]] = {}
    for registry_name, key in (
        ("punctuation_error_rate", "per"),
        ("mer", "mer"),
        ("wip", "wip"),
        ("wil", "wil"),
        ("insertion_rate", "ir"),
    ):
        try:
            native[key] = ds.metrics.get(registry_name)(**metric_kwargs).value
        except Exception:
            native[key] = None

    # Locate key-term spans in the same token space the alignment ops were
    # produced in, when a term list was supplied.
    matcher = None
    if medical_terms:
        try:
            matcher = vocab.build_matcher(ds)
        except Exception:
            matcher = None

    examples = []
    for i, (ref, gen) in enumerate(rows):
        ops = per_example_ops[i] if i < len(per_example_ops) else []
        entry = {"example": i + 1, "ref": ref, "hyp": gen, "ops": ops}
        if matcher is not None:
            try:
                ex = ds.examples[i]
                with set_pipeline(**metric_kwargs) if metric_kwargs else nullcontext():
                    entry["ref_key_terms"] = [
                        [m.start, m.stop] for m in matcher.find_matches(ex.ref)
                    ]
                    entry["hyp_key_terms"] = [
                        [m.start, m.stop] for m in matcher.find_matches(ex.hyp)
                    ]
            except Exception:
                pass
        examples.append(entry)

    return {
        "metrics": {
            "wer": _pct(wer),
            "cer": _pct(cer),
            "mtr": _pct(mtr),
            "per": _pct(native["per"]),
            "mer": _pct(native["mer"]),
            "wip": _pct(native["wip"]),
            "wil": _pct(native["wil"]),
            "ir": _pct(native["ir"]),
        },
        "settings": {
            "normalization": bool(normalization),
            "medical_terms": bool(medical_terms),
            # The actual term list, so reports can highlight matched terms inline.
            "key_terms": list(medical_terms) if medical_terms else [],
        },
        "examples": examples,
    }


# ---------------------------------------------------------------------------
# Re-run reconstruction (alignment-engine independent)
#
# To measure the impact of excluded errors we rebuild, per example, the full
# reference text and a *corrected* generated text where every excluded diff is
# rewritten back to the reference. Those (ref, corrected_gen) rows are then
# re-evaluated with bewer. This works off the stored per-example token streams
# and edits, so it is independent of how the original report was produced.
# ---------------------------------------------------------------------------

def _split(text: str) -> list[str]:
    return text.split() if text else []


def reconstruct_example(
    ref_tokens: list[dict], pred_tokens: list[dict], edits: list[dict]
) -> tuple[str, str]:
    """Rebuild (reference_text, corrected_generated_text) for one example.

    Matched tokens pass through; for each contiguous diff group, excluded edits
    are rewritten to the reference and kept edits keep the generated tokens.
    """
    ref_text = " ".join(t["text"] for t in ref_tokens)
    out: list[str] = []
    i = j = 0
    nr, npred = len(ref_tokens), len(pred_tokens)
    eidx = 0

    while i < nr or j < npred:
        if (
            i < nr and j < npred
            and ref_tokens[i]["cls"] == "ok"
            and pred_tokens[j]["cls"] == "ok"
        ):
            out.append(pred_tokens[j]["text"])
            i += 1
            j += 1
            continue

        ref_chunk: list[str] = []
        while i < nr and ref_tokens[i]["cls"] != "ok":
            ref_chunk.append(ref_tokens[i]["text"])
            i += 1
        pred_chunk: list[str] = []
        while j < npred and pred_tokens[j]["cls"] != "ok":
            pred_chunk.append(pred_tokens[j]["text"])
            j += 1

        used_ref = used_pred = 0
        group_edits: list[dict] = []
        while eidx < len(edits) and (
            used_ref < len(ref_chunk) or used_pred < len(pred_chunk)
        ):
            edit = edits[eidx]
            eidx += 1
            group_edits.append(edit)
            used_ref += len(_split(edit.get("ref", "")))
            used_pred += len(_split(edit.get("gen", "")))

        if group_edits:
            for edit in group_edits:
                if edit.get("excluded"):
                    out.extend(_split(edit.get("ref", "")))
                else:
                    out.extend(_split(edit.get("gen", "")))
        else:
            out.extend(pred_chunk)

    return ref_text, " ".join(out)


def build_rows(samples: list[dict], edits: list[dict]) -> list[tuple[str, str]]:
    """Reconstruct (ref, corrected_gen) for every example in the analysis."""
    edits_by_example: dict[str, list[dict]] = {}
    for edit in edits:
        edits_by_example.setdefault(str(edit.get("example", "")), []).append(edit)

    rows: list[tuple[str, str]] = []
    for sample in samples:
        example = str(sample.get("example", ""))
        ref, gen = reconstruct_example(
            sample.get("ref_tokens", []),
            sample.get("pred_tokens", []),
            edits_by_example.get(example, []),
        )
        rows.append((ref, gen))
    return rows
