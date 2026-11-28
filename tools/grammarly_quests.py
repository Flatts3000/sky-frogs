"""Round-trip quest descriptions through the Grammarly Humanizer.

  extract  -> writes chunk .txt files (plain prose, color codes stripped) + a map JSON
  apply    -> reads Grammarly rewriteCard captures (one JSON per chunk), applies them
              in reverse offset order, re-inserts the &-color spans, writes the lang file

Only quest_desc lines are sent: titles and subtitles are single lines (global rule 20
exempts one-sentence text, and the subtitle is the pack's sanctioned wink slot).

Safety rules in apply (each rejection is logged with its reason):
  - a card whose range crosses a paragraph boundary is rejected
  - a card that overlaps a color span and does not keep that span's text verbatim is rejected
  - cards that overlap each other abort the chunk (the capture is not trustworthy)
  - the offset basis length must equal the capture's textLength, or the chunk aborts
Post-passes: curly quotes -> straight; em/en dashes are listed for a ruling, not swapped.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

LANG = Path("pack/config/ftbquests/quests/lang/en_us.snbt")
CODE = re.compile(r"&[0-9a-fk-or]")
SPAN = re.compile(r"&([0-9a-fk-o])(.*?)&r")
DESC_BLOCK = re.compile(r'^(\tquest\.[0-9A-F]+\.quest_desc): \[(.*?)\]$', re.M | re.S)
STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')


def find_lines(text: str):
    """Yield (start, end, value) for every non-blank, non-image quest_desc string."""
    for m in DESC_BLOCK.finditer(text):
        for s in STRING.finditer(text, m.start(2), m.end(2)):
            v = s.group(1)
            if not v.strip() or v.startswith("{"):
                continue
            yield s.start(1), s.end(1), v


def strip_spans(v: str):
    """Plain text plus [(code, plain_start, plain_end)] for each &X...&r span."""
    out, spans, pos = [], [], 0
    for m in SPAN.finditer(v):
        out.append(v[pos:m.start()])
        start = sum(map(len, out))
        out.append(m.group(2))
        spans.append((m.group(1), start, start + len(m.group(2))))
        pos = m.end()
    out.append(v[pos:])
    plain = CODE.sub("", "".join(out))  # any stray unpaired code
    return plain, spans


def basis(paras):
    return "\n\n".join(paras) + "\n"


def cmd_extract(a):
    text = LANG.read_text(encoding="utf-8")
    items = []
    for start, end, v in find_lines(text):
        plain, spans = strip_spans(v.replace('\\"', '"'))
        items.append({"start": start, "end": end, "orig": v, "plain": plain, "spans": spans})
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    chunks, cur, words = [], [], 0
    for i, it in enumerate(items):
        cur.append(i)
        words += len(it["plain"].split())
        if words >= a.words:
            chunks.append(cur); cur, words = [], 0
    if cur:
        chunks.append(cur)
    for n, idx in enumerate(chunks):
        b = basis([items[i]["plain"] for i in idx])
        (out / f"chunk_{n}.txt").write_text(b, encoding="utf-8", newline="\n")
        print(f"chunk_{n}.txt  paras={len(idx)}  textLength={len(b)}  words={len(b.split())}")
    (out / "map.json").write_text(json.dumps({"items": items, "chunks": chunks}), encoding="utf-8")


def rewrap(plain: str, spans, edits):
    """Apply edits [(s,e,repl)] (non-overlapping) to plain text and move spans with them."""
    new_spans = [list(x) for x in spans]
    for s, e, repl in sorted(edits, key=lambda x: -x[0]):
        delta = len(repl) - (e - s)
        for sp in new_spans:
            if sp[2] <= s:
                continue
            if sp[1] >= e:
                sp[1] += delta; sp[2] += delta
            else:  # span overlaps edit: span text must survive verbatim, as whole words, inside repl
                word = plain[sp[1]:sp[2]]
                if sp[1] < s or sp[2] > e:
                    return None
                hits = [mm.start() for mm in re.finditer(r"(?<!\w)" + re.escape(word) + r"(?!\w)", repl)]
                if not hits:
                    return None
                k = min(hits, key=lambda h: abs(h - (sp[1] - s)))
                sp[1], sp[2] = s + k, s + k + len(word)
        plain = plain[:s] + repl + plain[e:]
    ordered = sorted(new_spans, key=lambda x: x[1])
    if any(x[2] > y[1] for x, y in zip(ordered, ordered[1:])):
        return None  # two spans claimed overlapping text: the mapping is ambiguous
    for code, s, e in sorted(new_spans, key=lambda x: -x[1]):
        plain = plain[:s] + f"&{code}" + plain[s:e] + "&r" + plain[e:]
    return plain


def cmd_apply(a):
    m = json.loads(Path(a.map).read_text(encoding="utf-8"))
    items, chunks = m["items"], m["chunks"]
    text = LANG.read_text(encoding="utf-8")
    if any(text[it["start"]:it["end"]] != it["orig"] for it in items):
        sys.exit("lang file changed since extract; re-run extract")
    results, log = {}, []
    for n, idx in enumerate(chunks):
        cap = Path(a.captures) / f"chunk_{n}.json"
        if not cap.exists():
            log.append(f"chunk {n}: no capture, skipped"); continue
        c = json.loads(cap.read_text(encoding="utf-8"))
        paras = [items[i]["plain"] for i in idx]
        # Grammarly's offset basis is every editor block (the empty spacer blocks the
        # .txt import creates included) joined with a blank line, plus one newline.
        blocks = c.get("blocks") or [x for p in paras for x in (p, "")][:-1]
        if [x for x in blocks if x] != paras:
            log.append(f"chunk {n}: ABORT editor text differs from the extracted paragraphs"); continue
        b = "\n\n".join(blocks) + "\n"
        if c.get("textLength") not in (None, len(b)):
            log.append(f"chunk {n}: ABORT basis {len(b)} != textLength {c['textLength']}"); continue
        cards = sorted(c["cards"], key=lambda x: x["start"])
        if any(x["end"] > y["start"] for x, y in zip(cards, cards[1:])):
            log.append(f"chunk {n}: ABORT overlapping ranges"); continue
        offs, o = [], 0
        for blk in blocks:
            if blk:
                offs.append(o)
            o += len(blk) + 2
        per = {k: [] for k in range(len(paras))}
        for cd in cards:
            k = max(j for j, st in enumerate(offs) if st <= cd["start"])
            if cd["end"] > offs[k] + len(paras[k]):
                log.append(f"chunk {n} para {k}: reject cross-paragraph card: {cd['text'][:60]!r}"); continue
            per[k].append((cd["start"] - offs[k], cd["end"] - offs[k], cd["text"]))
        for k, edits in per.items():
            if not edits:
                continue
            it = items[idx[k]]
            kept = list(edits)
            while kept:
                new = rewrap(it["plain"], it["spans"], kept)
                if new is not None:
                    break
                # drop the edits that break a span, one at a time, keep the rest
                bad = next(e for e in kept if rewrap(it["plain"], it["spans"], [e]) is None)
                kept.remove(bad)
                log.append(f"item {idx[k]}: reject (breaks color span): {it['plain'][bad[0]:bad[1]][:60]!r}")
            if kept:
                new = new.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
                results[idx[k]] = new.replace('"', '\\"')
    for i in sorted(results, key=lambda i: -items[i]["start"]):
        text = text[:items[i]["start"]] + results[i] + text[items[i]["end"]:]
    dashes = [items[i]["start"] for i in results if re.search("[–—]", results[i])]
    if not a.dry_run:
        LANG.write_text(text, encoding="utf-8", newline="\n")
    Path(a.log).write_text("\n".join(log), encoding="utf-8")
    print(f"changed {len(results)} lines, {len(log)} log entries -> {a.log}; "
          f"{len(dashes)} lines carry em/en dashes needing a ruling")


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("extract"); e.add_argument("--out", required=True); e.add_argument("--words", type=int, default=1500)
    ap = sub.add_parser("apply"); ap.add_argument("--map", required=True); ap.add_argument("--captures", required=True)
    ap.add_argument("--log", required=True); ap.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    {"extract": cmd_extract, "apply": cmd_apply}[a.cmd](a)


if __name__ == "__main__":
    main()
