from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from threading import Lock
from uuid import uuid4

from clinic_sheets import Sheets


WIB = timezone(timedelta(hours=7), "WIB")
WAITING = "Menunggu"
DONE = "Selesai"
UNPAID = "Belum Bayar"
PAID = "Sudah Bayar"
FEE_NOT_RECORDED = "Biaya belum dicatat"
NO_CHARGE = "Tidak Ada Tagihan"
BPJS = "BPJS"
MANDIRI = "Mandiri (Umum)"
COVERAGES = (BPJS, MANDIRI)
METHODS = ("Tunai", "QRIS")
INCOMING = "Masuk"
OUTGOING = "Keluar"
MAX_INTEGER = 2**53 - 1


def new_id(prefix):
    return f"{prefix}-{uuid4().hex}"


def now():
    return datetime.now(WIB)


def timestamp():
    return now().isoformat(timespec="seconds")


def sheet_datetime(value):
    try:
        if isinstance(value, (int, float)):
            return datetime(1899, 12, 30, tzinfo=WIB) + timedelta(days=value)
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(WIB) if parsed.tzinfo else parsed.replace(tzinfo=WIB)
    except (ValueError, TypeError, OverflowError):
        return None


def decimal_value(value, label):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{label} harus berupa angka.") from None
    if not number.is_finite() or number < 0 or number > MAX_INTEGER:
        raise ValueError(f"{label} harus berupa angka nonnegatif dalam batas angka Google Sheets.")
    return number


def quantity(value, label="Jumlah", minimum=1):
    number = decimal_value(value, label)
    if number != number.to_integral_value() or number < minimum:
        raise ValueError(f"{label} harus berupa bilangan bulat minimal {minimum}.")
    return int(number)


def cost(value):
    number = decimal_value(value, "Biaya pasien")
    if number != number.quantize(Decimal("0.01")) or Decimal(str(float(number))) != number:
        raise ValueError("Biaya pasien harus dapat disimpan persis dan memiliki maksimal dua angka desimal.")
    return int(number) if number == int(number) else float(number)


def fee_is_blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def coverage_label(visit):
    return str(visit["jenis_penjaminan"] or "").strip() or "Belum dicatat"


@dataclass(frozen=True)
class Bill:
    amount: Decimal | None
    status: str
    method: str = ""
    note: str = ""
    legacy_payment: str = ""

    @property
    def received(self):
        return self.amount if self.status == PAID else Decimal(0)


def visit_bill(visit, exams):
    notes = [row["keterangan_biaya"] for row in exams if row["keterangan_biaya"]]
    total = None
    if exams and all(not fee_is_blank(row["biaya_pasien"]) for row in exams):
        total = sum((decimal_value(row["biaya_pasien"], "Biaya pasien") for row in exams), Decimal(0))
    recorded_paid = visit["status_pembayaran"] == PAID
    if total is None:
        status = FEE_NOT_RECORDED
    elif total == 0:
        status = NO_CHARGE
    else:
        status = PAID if recorded_paid else UNPAID
    method = visit["metode_pembayaran"] if status == PAID else ""
    legacy = ""
    if recorded_paid and status != PAID:
        recorded_method = visit["metode_pembayaran"]
        legacy = f"Riwayat: {PAID} ({recorded_method})" if recorded_method else f"Riwayat: {PAID}"
    return Bill(total, status, method, ", ".join(notes), legacy)


def visit_bills(snapshot):
    exams = defaultdict(list)
    for row in snapshot.records["Pemeriksaan"]:
        exams[row["id_kunjungan"]].append(row)
    return {
        visit["id_kunjungan"]: visit_bill(visit, exams[visit["id_kunjungan"]])
        for visit in snapshot.records["Kunjungan"]
    }


def required(text, label):
    value = text.strip()
    if not value:
        raise ValueError(f"{label} wajib diisi.")
    return value


def visit_mutations(snapshot, visit_id):
    return [
        row for row in snapshot.records["Mutasi Stok"]
        if row["id_kunjungan"] == visit_id and row["jenis_mutasi"] == OUTGOING
    ]


def stock_transaction_id(operation):
    return sha256("|".join(operation).encode("utf-8")).hexdigest()


def completed_visit_count(snapshot, day):
    legacy_completed = set()
    for mutation in snapshot.records["Mutasi Stok"]:
        if mutation["jenis_mutasi"] == OUTGOING:
            recorded_at = sheet_datetime(mutation["waktu_mutasi"])
            if recorded_at and recorded_at.date() == day:
                legacy_completed.add(mutation["id_kunjungan"])
    total = 0
    for visit in snapshot.records["Kunjungan"]:
        if visit["status_kunjungan"] != DONE:
            continue
        visit_id = visit["id_kunjungan"]
        key = stock_transaction_id((OUTGOING, visit_id))
        name = snapshot.transaction_names.get(key, "")
        if name.startswith(f"PBSI_TX_{key}_"):
            total += name == f"PBSI_TX_{key}_{day:%Y%m%d}"
        else:
            total += visit_id in legacy_completed
    return total


def prescription_stock(snapshot, visit_id):
    exam_ids = {
        row["id_pemeriksaan"] for row in snapshot.records["Pemeriksaan"]
        if row["id_kunjungan"] == visit_id
    }
    needed = Counter()
    for row in snapshot.records["Detail Resep"]:
        if row["id_pemeriksaan"] in exam_ids:
            drug = snapshot.require("Obat", row["id_obat"])
            needed[row["id_obat"]] += quantity(row["jumlah"], f"Jumlah resep {drug['nama_obat']}")
    requirements = []
    for drug_id, amount in needed.items():
        drug = snapshot.require("Obat", drug_id)
        stock = quantity(drug["stok_tersedia"], f"Stok {drug['nama_obat']}", minimum=0)
        requirements.append((drug, amount, stock))
    return requirements


class StockShortage(ValueError):
    pass


class Clinic:
    def __init__(self, sheets):
        self.sheets = sheets
        self.lock = Lock()
        self.pending_stock = None

    def read(self):
        with self.lock:
            return self.sheets.read()

    def pending_receipt(self, snapshot):
        with self.lock:
            if self.pending_stock is not None:
                (kind, key), payload = self.pending_stock
                if kind == INCOMING and snapshot.find("Mutasi Stok", key) is None:
                    return key, payload
            return None

    def _read_for_write(self, operation=None):
        snapshot = self.sheets.read()
        if self.pending_stock is not None:
            pending, _ = self.pending_stock
            kind, key = pending
            if kind == OUTGOING:
                visit = snapshot.require("Kunjungan", key)
                committed = visit["status_kunjungan"] == DONE
            else:
                committed = snapshot.find("Mutasi Stok", key) is not None
            if committed:
                self.pending_stock = None
            elif operation != pending:
                raise ValueError(
                    f"Transaksi stok {kind} ({key}) sebelumnya belum terkonfirmasi. "
                    "Ulangi tindakan yang sama untuk memeriksa hasilnya sebelum menyimpan perubahan lain."
                )
        return snapshot

    def _commit_stock(self, snapshot, operation, payload, requests, *, completion_day=None):
        previous = self.pending_stock
        if previous is not None and previous != (operation, payload):
            raise ValueError("Ulangi transaksi stok dengan data yang sama seperti percobaan sebelumnya.")
        guard_key = stock_transaction_id(operation)
        self.pending_stock = (operation, payload)
        try:
            self.sheets.commit([Sheets.guard(snapshot, guard_key, completion_day), *requests])
        except Exception as error:
            response = getattr(error, "response", None)
            status = getattr(response, "status_code", None)
            if previous is None and status is not None and 400 <= status < 500 and status != 408:
                self.pending_stock = None
            raise
        self.pending_stock = None

    def save_patient(self, nik, name, birth_date, contact, address):
        nik = nik.strip()
        if len(nik) != 16 or not nik.isascii() or not nik.isdigit():
            raise ValueError("NIK harus terdiri dari 16 digit.")
        name = required(name, "Nama pasien")
        if not isinstance(birth_date, date) or not date(1900, 1, 1) <= birth_date <= now().date():
            raise ValueError("Isi tanggal lahir yang valid.")
        with self.lock:
            snapshot = self._read_for_write()
            if any(str(row["nik"]) == nik for row in snapshot.records["Pasien"]):
                raise ValueError("NIK sudah terdaftar. Pilih pasien di menu Kunjungan.")
            key = new_id("PSN")
            self.sheets.commit([Sheets.append(snapshot, "Pasien", [
                [key, nik, name, birth_date.isoformat(), contact.strip(), address.strip()]
            ])])
            return key

    def save_visit(self, patient_id, visit_id, coverage):
        if coverage not in COVERAGES:
            raise ValueError("Pilih penjaminan BPJS atau Mandiri (Umum).")
        with self.lock:
            snapshot = self._read_for_write()
            snapshot.require("Pasien", patient_id)
            existing = snapshot.find("Kunjungan", visit_id)
            if existing:
                if existing["id_pasien"] != patient_id:
                    raise ValueError("ID kunjungan sudah dipakai untuk pasien lain.")
                if existing["jenis_penjaminan"] != coverage:
                    raise ValueError("Kunjungan sudah tercatat dengan penjaminan berbeda.")
                return
            previous = any(row["id_pasien"] == patient_id for row in snapshot.records["Kunjungan"])
            self.sheets.commit([Sheets.append(snapshot, "Kunjungan", [
                [visit_id, patient_id, timestamp(), "Lama" if previous else "Baru", WAITING, "", UNPAID, coverage]
            ])])

    def save_drug(self, key, name, unit):
        return self._save_master("Obat", key, "OBT", [
            required(name, "Nama obat"), required(unit, "Satuan")
        ], [0])

    def save_supplier(self, key, name, contact):
        return self._save_master("Pemasok", key, "PMS", [
            required(name, "Nama pemasok"), contact.strip()
        ], [])

    def _save_master(self, tab, key, prefix, fields, defaults):
        with self.lock:
            snapshot = self._read_for_write()
            if key is None:
                key = new_id(prefix)
                request = Sheets.append(snapshot, tab, [[key, *fields, *defaults]])
            else:
                row = snapshot.require(tab, key)
                request = Sheets.update(snapshot, tab, row.row_index, 1, fields)
            self.sheets.commit([request])
            return key

    def save_exam(self, visit_id, exam_id, complaint, diagnosis, fee, items, *, fee_note=None):
        complaint = required(complaint, "Keluhan")
        diagnosis = required(diagnosis, "Diagnosis")
        fee = "" if fee_is_blank(fee) else cost(fee)
        with self.lock:
            snapshot = self._read_for_write()
            visit = snapshot.require("Kunjungan", visit_id)
            snapshot.require("Pasien", visit["id_pasien"])
            if visit["status_kunjungan"] != WAITING or visit_mutations(snapshot, visit_id):
                raise ValueError("Pemeriksaan dan resep hanya bisa disimpan untuk kunjungan yang masih Menunggu.")
            exams = [row for row in snapshot.records["Pemeriksaan"] if row["id_kunjungan"] == visit_id]
            if exam_id is None and exams:
                # A form submitted before an earlier write returned must reload its saved examination.
                raise ValueError("Pemeriksaan sudah tercatat. Muat ulang halaman untuk membuka data tersimpan.")
            exam = snapshot.require("Pemeriksaan", exam_id) if exam_id else None
            if exam and exam["id_kunjungan"] != visit_id:
                raise ValueError("Pemeriksaan tidak terhubung ke kunjungan yang dipilih.")
            if fee_note is None:
                fee_note = exam["keterangan_biaya"] if exam else ""
            else:
                fee_note = fee_note.strip()
            if visit["status_pembayaran"] == PAID:
                old_fee = exam["biaya_pasien"] if exam else ""
                old_amount = None if fee_is_blank(old_fee) else decimal_value(old_fee, "Biaya pasien")
                new_amount = None if fee == "" else Decimal(str(fee))
                if not exam or old_amount != new_amount:
                    raise ValueError("Biaya terkunci karena pembayaran sudah dicatat.")
            exam_id = exam_id or new_id("PRK")
            details = []
            for index, (drug_id, amount, directions) in enumerate(items, start=1):
                if snapshot.find("Obat", drug_id) is None:
                    raise ValueError(f"Pilih referensi obat yang terdaftar pada resep baris {index}.")
                details.append([
                    new_id("RSP"), exam_id, drug_id, quantity(amount, f"Jumlah pada resep baris {index}"),
                    required(directions, f"Aturan pakai pada resep baris {index}"),
                ])
            if exam:
                request = Sheets.update(
                    snapshot, "Pemeriksaan", exam.row_index, 2, [complaint, diagnosis, fee, fee_note],
                )
            else:
                request = Sheets.append(snapshot, "Pemeriksaan", [[exam_id, visit_id, complaint, diagnosis, fee, fee_note]])
            requests = [request]
            old_details = [
                row for row in snapshot.records["Detail Resep"] if row["id_pemeriksaan"] == exam_id
            ]
            for row, detail in zip(old_details, details):
                requests.append(Sheets.update(snapshot, "Detail Resep", row.row_index, 2, detail[2:]))
            for row in old_details[len(details):]:
                requests.append(Sheets.update(snapshot, "Detail Resep", row.row_index, 0, [""] * 5))
            if len(details) > len(old_details):
                requests.append(Sheets.append(snapshot, "Detail Resep", details[len(old_details):]))
            self.sheets.commit(requests)
            return exam_id

    def receive_stock(self, mutation_id, drug_id, supplier_id, amount):
        amount = quantity(amount)
        operation = (INCOMING, mutation_id)
        with self.lock:
            snapshot = self._read_for_write(operation)
            existing = snapshot.find("Mutasi Stok", mutation_id)
            if existing:
                if (
                    existing["jenis_mutasi"] == INCOMING and existing["id_obat"] == drug_id
                    and existing["id_pemasok"] == supplier_id and not existing["id_kunjungan"]
                    and quantity(existing["jumlah"]) == amount
                ):
                    return False
                raise ValueError("ID transaksi sudah tercatat dengan data berbeda.")
            drug = snapshot.require("Obat", drug_id)
            snapshot.require("Pemasok", supplier_id)
            stock = quantity(drug["stok_tersedia"], f"Stok {drug['nama_obat']}", minimum=0)
            total = quantity(stock + amount, f"Stok akhir {drug['nama_obat']}")
            requests = [
                Sheets.update(snapshot, "Obat", drug.row_index, 3, [total]),
                Sheets.append(snapshot, "Mutasi Stok", [
                    [mutation_id, drug_id, "", supplier_id, timestamp(), INCOMING, amount]
                ]),
            ]
            self._commit_stock(snapshot, operation, (drug_id, supplier_id, amount), requests)
            return True

    def finish_visit(self, visit_id):
        operation = (OUTGOING, visit_id)
        with self.lock:
            snapshot = self._read_for_write(operation)
            visit = snapshot.require("Kunjungan", visit_id)
            previous = visit_mutations(snapshot, visit_id)
            if visit["status_kunjungan"] == DONE:
                return False
            if visit["status_kunjungan"] != WAITING or previous:
                raise ValueError("Periksa status kunjungan dan mutasi stok yang sudah tercatat sebelum melanjutkan.")
            snapshot.require("Pasien", visit["id_pasien"])
            requirements = prescription_stock(snapshot, visit_id)
            shortages = [
                f"{drug['nama_obat']} (dibutuhkan {amount}, tersedia {stock})"
                for drug, amount, stock in requirements if stock < amount
            ]
            if shortages:
                raise StockShortage("Stok kurang: " + ", ".join(shortages) + ".")
            requests = []
            mutations = []
            completed_at = now()
            time = completed_at.isoformat(timespec="seconds")
            for drug, amount, stock in requirements:
                requests.append(Sheets.update(snapshot, "Obat", drug.row_index, 3, [stock - amount]))
                mutations.append([new_id("MTS"), drug["id_obat"], visit_id, "", time, OUTGOING, amount])
            if mutations:
                requests.append(Sheets.append(snapshot, "Mutasi Stok", mutations))
            requests.append(Sheets.update(snapshot, "Kunjungan", visit.row_index, 4, [DONE]))
            payload = tuple(sorted((drug["id_obat"], amount) for drug, amount, _ in requirements))
            self._commit_stock(snapshot, operation, payload, requests, completion_day=completed_at.date())
            return True

    def save_payment(self, visit_id, method, status):
        if status not in (UNPAID, PAID) or method not in ("", *METHODS):
            raise ValueError("Pilih metode dan status pembayaran yang tersedia.")
        if status == PAID and not method:
            raise ValueError("Pilih Tunai atau QRIS untuk pembayaran berstatus Sudah Bayar.")
        with self.lock:
            snapshot = self._read_for_write()
            visit = snapshot.require("Kunjungan", visit_id)
            snapshot.require("Pasien", visit["id_pasien"])
            exams = [row for row in snapshot.records["Pemeriksaan"] if row["id_kunjungan"] == visit_id]
            bill = visit_bill(visit, exams)
            if bill.status == FEE_NOT_RECORDED:
                raise ValueError(f"{FEE_NOT_RECORDED}. Isi tagihan melalui menu Pemeriksaan.")
            if bill.status == NO_CHARGE:
                raise ValueError(f"{NO_CHARGE}. Pembayaran tidak diperlukan.")
            if bill.status == PAID:
                if status == PAID and method == bill.method:
                    return
                raise ValueError("Pembayaran sudah dicatat. Status dan metode pembayaran terkunci.")
            if status == UNPAID:
                method = ""
            self.sheets.commit([Sheets.update(snapshot, "Kunjungan", visit.row_index, 5, [method, status])])
