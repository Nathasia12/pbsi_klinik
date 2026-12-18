from dataclasses import dataclass, field


COLUMNS = {
    "Pasien": ("id_pasien", "nik", "nama_pasien", "tanggal_lahir", "kontak", "alamat"),
    "Kunjungan": (
        "id_kunjungan", "id_pasien", "waktu_daftar", "jenis_pasien", "status_kunjungan",
        "metode_pembayaran", "status_pembayaran", "jenis_penjaminan",
    ),
    "Pemeriksaan": (
        "id_pemeriksaan", "id_kunjungan", "keluhan", "diagnosis", "biaya_pasien", "keterangan_biaya",
    ),
    "Detail Resep": ("id_detail_resep", "id_pemeriksaan", "id_obat", "jumlah", "aturan_pakai"),
    "Obat": ("id_obat", "nama_obat", "satuan", "stok_tersedia"),
    "Pemasok": ("id_pemasok", "nama_pemasok", "kontak"),
    "Mutasi Stok": (
        "id_mutasi", "id_obat", "id_kunjungan", "id_pemasok", "waktu_mutasi", "jenis_mutasi", "jumlah",
    ),
}

NEW_HEADER_CELLS = {"Kunjungan": "H1", "Pemeriksaan": "F1"}


@dataclass
class Record:
    row_index: int
    values: dict

    def __getitem__(self, column):
        return self.values[column]


@dataclass
class Snapshot:
    sheets: dict
    records: dict
    transaction_names: dict = field(default_factory=dict)

    def find(self, tab, key):
        id_column = COLUMNS[tab][0]
        return next((row for row in self.records[tab] if row[id_column] == key), None)

    def require(self, tab, key):
        row = self.find(tab, key)
        if row is None:
            raise ValueError(f"Pilih referensi yang terdaftar di tab {tab}.")
        return row


def cell(value):
    if value == "":
        return {}
    field = "stringValue" if isinstance(value, str) else "numberValue"
    return {"userEnteredValue": {field: value}}


class SheetReadError(Exception):
    pass


class Sheets:
    def __init__(self, spreadsheet, connection_errors=()):
        self.spreadsheet = spreadsheet
        self.connection_errors = connection_errors

    def read(self):
        try:
            return self._read()
        except self.connection_errors as error:
            raise SheetReadError from error

    def _read(self):
        metadata = self.spreadsheet.fetch_sheet_metadata(
            params={"fields": "sheets(properties(sheetId,title)),namedRanges(namedRangeId,name)"},
        )
        worksheets = {
            sheet["properties"]["title"]: sheet["properties"]["sheetId"] for sheet in metadata["sheets"]
        }
        missing = COLUMNS.keys() - worksheets.keys()
        if missing:
            raise ValueError(f"Buat tab Google Sheets berikut: {', '.join(sorted(missing))}.")
        result = self.spreadsheet.values_batch_get(
            [f"'{tab}'" for tab in COLUMNS], params={"valueRenderOption": "UNFORMATTED_VALUE"}
        )
        records = {}
        missing_headers = []
        for tab, data in zip(COLUMNS, result["valueRanges"], strict=True):
            columns = COLUMNS[tab]
            values = data.get("values", [])
            if tab in NEW_HEADER_CELLS and values and tuple(values[0]) == columns[:-1]:
                missing_headers.append(f"{tab}!{NEW_HEADER_CELLS[tab]} = {columns[-1]}")
                continue
            if not values or tuple(values[0]) != columns:
                expected = ", ".join(columns)
                raise ValueError(f"Periksa header baris 1 tab {tab}. Urutan yang diperlukan: {expected}.")
            rows = []
            ids = set()
            for index, row in enumerate(values[1:], start=1):
                if not any(value != "" for value in row):
                    continue
                key = row[0]
                if not isinstance(key, str) or not key.strip() or key in ids:
                    raise ValueError(f"Periksa ID kosong, duplikat, atau bukan teks di tab {tab}, baris {index + 1}.")
                ids.add(key)
                padded = [*row, *([""] * (len(columns) - len(row)))]
                rows.append(Record(index, dict(zip(columns, padded))))
            records[tab] = rows
        if missing_headers:
            raise ValueError(
                "Lengkapi header di Google Sheets pada sel yang masih kosong: "
                + ", ".join(missing_headers) + ". Biarkan baris data lama apa adanya."
            )
        transaction_names = {
            row["namedRangeId"]: row["name"] for row in metadata.get("namedRanges", [])
            if row["name"].startswith("PBSI_TX_")
        }
        return Snapshot(worksheets, records, transaction_names)

    @staticmethod
    def append(snapshot, tab, rows):
        return {"appendCells": {
            "sheetId": snapshot.sheets[tab],
            "rows": [{"values": [cell(value) for value in row]} for row in rows],
            "fields": "userEnteredValue",
        }}

    @staticmethod
    def update(snapshot, tab, index, column, values):
        return {"updateCells": {
            "start": {"sheetId": snapshot.sheets[tab], "rowIndex": index, "columnIndex": column},
            "rows": [{"values": [cell(value) for value in values]}],
            "fields": "userEnteredValue",
        }}

    @staticmethod
    def guard(snapshot, key, completion_day=None):
        # A repeated namedRangeId invalidates the whole batch, even if both requests reach Google.
        name = f"PBSI_TX_{key}"
        if completion_day:
            name += f"_{completion_day:%Y%m%d}"
        return {"addNamedRange": {"namedRange": {
            "namedRangeId": key,
            "name": name,
            "range": {
                "sheetId": snapshot.sheets["Mutasi Stok"],
                "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 1,
            },
        }}}

    def commit(self, requests):
        self.spreadsheet.batch_update({"requests": requests})
