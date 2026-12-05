"""Shared helper: merge new rows into a master CSV by date, never deleting history.

Rules
  * The master file is keyed by Date (ISO yyyy-mm-dd) and written newest row first.
  * New dates are appended. A date already stored is never removed.
  * If the source now shows a different value for a stored date, the stored value is updated
    and the change is logged (old -> new) in the corrections file given by the caller.
  * A blank value from the source never erases a stored value.
  * A column that exists in the master but is not requested any more is a hard error (so
    columns, and the history in them, cannot be lost by accident).
  * The file is only rewritten when its content really changes.

Two entry points
  * merge_master : one row per DATE (daily/monthly series).
  * merge_keyed  : one row per (DATE, CODE) key, e.g. several auctions on the same day.
"""
import csv
import io
import os
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

CORRECTIONS_HEADER = ["File", "Date", "Column", "Old", "New", "Run_UTC"]


class StoreError(Exception):
    pass


def _same_number(a, b):
    try:
        return Decimal(a) == Decimal(b)
    except InvalidOperation:
        return a == b


def read_master(path, header):
    """Return {date_iso: {column: value}} (empty if the file does not exist yet)."""
    if not os.path.exists(path):
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        rd = csv.DictReader(f)
        old_cols = rd.fieldnames or []
        if not old_cols or old_cols[0] != header[0]:
            raise StoreError(f"{path}: first column is {old_cols[:1]}, expected {header[0]!r}")
        lost = [c for c in old_cols if c not in header]
        if lost:
            raise StoreError(f"{path}: master has columns {lost} that are not requested any more; "
                             f"refusing to drop them")
        out = {}
        for row in rd:
            d = (row.get(header[0]) or "").strip()
            try:
                datetime.strptime(d, "%Y-%m-%d")
            except ValueError:
                raise StoreError(f"{path}: bad date {d!r} (expected yyyy-mm-dd)")
            out[d] = {c: (row.get(c) or "") for c in header[1:]}
        return out


def merge_master(out_dir, filename, header, new_rows, corrections_file):
    """Merge {date_iso: {column: value}} into out_dir/filename. Returns a summary dict."""
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, filename)
    existed = os.path.exists(path)
    old = read_master(path, header)
    merged = {d: dict(v) for d, v in old.items()}
    added, filled, corrections = 0, 0, []
    for d, vals in new_rows.items():
        cur = merged.get(d)
        if cur is None:
            merged[d] = {c: vals.get(c, "") for c in header[1:]}
            added += 1
            continue
        for c in header[1:]:
            nv = vals.get(c, "")
            if nv == "":
                continue
            ov = cur.get(c, "")
            if ov == "":
                cur[c] = nv
                filled += 1
            elif not _same_number(ov, nv):
                corrections.append((filename, d, c, ov, nv))
                cur[c] = nv
    if len(merged) < len(old):
        raise StoreError(f"{filename}: merge would shrink {len(old)} -> {len(merged)} rows")

    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    for d in sorted(merged, reverse=True):
        w.writerow([d] + [merged[d].get(c, "") for c in header[1:]])
    text = buf.getvalue()
    changed = True
    if existed:
        with open(path, newline="", encoding="utf-8") as f:
            changed = f.read().replace("\r\n", "\n") != text
    if changed:
        tmp = path + ".tmp"
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)

    if corrections:
        cpath = os.path.join(out_dir, corrections_file)
        new_file = not os.path.exists(cpath)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
        with open(cpath, "a", newline="", encoding="utf-8") as f:
            cw = csv.writer(f, lineterminator="\n")
            if new_file:
                cw.writerow(CORRECTIONS_HEADER)
            for row in corrections:
                cw.writerow(list(row) + [stamp])

    dates = sorted(merged)
    return {
        "created": not existed, "total": len(merged), "added": added, "filled": filled,
        "corrected": len(corrections), "oldest": dates[0], "newest": dates[-1],
        "not_in_source": len(set(old) - set(new_rows)), "changed": changed,
    }


# ---------------------------------------------------------------------------- keyed (date + code)
def read_keyed(path, header, key_cols):
    # Return {(date, code): {column: value}} for a keyed master file (empty if the file does not exist).
    if not os.path.exists(path):
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        rd = csv.DictReader(f)
        old_cols = rd.fieldnames or []
        if list(old_cols[:len(key_cols)]) != list(key_cols):
            raise StoreError(f"{path}: first columns are {old_cols[:len(key_cols)]}, expected {key_cols}")
        lost = [c for c in old_cols if c not in header]
        if lost:
            raise StoreError(f"{path}: master has columns {lost} that are not requested any more; "
                             f"refusing to drop them")
        out = {}
        for row in rd:
            key = tuple((row.get(k) or "").strip() for k in key_cols)
            try:
                datetime.strptime(key[0], "%Y-%m-%d")
            except ValueError:
                raise StoreError(f"{path}: bad date {key[0]!r} (expected yyyy-mm-dd)")
            if not all(key):
                raise StoreError(f"{path}: empty key part in {key}")
            if key in out:
                raise StoreError(f"{path}: duplicate key {key}")
            out[key] = {c: (row.get(c) or "") for c in header if c not in key_cols}
        return out


def merge_keyed(out_dir, filename, header, key_cols, new_rows, corrections_file):
    """Merge {key_tuple: {column: value}} into out_dir/filename (same rules as merge_master).

    Rows are written newest first (first key part, ISO date, descending) and then by the
    remaining key parts ascending."""
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, filename)
    existed = os.path.exists(path)
    old = read_keyed(path, header, key_cols)
    merged = {k: dict(v) for k, v in old.items()}
    value_cols = [c for c in header if c not in key_cols]
    added, filled, corrections = 0, 0, []
    for key, vals in new_rows.items():
        cur = merged.get(key)
        if cur is None:
            merged[key] = {c: vals.get(c, "") for c in value_cols}
            added += 1
            continue
        for c in value_cols:
            nv = vals.get(c, "")
            if nv == "":
                continue
            ov = cur.get(c, "")
            if ov == "":
                cur[c] = nv
                filled += 1
            elif not _same_number(ov, nv):
                corrections.append((filename, "|".join(key), c, ov, nv))
                cur[c] = nv
    if len(merged) < len(old):
        raise StoreError(f"{filename}: merge would shrink {len(old)} -> {len(merged)} rows")

    order = sorted(merged, key=lambda k: tuple(k[1:]))
    order.sort(key=lambda k: k[0], reverse=True)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    for k in order:
        row = dict(zip(key_cols, k))
        row.update(merged[k])
        w.writerow([row.get(c, "") for c in header])
    text = buf.getvalue()
    changed = True
    if existed:
        with open(path, newline="", encoding="utf-8") as f:
            changed = f.read().replace("\r\n", "\n") != text
    if changed:
        tmp = path + ".tmp"
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)

    if corrections:
        cpath = os.path.join(out_dir, corrections_file)
        new_file = not os.path.exists(cpath)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
        with open(cpath, "a", newline="", encoding="utf-8") as f:
            cw = csv.writer(f, lineterminator="\n")
            if new_file:
                cw.writerow(CORRECTIONS_HEADER)
            for row in corrections:
                cw.writerow(list(row) + [stamp])

    dates = sorted(k[0] for k in merged)
    return {
        "created": not existed, "total": len(merged), "added": added, "filled": filled,
        "corrected": len(corrections), "oldest": dates[0], "newest": dates[-1],
        "not_in_source": len(set(old) - set(new_rows)), "changed": changed,
    }
