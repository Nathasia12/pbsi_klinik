import os
import re
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

import gspread
import streamlit as st
from google.auth.exceptions import GoogleAuthError
from gspread.exceptions import GSpreadException
from requests.exceptions import RequestException

from clinic import (
    BPJS, COVERAGES, DONE, FEE_NOT_RECORDED, INCOMING, METHODS, NO_CHARGE, PAID, UNPAID, WAITING,
    Clinic, StockShortage, completed_visit_count, coverage_label, new_id, now, prescription_stock, quantity, visit_bills,
)
from clinic_reports import csv_bytes, date_label, in_period, reports, visit_order
from clinic_sheets import SheetReadError, Sheets


CREDENTIALS = Path(__file__).resolve().parent / "credentials" / "service-account.json"
CONFIG_HELP = (
    "Untuk lokal, isi environment variable PBSI_SPREADSHEET_ID dan sediakan credentials/service-account.json. "
    "Untuk Streamlit Community Cloud, isi PBSI_SPREADSHEET_ID dan [gcp_service_account] pada Secrets "
    "dengan format TOML."
)
SERVICE_ACCOUNT_FIELDS = ("type", "client_email", "private_key", "token_uri")
SHORTAGE_HELP = "Kunjungan tetap Menunggu. Koreksi resep atau catat stok masuk, lalu periksa saldo kembali."
CONNECTION_ERRORS = (GSpreadException, GoogleAuthError, RequestException, OSError)
READ_ERRORS = (SheetReadError, *CONNECTION_ERRORS)


def sheets_config():
    local_id = os.environ.get("PBSI_SPREADSHEET_ID", "").strip()
    if local_id and CREDENTIALS.is_file():
        return local_id, None

    try:
        secrets = st.secrets.to_dict()
    except (OSError, ValueError):
        raise ValueError(CONFIG_HELP) from None

    spreadsheet_id = secrets.get("PBSI_SPREADSHEET_ID")
    service_account = secrets.get("gcp_service_account")
    if not isinstance(spreadsheet_id, str) or not spreadsheet_id.strip() or not isinstance(service_account, dict):
        raise ValueError(CONFIG_HELP)

    missing = [
        field for field in SERVICE_ACCOUNT_FIELDS
        if not isinstance(service_account.get(field), str) or not service_account[field].strip()
    ]
    if missing:
        raise ValueError(f"Lengkapi [gcp_service_account] di Secrets. Kolom wajib: {', '.join(missing)}.")
    if service_account["type"] != "service_account":
        raise ValueError('Isi type = "service_account" pada [gcp_service_account] di Secrets.')
    private_key = service_account["private_key"].replace("\\n", "\n")
    return spreadsheet_id.strip(), {**service_account, "private_key": private_key}


@st.cache_resource
def connect(spreadsheet_id, service_account=None):
    try:
        if service_account is None:
            client = gspread.service_account(filename=str(CREDENTIALS))
        else:
            client = gspread.service_account_from_dict(service_account)
    except (GoogleAuthError, OSError, TypeError, ValueError):
        source = "credentials/service-account.json" if service_account is None else "[gcp_service_account] di Secrets"
        raise ValueError(f"Periksa pengaturan kredensial Google Sheets pada {source}.") from None
    client.set_timeout((10, 60))
    try:
        spreadsheet = client.open_by_key(spreadsheet_id)
    except (TypeError, ValueError):
        raise ValueError("Gagal membuka Google Sheets. Periksa PBSI_SPREADSHEET_ID dan pengaturan kredensial.") from None
    return Clinic(Sheets(spreadsheet, CONNECTION_ERRORS))


def table(rows, empty="Belum ada data."):
    if rows:
        st.dataframe(rows, hide_index=True, width="stretch")
    else:
        st.info(empty)


def save(action, message, on_success=None, *, retry_hint=None, on_unconfirmed=None, on_validation=None):
    try:
        with st.spinner("Menyimpan perubahan…"):
            result = action()
    except StockShortage as error:
        st.error(f"{error} {SHORTAGE_HELP}")
    except ValueError as error:
        (on_validation or st.error)(str(error))
    except SheetReadError:
        st.error("Data terbaru gagal dibaca dari Google Sheets. Periksa koneksi lalu coba simpan kembali.")
    except CONNECTION_ERRORS:
        if on_unconfirmed:
            on_unconfirmed()
        hint = retry_hint or "Periksa data tersimpan sebelum mencoba lagi."
        st.error(f"Penyimpanan belum terkonfirmasi oleh Google Sheets. {hint}")
    else:
        if on_success:
            on_success()
        st.session_state["notice"] = message(result) if callable(message) else message
        st.rerun()


def options(rows, id_column):
    return {row[id_column]: row for row in rows}


def select(label, rows, display, *, key, index=None):
    return st.selectbox(
        label, list(rows), format_func=lambda value: display(rows[value]),
        key=key, index=index, placeholder="Pilih salah satu",
    )


def patient_name(row):
    return f"{row['nama_pasien']} · NIK …{str(row['nik'])[-4:]}"


def drug_name(row):
    return f"{row['nama_obat']} ({row['satuan']}) · {row['id_obat'][-8:]}"


def go_to(page, visit_id=None, inventory_tab=None, *, visit_filter=None, payment_filter=None, review=False):
    st.session_state["menu"] = page
    st.session_state["active_visit"] = visit_id
    st.session_state["visit_review"] = visit_id if review else None
    if inventory_tab:
        st.session_state["inventory_default"] = inventory_tab
    if visit_filter:
        st.session_state["visit_filter"] = visit_filter
    if payment_filter:
        st.session_state["payment_filter"] = payment_filter


def visit_list(snapshot, visits, bills, key, *, show_amount=False):
    patients = options(snapshot.records["Pasien"], "id_pasien")
    active = st.session_state.get("active_visit")
    for visit in visits:
        visit_id = visit["id_kunjungan"]
        patient = patients.get(visit["id_pasien"])
        name = patient["nama_pasien"] if patient else "Pasien tidak ditemukan"
        bill = bills[visit_id]
        with st.container(border=True):
            st.button(
                f"{name} · {visit_id[-6:]}", key=f"{key}_{visit_id}", width="stretch",
                icon=":material/check:" if active == visit_id else None,
                on_click=go_to, args=(key, visit_id),
            )
            st.caption(f"{date_label(visit['waktu_daftar'])} · {coverage_label(visit)}")
            if show_amount:
                st.write(rupiah(bill.amount))
            with st.container(horizontal=True, gap="xsmall"):
                st.badge(visit["status_kunjungan"], color="green" if visit["status_kunjungan"] == DONE else "blue")
                bill_color = "orange" if bill.status == UNPAID else "green" if bill.status == PAID else "gray"
                st.badge(bill.status, color=bill_color)


def visit_identity(snapshot, visit):
    patient = snapshot.find("Pasien", visit["id_pasien"])
    st.write("**Pasien**", patient["nama_pasien"] if patient else visit["id_pasien"])
    st.write("**Waktu daftar**", date_label(visit["waktu_daftar"]))
    st.write("**Status kunjungan**", visit["status_kunjungan"])
    st.write("**Penjaminan**", coverage_label(visit))
    with st.expander("Rincian kunjungan"):
        st.write("ID kunjungan", visit["id_kunjungan"])
        st.write("Jenis pasien", visit["jenis_pasien"])


def waiting_visits(snapshot):
    return sorted(
        (row for row in snapshot.records["Kunjungan"] if row["status_kunjungan"] == WAITING), key=visit_order,
    )


def rupiah(value):
    if value is None or value == "":
        return "Belum tercatat"
    whole, _, cents = format(Decimal(str(value)), ",.2f").partition(".")
    amount = "Rp" + whole.replace(",", ".")
    return amount if cents == "00" else f"{amount},{cents}"


def supplier_name(row):
    return f"{row['nama_pemasok']} ({row['kontak'] or row['id_pemasok'][-8:]})"


def dashboard(clinic, snapshot):
    bills = visit_bills(snapshot)
    grid = st.grid(3, min_column_width=220, gap="medium")
    with grid.cell():
        st.metric("Antrean aktif", len(waiting_visits(snapshot)), border=True)
        st.button("Buka Antrean", on_click=go_to, args=("Kunjungan",), kwargs={"visit_filter": "Aktif"})
    with grid.cell():
        st.metric("Kunjungan selesai hari ini", completed_visit_count(snapshot, now().date()), border=True)
        st.caption("Berdasarkan tanggal penyelesaian yang tercatat (WIB).")
    with grid.cell():
        st.metric("Tagihan belum dibayar", sum(bill.status == UNPAID for bill in bills.values()), border=True)
        st.button("Buka Tagihan", on_click=go_to, args=("Pembayaran",), kwargs={"payment_filter": UNPAID})
    st.subheader("Stok obat saat ini")
    table([{
        "Obat": row["nama_obat"], "Satuan": row["satuan"], "Stok tersedia": row["stok_tersedia"],
        "Status": "Stok habis" if row["stok_tersedia"] in (0, "0") else "",
    } for row in snapshot.records["Obat"]], "Belum ada obat yang terdaftar.")


def patients_page(clinic, snapshot):
    if st.session_state.pop("patient_registered", False):
        st.session_state.update(patient_search="", patient_tab="List Pasien")
    listing, registration = st.tabs(
        ["List Pasien", "Tambah Pasien"], default="List Pasien", key="patient_tab", on_change="rerun",
    )
    with listing:
        patient_list(snapshot)
    with registration:
        patient_registration(clinic)


def patient_registration(clinic):
    with st.form("patient_form", width=620):
        nik = st.text_input("NIK (wajib)", max_chars=16, help="Masukkan 16 digit tanpa spasi.")
        name = st.text_input("Nama pasien (wajib)")
        birth = st.date_input(
            "Tanggal lahir (wajib)", value=None, min_value=date(1900, 1, 1), max_value=now().date(),
            format="DD/MM/YYYY",
        )
        contact = st.text_input("Kontak")
        address = st.text_area("Alamat")
        if st.form_submit_button("Simpan pasien", type="primary"):
            save(
                lambda: clinic.save_patient(nik, name, birth, contact, address),
                "Data pasien tersimpan.",
                lambda: st.session_state.update(patient_registered=True),
            )


def patient_list(snapshot):
    query = st.text_input(
        "Cari pasien", placeholder="Masukkan nama atau NIK", key="patient_search", width=420,
    ).strip().casefold()
    patients = snapshot.records["Pasien"]
    matches = [
        patient for patient in patients
        if query in patient["nama_pasien"].casefold() or query in str(patient["nik"])
    ]
    if not matches:
        st.info("Pasien tidak ditemukan. Coba sebagian nama atau periksa NIK." if query else "Daftarkan pasien terlebih dahulu.")
        return
    name_counts = Counter(patient["nama_pasien"].casefold() for patient in patients)
    masked_counts = Counter(patient_name(patient).casefold() for patient in patients)
    with st.container(key="patient_list"):
        for patient in matches:
            patient_id = patient["id_pasien"]
            name = patient["nama_pasien"]
            label = name if name_counts[name.casefold()] == 1 else patient_name(patient)
            if masked_counts[label.casefold()] > 1:
                label = f"{label} · {patient_id[-6:]}"
            row = st.expander(label, expanded=False, key=f"patient_record_{patient_id}", on_change="rerun")
            if row.open:
                with row:
                    patient_details(snapshot, patient)


def patient_details(snapshot, patient):
    patient_id = patient["id_pasien"]
    st.markdown("**Identitas pasien**")
    st.write("**NIK**", str(patient["nik"]))
    st.write("**Tanggal lahir**", patient["tanggal_lahir"])
    st.write("**Kontak**", patient["kontak"])
    st.write("**Alamat**", patient["alamat"])
    with st.container(horizontal=True):
        st.button("Catat Kunjungan", type="primary", key=f"register_visit_{patient_id}", on_click=start_visit, args=(patient_id,))
        st.button(
            "Lihat Riwayat", key=f"history_{patient_id}",
            on_click=st.session_state.update, kwargs={"history_patient": patient_id},
        )
    if st.session_state.get("history_patient") == patient_id:
        patient_history(snapshot, patient_id)


def patient_history(snapshot, patient_id):
    bills = visit_bills(snapshot)
    visits = sorted(
        (row for row in snapshot.records["Kunjungan"] if row["id_pasien"] == patient_id),
        key=visit_order, reverse=True,
    )
    st.subheader("Riwayat kunjungan")
    if not visits:
        st.info("Pasien ini belum memiliki kunjungan.")
    for visit in visits:
        visit_id = visit["id_kunjungan"]
        bill = bills[visit_id]
        with st.container(border=True):
            st.write(f"{date_label(visit['waktu_daftar'])} · {coverage_label(visit)} · {visit['status_kunjungan']}")
            st.write("**Status tagihan**", bill.status)
            st.write("**Tagihan pasien**", rupiah(bill.amount))
            if bill.method or bill.legacy_payment:
                st.write("**Pembayaran tercatat**", bill.legacy_payment or bill.method)
            clinical_summary(snapshot, visit_id)
            st.button(
                "Buka Kunjungan", key=f"history_visit_{visit_id}", on_click=go_to,
                args=("Kunjungan", visit_id), kwargs={"visit_filter": "Semua", "review": True},
            )


def clinical_summary(snapshot, visit_id):
    exams = [row for row in snapshot.records["Pemeriksaan"] if row["id_kunjungan"] == visit_id]
    if not exams:
        st.info("Pemeriksaan belum tercatat.")
    drugs = options(snapshot.records["Obat"], "id_obat")
    for exam in exams:
        st.write("**Keluhan**", exam["keluhan"])
        st.write("**Diagnosis**", exam["diagnosis"])
        st.write("**Biaya pasien**", rupiah(exam["biaya_pasien"]))
        if exam["keterangan_biaya"]:
            st.write("**Keterangan biaya**", exam["keterangan_biaya"])
        prescriptions = []
        for item in snapshot.records["Detail Resep"]:
            if item["id_pemeriksaan"] == exam["id_pemeriksaan"]:
                drug = drugs.get(item["id_obat"])
                prescriptions.append({
                    "Obat": drug["nama_obat"] if drug else item["id_obat"],
                    "Jumlah": item["jumlah"], "Aturan pakai": item["aturan_pakai"],
                })
        table(prescriptions, "Pemeriksaan tanpa resep.")


def visit_registration(clinic, snapshot):
    patients = options(snapshot.records["Pasien"], "id_pasien")
    if patients:
        prefill = st.session_state.pop("registration_patient", None)
        if prefill in patients and not st.session_state.get("pending_visit"):
            st.session_state["visit_patient"] = prefill
        if st.session_state.pop("reset_visit_coverage", False):
            st.session_state["visit_coverage"] = None
        with st.form("visit_form", width=620):
            patient_id = select("Pasien", patients, patient_name, key="visit_patient")
            coverage = st.selectbox(
                "Penjaminan (wajib)", COVERAGES, index=None, key="visit_coverage", placeholder="Pilih penjaminan",
            )
            if st.form_submit_button("Catat kunjungan", type="primary"):
                pending = st.session_state.get("pending_visit")
                if patient_id is None:
                    st.error("Pilih pasien terlebih dahulu.")
                elif coverage is None:
                    st.error("Pilih penjaminan BPJS atau Mandiri (Umum).")
                elif pending and (pending[0], pending[2]) != (patient_id, coverage):
                    st.error("Pilih kembali pasien dan penjaminan yang sama untuk mengonfirmasi penyimpanan.")
                else:
                    visit_id = pending[1] if pending else new_id("KNJ")
                    save(
                        lambda: clinic.save_visit(patient_id, visit_id, coverage),
                        "Kunjungan tersimpan dengan status Menunggu.",
                        lambda: visit_registered(visit_id),
                        retry_hint="Periksa antrean atau ulangi dengan pasien dan penjaminan yang sama.",
                        on_unconfirmed=lambda: st.session_state.update(
                            pending_visit=(patient_id, visit_id, coverage),
                        ),
                    )
    else:
        st.info("Daftarkan pasien terlebih dahulu di menu Pasien.")

def visits_page(clinic, snapshot):
    with st.container(horizontal=True, vertical_alignment="center", horizontal_alignment="distribute"):
        st.title("Kunjungan")
        st.button("+ Catat Kunjungan", on_click=start_visit, type="secondary")
    if st.session_state.get("register_visit"):
        visit_registration(clinic, snapshot)
        st.button("Tutup formulir", on_click=st.session_state.update, kwargs={"register_visit": False})

    next_filter = st.session_state.pop("next_visit_filter", None)
    if next_filter:
        st.session_state["visit_filter"] = next_filter
    scope = st.radio("Filter kunjungan", ("Aktif", "Semua", "Selesai", "Belum bayar"), horizontal=True, key="visit_filter")
    bills = visit_bills(snapshot)
    visits = sorted(snapshot.records["Kunjungan"], key=visit_order)
    if scope == "Aktif":
        visits = [row for row in visits if row["status_kunjungan"] == WAITING]
    elif scope == "Selesai":
        visits = [row for row in visits if row["status_kunjungan"] == DONE]
    elif scope == "Belum bayar":
        visits = [row for row in visits if bills[row["id_kunjungan"]].status == UNPAID]

    active = st.session_state.get("active_visit")
    visit = next((row for row in visits if row["id_kunjungan"] == active), None)
    grid = st.grid(2, min_column_width=380, gap="medium", key="kunjungan")
    with grid.cell():
        st.subheader("Antrean" if scope == "Aktif" else "Daftar kunjungan")
        if visits:
            with st.container(height=330, border=False):
                visit_list(snapshot, visits, bills, "Kunjungan")
        else:
            st.info("Tidak ada kunjungan pada filter ini.")
    with grid.cell():
        st.subheader("Rincian kunjungan")
        if visit:
            visit_actions(clinic, snapshot, visit, bills[active])
        elif active:
            st.info("Kunjungan terpilih tidak ada pada filter ini. Ubah filter atau buka kunjungan dari daftar.")
        else:
            st.info("Buka kunjungan dari daftar untuk melihat rincian.")


def start_visit(patient_id=None):
    if patient_id:
        go_to("Kunjungan")
    st.session_state["registration_patient"] = patient_id
    st.session_state["register_visit"] = True


def visit_actions(clinic, snapshot, visit, bill):
    visit_id = visit["id_kunjungan"]
    visit_identity(snapshot, visit)
    st.write("**Status tagihan**", bill.status)
    if bill.amount is not None:
        st.write("**Tagihan pasien**", rupiah(bill.amount))
    review = st.session_state.get("visit_review") == visit_id
    has_exam = any(row["id_kunjungan"] == visit_id for row in snapshot.records["Pemeriksaan"])
    if visit["status_kunjungan"] == DONE:
        if bill.status == UNPAID:
            st.button(
                "Catat Pembayaran", type="primary", on_click=go_to, args=("Pembayaran", visit_id),
                kwargs={"payment_filter": UNPAID},
            )
        elif not review:
            st.button("Lihat Ringkasan", type="primary", on_click=st.session_state.update, kwargs={"visit_review": visit_id})
        if review or bill.status == UNPAID:
            clinical_summary(snapshot, visit_id)
            if bill.method or bill.legacy_payment:
                st.write("**Pembayaran tercatat**", bill.legacy_payment or bill.method)
        return

    if not review:
        if has_exam:
            st.button(
                "Tinjau & Selesaikan Kunjungan", type="primary", on_click=st.session_state.update,
                kwargs={"visit_review": visit_id},
            )
        else:
            st.button("Buka Pemeriksaan", type="primary", on_click=go_to, args=("Pemeriksaan", visit_id))
            st.button("Tinjau penyelesaian", on_click=st.session_state.update, kwargs={"visit_review": visit_id})
    if has_exam or review:
        st.button("Buka Pemeriksaan", key="edit_active_exam", on_click=go_to, args=("Pemeriksaan", visit_id))
    if bill.status == UNPAID:
        st.button(
            "Catat Pembayaran", on_click=go_to, args=("Pembayaran", visit_id),
            kwargs={"payment_filter": UNPAID},
        )
    if review:
        if bill.status == FEE_NOT_RECORDED:
            st.info("Biaya belum dicatat. Jika perlu, isi tagihan atau Rp0 sebelum menyelesaikan kunjungan.")
        completion_panel(clinic, snapshot, visit_id)


def completion_panel(clinic, snapshot, visit_id):
    st.subheader("Ringkasan penyelesaian")
    clinical_summary(snapshot, visit_id)
    st.markdown("**Kebutuhan dan saldo obat**")
    try:
        requirements = prescription_stock(snapshot, visit_id)
    except ValueError as error:
        st.error(f"{error} Periksa resep sebelum menyelesaikan kunjungan.")
        return
    shortage = any(stock < amount for _, amount, stock in requirements)
    if requirements:
        table([{
            "Obat": drug["nama_obat"], "Satuan": drug["satuan"], "Dibutuhkan": amount,
            "Stok tersedia": stock, "Status": "Stok kurang" if stock < amount else "Cukup",
        } for drug, amount, stock in requirements])
    else:
        st.info("Tidak ada pengurangan stok")

    if shortage:
        st.warning(SHORTAGE_HELP)
        st.button("Buka stok masuk", on_click=go_to, args=("Obat dan Pemasok", visit_id, "Stok Masuk"))
        st.button("Periksa saldo kembali")
    if st.button("Konfirmasi penyelesaian", type="primary", disabled=shortage):
        save(
            lambda: clinic.finish_visit(visit_id),
            lambda changed: "Kunjungan berhasil diselesaikan." if changed else "Kunjungan ini sudah selesai.",
            lambda: visit_completed(visit_id),
            retry_hint="Periksa status kunjungan dan ulangi konfirmasi untuk kunjungan yang sama jika masih Menunggu.",
        )


def visit_registered(visit_id):
    st.session_state.pop("pending_visit", None)
    st.session_state.update(
        active_visit=visit_id, register_visit=False, reset_visit_coverage=True, next_visit_filter="Aktif",
    )


def visit_completed(visit_id):
    st.session_state.update(active_visit=visit_id, visit_review=None, next_visit_filter="Selesai")


def exams_page(clinic, snapshot):
    visit_id = st.session_state.get("active_visit")
    visit = snapshot.find("Kunjungan", visit_id)
    if not visit or visit["status_kunjungan"] != WAITING:
        st.info("Buka kunjungan aktif dari antrean untuk memulai pemeriksaan.")
        st.button("Buka Antrean", type="primary", on_click=go_to, args=("Kunjungan",), kwargs={"visit_filter": "Aktif"})
        return
    st.button("Kembali ke Kunjungan", on_click=go_to, args=("Kunjungan", visit_id), kwargs={"visit_filter": "Aktif"})
    visit_identity(snapshot, visit)
    with st.container(width=760):
        exam_form(clinic, snapshot, visit)


def exam_form(clinic, snapshot, visit):
    visit_id = visit["id_kunjungan"]
    exams = options(
        (row for row in snapshot.records["Pemeriksaan"] if row["id_kunjungan"] == visit_id),
        "id_pemeriksaan",
    )
    exam_id = next(iter(exams), None)
    if len(exams) > 1:
        exam_id = select(
            "Pemeriksaan tersimpan", exams, lambda row: f"{row['keluhan']} · {row['id_pemeriksaan']}",
            key=f"existing_{visit_id}", index=0,
        )
    exam = exams.get(exam_id)
    stored = [
        row for row in snapshot.records["Detail Resep"] if exam_id and row["id_pemeriksaan"] == exam_id
    ]
    drugs = options(snapshot.records["Obat"], "id_obat")
    draft_key = f"exam_draft_{exam_id or visit_id}"
    if draft_key not in st.session_state:
        st.session_state[draft_key] = {
            "id": new_id("draft"),
            "fields": (
                exam["keluhan"], exam["diagnosis"], str(exam["biaya_pasien"]), exam["keterangan_biaya"],
            ) if exam else ("", "", "", ""),
            "items": {
                new_id("item"): (row["id_obat"], str(row["jumlah"]), row["aturan_pakai"]) for row in stored
            },
        }
    draft = st.session_state[draft_key]
    key = draft["id"]
    st.subheader("Hasil Pemeriksaan")
    exam_error = st.empty()
    complaint, diagnosis, fee, fee_note = draft["fields"]
    complaint = st.text_area("Keluhan (wajib)", value=complaint, key=f"complaint_{key}")
    diagnosis = st.text_area("Diagnosis (wajib)", value=diagnosis, key=f"diagnosis_{key}")
    st.subheader("Resep")
    items = draft["items"]
    if not items:
        st.caption("Kosongkan bagian ini untuk menyimpan pemeriksaan tanpa resep.")
    if not drugs:
        st.info("Tambahkan master obat jika pemeriksaan memerlukan resep.")
    item_errors = []
    for index, (item_id, (drug_id, amount, directions)) in enumerate(items.items(), start=1):
        with st.container(border=True):
            st.caption(f"Item {index}")
            item_errors.append(st.empty())
            selected = select(
                "Obat (wajib)", drugs, drug_name, key=f"drug_{item_id}",
                index=list(drugs).index(drug_id) if drug_id in drugs else None,
            )
            amount = st.text_input("Jumlah (wajib)", value=amount, key=f"amount_{item_id}")
            directions = st.text_input("Aturan pakai (wajib)", value=directions, key=f"directions_{item_id}")
            items[item_id] = (selected, amount, directions)
            st.button(
                "Hapus item", key=f"remove_{item_id}", on_click=items.pop, args=(item_id,),
            )
    st.button("Tambah item", disabled=not drugs, on_click=add_recipe_item, args=(items,))
    st.subheader("Biaya Pasien")
    fee_error = st.empty()
    fee_help = "Isi 0 jika tidak ada tagihan. Biarkan kosong jika biaya belum dicatat."
    if coverage_label(visit) == BPJS:
        fee_help = "Untuk BPJS, isi biaya tindakan tambahan yang dibayar pasien, misalnya 25000 untuk suntik. " + fee_help
    fee_locked = visit["status_pembayaran"] == PAID
    if fee_locked:
        fee = str(exam["biaya_pasien"]) if exam else ""
        st.caption("Nominal terkunci karena pembayaran sudah dicatat.")
    fee = st.text_input(
        "Tagihan kepada pasien (Rp)", value=fee, help=fee_help, key=f"fee_{key}_{fee_locked}", disabled=fee_locked,
    )
    fee_note = st.text_input("Keterangan biaya", value=fee_note, key=f"fee_note_{key}")
    draft["fields"] = complaint, diagnosis, fee, fee_note
    def validation_error(message):
        row = re.search(r"resep baris (\d+)", message)
        if row:
            item_errors[int(row[1]) - 1].error(message)
        elif message.startswith(("Biaya", "Tagihan")):
            fee_error.error(message)
        elif message.startswith(("Keluhan", "Diagnosis")):
            exam_error.error(message)
        else:
            st.error(message)

    if st.button("Simpan pemeriksaan dan resep", type="primary"):
        save(
            lambda: clinic.save_exam(
                visit_id, exam_id, complaint, diagnosis, fee, list(items.values()), fee_note=fee_note,
            ),
            "Pemeriksaan dan resep tersimpan.",
            lambda: exam_saved(visit_id, draft_key),
            on_validation=validation_error,
        )
    if st.session_state.get("exam_saved_visit") == visit_id:
        st.button(
            "Tinjau & Selesaikan Kunjungan", type="primary", on_click=go_to, args=("Kunjungan", visit_id),
            kwargs={"visit_filter": "Aktif", "review": True},
        )


def add_recipe_item(items):
    items[new_id("item")] = (None, "1", "")


def exam_saved(visit_id, draft_key):
    st.session_state.pop(draft_key, None)
    st.session_state["exam_saved_visit"] = visit_id


def master_form(snapshot, tab, display, action):
    is_drug = tab == "Obat"
    kind = tab.lower()
    id_column = f"id_{kind}"
    name_column = f"nama_{kind}"
    other_column = "satuan" if is_drug else "kontak"
    other_label = "Satuan" if is_drug else "Kontak"
    rows = options(snapshot.records[tab], id_column)
    entries = []
    for row in rows.values():
        fields = {f"Nama {kind}": row[name_column], other_label: row[other_column]}
        if is_drug:
            fields["Stok tersedia"] = row["stok_tersedia"]
        entries.append(fields)
    table(entries, f"Belum ada data {kind}.")
    with st.container(horizontal=True):
        st.button(
            f"+ Tambah {kind}", on_click=st.session_state.update,
            kwargs={f"master_mode_{tab}": "tambah"},
        )
        if rows:
            st.button(
                f"Ubah {kind}", on_click=st.session_state.update,
                kwargs={f"master_mode_{tab}": "ubah"},
            )
    mode = st.session_state.get(f"master_mode_{tab}")
    if mode is None:
        return
    key = None
    if mode == "ubah":
        key = select(f"Pilih {kind} untuk diubah", rows, display, key=f"edit_{tab}")
        if key is None:
            return
    existing = rows.get(key)
    with st.form(f"{tab}_{key}", width=620):
        st.subheader(f"{'Ubah' if existing else 'Tambah'} {kind}")
        name = st.text_input(f"Nama {kind} (wajib)", value=existing[name_column] if existing else "")
        other = st.text_input(
            "Satuan (wajib)" if is_drug else other_label,
            value=str(existing[other_column]) if existing else "",
            placeholder="Contoh: tablet, botol, atau strip" if is_drug else None,
        )
        if st.form_submit_button(f"{'Simpan perubahan' if existing else 'Tambah'} {kind}", type="primary"):
            save(
                lambda: action(key, name, other), f"Data {kind} tersimpan.",
                lambda: st.session_state.pop(f"master_mode_{tab}", None),
            )
    st.button(
        "Tutup formulir", key=f"close_{tab}", on_click=st.session_state.pop,
        args=(f"master_mode_{tab}", None),
    )


def incoming_token():
    try:
        token = st.query_params.get("stok_masuk", "")
        return f"MTS-{UUID(hex=token).hex}" if token else None
    except ValueError:
        del st.query_params["stok_masuk"]
        return None


def incoming_form(clinic, snapshot):
    drugs = options(snapshot.records["Obat"], "id_obat")
    suppliers = options(snapshot.records["Pemasok"], "id_pemasok")
    if not drugs or not suppliers:
        st.info("Daftarkan minimal satu obat dan satu pemasok sebelum mencatat stok masuk.")
        return
    url_key = incoming_token()
    pending = clinic.pending_receipt(snapshot)
    key = url_key or (pending[0] if pending else None)
    existing = snapshot.find("Mutasi Stok", key) if key else None
    if existing:
        st.success("Stok masuk tercatat.")
        drug = drugs.get(existing["id_obat"])
        supplier = suppliers.get(existing["id_pemasok"])
        st.write("**Obat**", drug_name(drug) if drug else existing["id_obat"])
        st.write("**Pemasok**", supplier_name(supplier) if supplier else existing["id_pemasok"])
        st.write("**Jumlah diterima**", existing["jumlah"])
        st.write("**Waktu mutasi**", date_label(existing["waktu_mutasi"]))
        if st.button("Catat transaksi stok masuk baru"):
            if url_key:
                del st.query_params["stok_masuk"]
            st.rerun()
        return
    if key:
        st.info(f"Periksa atau ulangi transaksi {key} dengan data yang sama.")
    draft = st.session_state.get("incoming_draft", {}).get(key)
    if not draft and pending and pending[0] == key:
        draft = pending[1]
    st.caption("Waktu mutasi dicatat otomatis dalam WIB saat transaksi disimpan.")
    with st.form(f"incoming_{key}"):
        drug = select(
            "Obat", drugs, drug_name, key=f"incoming_drug_{key}",
            index=list(drugs).index(draft[0]) if draft and draft[0] in drugs else None,
        )
        supplier = select(
            "Pemasok", suppliers, supplier_name, key=f"incoming_supplier_{key}",
            index=list(suppliers).index(draft[1]) if draft and draft[1] in suppliers else None,
        )
        amount = st.text_input("Jumlah masuk", value=str(draft[2]) if draft else "1", key=f"incoming_amount_{key}")
        if st.form_submit_button("Catat stok masuk", type="primary"):
            if drug is None or supplier is None:
                st.error("Pilih obat dan pemasok.")
                return
            try:
                amount = quantity(amount, "Jumlah masuk")
            except ValueError as error:
                st.error(str(error))
                return
            operation_id = key or new_id("MTS")
            save(
                lambda: clinic.receive_stock(operation_id, drug, supplier, amount),
                lambda changed: "Stok masuk tercatat." if changed else "Transaksi ini sudah tercatat.",
                lambda: remember_receipt(operation_id),
                retry_hint="Periksa bukti penerimaan atau ulangi transaksi ini dengan data yang sama.",
                on_unconfirmed=lambda: remember_receipt(operation_id, (drug, supplier, amount)),
            )


def remember_receipt(operation_id, draft=None):
    st.query_params["stok_masuk"] = operation_id.removeprefix("MTS-")
    if draft is None:
        st.session_state.pop("incoming_draft", None)
    else:
        st.session_state["incoming_draft"] = {operation_id: draft}


def inventory_page(clinic, snapshot):
    drugs, suppliers, incoming = st.tabs(
        ["Obat", "Pemasok", "Stok Masuk"], default=st.session_state.get("inventory_default", "Obat"),
    )
    with drugs:
        master_form(snapshot, "Obat", drug_name, clinic.save_drug)
    with suppliers:
        master_form(snapshot, "Pemasok", supplier_name, clinic.save_supplier)
    with incoming:
        st.subheader("Riwayat stok masuk")
        active = st.session_state.get("active_visit")
        if active and st.session_state.get("inventory_default") == "Stok Masuk":
            st.button(
                "Kembali ke Kunjungan", on_click=go_to, args=("Kunjungan", active),
                kwargs={"visit_filter": "Aktif", "review": True},
            )
        drugs_by_id = {row["id_obat"]: row["nama_obat"] for row in snapshot.records["Obat"]}
        suppliers_by_id = {row["id_pemasok"]: row["nama_pemasok"] for row in snapshot.records["Pemasok"]}
        table([{
            "Waktu": date_label(row["waktu_mutasi"]),
            "Obat": drugs_by_id.get(row["id_obat"], row["id_obat"]),
            "Pemasok": suppliers_by_id.get(row["id_pemasok"], row["id_pemasok"]),
            "Jumlah": row["jumlah"],
        } for row in reversed(snapshot.records["Mutasi Stok"]) if row["jenis_mutasi"] == INCOMING],
            "Belum ada stok masuk.")
        st.button("+ Catat Stok Masuk", on_click=st.session_state.update, kwargs={"incoming_open": True})
        if (
            st.session_state.get("incoming_open") or st.session_state.get("inventory_default") == "Stok Masuk"
            or incoming_token() or clinic.pending_receipt(snapshot)
        ):
            with st.container(width=620):
                incoming_form(clinic, snapshot)


def payment_page(clinic, snapshot):
    visits = sorted(snapshot.records["Kunjungan"], key=visit_order)
    bills = visit_bills(snapshot)
    if st.session_state.pop("show_paid_visit", False):
        st.session_state["payment_filter"] = "Semua"
    scope = st.radio("Tampilkan kunjungan", (UNPAID, "Semua"), horizontal=True, key="payment_filter")
    filtered = scope == UNPAID
    shown = [visit for visit in visits if not filtered or bills[visit["id_kunjungan"]].status == UNPAID]
    grid = st.grid(2, min_column_width=380, gap="medium", vertical_alignment="top", key="pembayaran")
    with grid.cell():
        st.subheader("Daftar tagihan")
        if shown:
            with st.container(height=480, border=False, key="payment_bill_list"):
                visit_list(snapshot, shown, bills, "Pembayaran", show_amount=True)
        else:
            st.info("Tidak ada kunjungan dengan pembayaran terbuka." if filtered else "Belum ada kunjungan.")
    with grid.cell():
        st.subheader("Rincian tagihan")
        visit_id = st.session_state.get("active_visit")
        visit = next((row for row in shown if row["id_kunjungan"] == visit_id), None)
        if visit:
            payment_detail(clinic, snapshot, visit, bills[visit_id])
        else:
            st.info("Buka tagihan dari daftar. Gunakan Semua untuk melihat status tagihan lainnya.")


def payment_detail(clinic, snapshot, visit, bill):
    visit_id = visit["id_kunjungan"]
    visit_identity(snapshot, visit)
    st.button(
        "Kembali ke Kunjungan", on_click=go_to, args=("Kunjungan", visit_id),
        kwargs={"visit_filter": "Selesai" if visit["status_kunjungan"] == DONE else "Aktif"},
    )
    st.write("**Biaya pasien**", rupiah(bill.amount))
    st.write("**Status pembayaran**", bill.status)
    if bill.note:
        st.write("**Keterangan biaya**", bill.note)
    if bill.legacy_payment:
        st.caption(bill.legacy_payment)
    if bill.status == FEE_NOT_RECORDED:
        if visit["status_kunjungan"] == WAITING:
            st.info("Isi biaya melalui menu Pemeriksaan sebelum mencatat pembayaran.")
        else:
            st.info("Kunjungan sudah selesai dan biaya belum tercatat. Pembayaran tidak dapat dicatat.")
        return
    if bill.status == NO_CHARGE:
        st.info("Pembayaran tidak diperlukan.")
        return
    if bill.status == PAID:
        st.write("**Metode pembayaran**", bill.method or "Belum dicatat")
        return
    with st.form(f"payment_{visit_id}", width=620):
        method = st.selectbox("Metode pembayaran", METHODS, index=None, placeholder="Pilih Tunai atau QRIS")
        st.caption("Pilih Tunai atau QRIS untuk mencatat status Sudah Bayar.")
        if st.form_submit_button("Simpan pembayaran", type="primary"):
            if method is None:
                st.error("Pilih Tunai atau QRIS terlebih dahulu.")
            else:
                save(
                    lambda: clinic.save_payment(visit_id, method, PAID), "Pembayaran tercatat.",
                    lambda: st.session_state.update(show_paid_visit=True),
                )


def reports_page(clinic, snapshot):
    today = now().date()
    with st.container(horizontal=True):
        start = st.date_input("Dari tanggal", value=today.replace(day=1), format="DD/MM/YYYY", width=240)
        end = st.date_input("Sampai tanggal", value=today, format="DD/MM/YYYY", width=240)
    if start > end:
        st.error("Tanggal akhir harus sama dengan atau setelah tanggal awal.")
        return
    names = ("Kunjungan pasien", "Pemakaian dan stok obat", "Pembayaran")
    descriptions = (
        "Periode memakai waktu pendaftaran kunjungan (WIB).",
        "Periode memakai waktu mutasi (WIB). Stok tersedia saat ini menampilkan saldo terbaru.",
        "Periode memakai tanggal kunjungan (WIB). Total penerimaan hanya mencakup tagihan yang sudah dibayar.",
    )
    data, skipped = reports(snapshot, start, end)
    movements, _ = in_period(snapshot.records["Mutasi Stok"], "waktu_mutasi", start, end)
    for index, tab in enumerate(st.tabs(names)):
        with tab:
            st.caption(descriptions[index])
            if skipped[index]:
                st.warning(f"{skipped[index]} baris dilewati karena tanggal kosong atau tidak dapat dibaca.")
            rows = data[index]
            if rows:
                name = names[index].lower().replace(" ", "-")
                st.download_button(
                    "Unduh CSV", csv_bytes(rows), f"{name}-{start}-{end}.csv", "text/csv",
                    key=f"download_{index}", on_click="ignore",
                )
            if index == 1 and rows and not movements:
                st.info("Tidak ada mutasi obat pada periode ini. Saldo terkini tetap ditampilkan.")
            shown = rows
            if index == 2:
                receipts = [row for row in rows if row["Penerimaan (Rp)"] > 0]
                st.metric("Total penerimaan", rupiah(sum(row["Penerimaan (Rp)"] for row in receipts)))
                with st.expander("Rincian penerimaan"):
                    table([{
                        "Pasien": row["Pasien"], "Waktu daftar": row["Waktu daftar"], "Penjaminan": row["Penjaminan"],
                        "Metode pembayaran": row["Metode pembayaran"], "Penerimaan": rupiah(row["Penerimaan (Rp)"]),
                    } for row in receipts], "Belum ada pembayaran yang tercatat pada periode ini.")
                shown = [{
                    **row, "Biaya pasien (Rp)": rupiah(row["Biaya pasien (Rp)"]),
                    "Penerimaan (Rp)": rupiah(row["Penerimaan (Rp)"]),
                } for row in rows]
            table(shown, "Tidak ada data untuk ditampilkan pada periode ini.")


PAGES = {
    "Dashboard": dashboard,
    "Pasien": patients_page,
    "Kunjungan": visits_page,
    "Pemeriksaan": exams_page,
    "Obat dan Pemasok": inventory_page,
    "Pembayaran": payment_page,
    "Laporan": reports_page,
}


def main():
    st.set_page_config(page_title="Sistem Informasi Manajemen Klinik Dr. Cempaka", layout="wide")
    st.html(Path(__file__).with_name(".streamlit") / "widgets.css")
    st.sidebar.title("Klinik Dr. Cempaka")
    page = st.sidebar.radio("Menu", list(PAGES), key="menu")
    if page != "Kunjungan":
        st.title(page)
    try:
        spreadsheet_id, service_account = sheets_config()
        with st.spinner("Membaca data Google Sheets…"):
            clinic = connect(spreadsheet_id, service_account)
            snapshot = clinic.read()
    except READ_ERRORS:
        st.error("Gagal membaca Google Sheets. Periksa koneksi, ID spreadsheet, dan akses Editor, lalu coba lagi.")
        st.button("Muat ulang data")
        return
    except ValueError as error:
        st.error(str(error))
        return

    notice = st.session_state.pop("notice", None)
    if notice:
        st.success(notice)
    try:
        PAGES[page](clinic, snapshot)
    except ValueError as error:
        st.error(str(error))
    except InvalidOperation:
        st.error("Periksa format angka biaya dan jumlah pada tab Pemeriksaan dan Mutasi Stok.")


if __name__ == "__main__":
    main()
