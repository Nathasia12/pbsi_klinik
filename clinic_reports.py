import csv
from collections import Counter
from decimal import Decimal
from io import StringIO

from clinic import INCOMING, OUTGOING, coverage_label, sheet_datetime, visit_bills


def date_label(value):
    when = sheet_datetime(value)
    return when.strftime("%d/%m/%Y %H:%M WIB") if when else value


def visit_order(row):
    when = sheet_datetime(row["waktu_daftar"])
    return (when is None, when, row["id_kunjungan"])


def visit_rows(snapshot, visits, bills):
    names = {row["id_pasien"]: row["nama_pasien"] for row in snapshot.records["Pasien"]}
    return [{
        "ID kunjungan": row["id_kunjungan"],
        "Pasien": names.get(row["id_pasien"], row["id_pasien"]),
        "Waktu daftar": date_label(row["waktu_daftar"]),
        "Jenis pasien": row["jenis_pasien"],
        "Status kunjungan": row["status_kunjungan"],
        "Metode pembayaran": bills[row["id_kunjungan"]].method,
        "Status pembayaran": bills[row["id_kunjungan"]].status,
        "Penjaminan": coverage_label(row),
    } for row in visits]


def in_period(rows, column, start, end):
    selected = []
    skipped = 0
    for row in rows:
        when = sheet_datetime(row[column])
        if when is None:
            skipped += 1
        elif start <= when.date() <= end:
            selected.append(row)
    return selected, skipped


def payment_row(row, bill):
    return {
        "ID kunjungan": row["ID kunjungan"],
        "Pasien": row["Pasien"],
        "Waktu daftar": row["Waktu daftar"],
        "Biaya pasien (Rp)": bill.amount,
        "Metode pembayaran": bill.method,
        "Status pembayaran": bill.status,
        "Penjaminan": row["Penjaminan"],
        "Keterangan biaya": bill.note,
        "Penerimaan (Rp)": bill.received,
        "Catatan pembayaran": bill.legacy_payment,
    }


def reports(snapshot, start, end):
    visits, bad_visits = in_period(snapshot.records["Kunjungan"], "waktu_daftar", start, end)
    visits.sort(key=visit_order)
    bills = visit_bills(snapshot)
    visits_report = visit_rows(snapshot, visits, bills)
    payments = [payment_row(row, bills[row["ID kunjungan"]]) for row in visits_report]

    movements, bad_movements = in_period(snapshot.records["Mutasi Stok"], "waktu_mutasi", start, end)
    totals = Counter()
    for row in movements:
        if row["jenis_mutasi"] in (INCOMING, OUTGOING):
            totals[row["id_obat"], row["jenis_mutasi"]] += Decimal(str(row["jumlah"]))
    drugs = {row["id_obat"]: row for row in snapshot.records["Obat"]}
    drug_ids = list(dict.fromkeys([*drugs, *(drug_id for drug_id, _ in totals)]))
    inventory = []
    for drug_id in drug_ids:
        drug = drugs.get(drug_id)
        inventory.append({
            "ID obat": drug_id,
            "Obat": drug["nama_obat"] if drug else drug_id,
            "Satuan": drug["satuan"] if drug else "",
            "Stok masuk pada periode": totals[drug_id, INCOMING],
            "Pemakaian pada periode": totals[drug_id, OUTGOING],
            "Stok tersedia saat ini": drug["stok_tersedia"] if drug else None,
        })
    return (visits_report, inventory, payments), (bad_visits, bad_movements, bad_visits)


def csv_bytes(rows):
    output = StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=list(rows[0]))
    writer.writeheader()
    for row in rows:
        writer.writerow({
            field: "'" + value if isinstance(value, str) and (
                value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@"))
            ) else value
            for field, value in row.items()
        })
    return output.getvalue().encode("utf-8-sig")
