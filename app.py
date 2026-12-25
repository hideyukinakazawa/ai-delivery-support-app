import os
import sqlite3
import re
import tempfile
from contextlib import contextmanager, ExitStack
import unicodedata
from time import monotonic
from uuid import uuid4

import pandas as pd
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import gspread
import requests
import streamlit as st
import history_store
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow


HOME_LIST = "ご自宅配送リスト"
SHIPPING = "送り状発行用データ（パスワード解除済み）"
LETTERS = "お手紙（Word）"
YAMATO = "ヤマト送り状（PDF）"
BUILDING = "アパートマンション名"
DATE = "受付日・QC完了品配送日"
NUMBER = "修理No・デヂエNo・お預かりNO"
EXCEL_FIELDS = ("郵便番号", "電話番号", "住所", BUILDING)


def compact(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value)))


def normalize_number(value):
    return compact(value).upper().rstrip(".")


def digits(value):
    return re.sub(r"\D", "", compact(value))


def date_string(value):
    text = compact(value)
    match = re.match(r"(\d{4})[年./-](\d{1,2})[月./-](\d{1,2})", text)
    if match:
        try:
            return datetime(*map(int, match.groups())).date().isoformat()
        except ValueError:
            return text
    return text


def split_address(value):
    lines = [compact(line) for line in value.splitlines() if compact(line)]
    phone = ""
    if lines and re.fullmatch(r"(?:TEL[.:]?|電話番号:?)?0[\d()ー‐―-]+", lines[-1], re.I):
        if len(digits(lines[-1])) in (10, 11):
            phone = digits(lines.pop())
    return (lines[0] if lines else "", "".join(lines[1:]), phone)


def parse_excel(file_obj, *, home_list=False):
    df = pd.read_excel(file_obj, dtype=str, keep_default_na=False)
    df.columns = [str(c).split("\n")[0].strip().rstrip("★") for c in df.columns]
    pos, expected = (2, "修理NO") if home_list else (32, "デヂエNO")
    if len(df.columns) <= pos or normalize_number(df.columns[pos]) != expected:
        raise ValueError("C列「修理No」を確認してください。" if home_list else "AG列「デヂエNo」を確認してください。")
    records = []
    for i, row in df.iterrows():
        if not any(str(v).strip() for v in row):
            continue
        if not home_list and compact(row.get("お客様管理番号", "")) == "サンプル行":
            continue
        record = {NUMBER: normalize_number(row.iloc[pos]), "位置": f"{i + 2}行目"}
        if home_list:
            address, building, phone = split_address(row.get("住所", ""))
            record.update({"住所": address, BUILDING: building, "電話番号": phone,
                           "郵便番号": digits(row.get("郵便番号", "")),
                           "氏名": compact(row.get("お名前", "")),
                           DATE: date_string(row.get("QC完了品配送日", ""))})
        else:
            record.update({"住所": compact(row.get("お届け先住所", "")),
                           BUILDING: compact(row.get("お届け先住所（アパートマンション名）",
                                                      row.get("お届け先住所(アパートマンション名)", ""))),
                           "電話番号": digits(row.get("お届け先電話番号", "")),
                           "郵便番号": digits(row.get("お届け先郵便番号", "")),
                           "氏名": compact(row.get("お届け先名", ""))})
        records.append(record)
    if not records:
        raise ValueError("照合できるデータ行がありません。")
    return records


def parse_yamato(files):
    import pdfplumber
    pages = []
    for upload in files:
        upload.seek(0)
        with pdfplumber.open(upload) as pdf:
            for number, page in enumerate(pdf.pages, 1):
                text = compact(page.extract_text() or "")
                dates = re.findall(r"受付日[:：]?(\d{4}[年./-]\d{1,2}[月./-]\d{1,2})", text)
                pages.append((f"{upload.name} p.{number}", {date_string(v) for v in dates}))
    return pages


@contextmanager
def word_session(report):
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        if report:
            report("Wordの起動")
        word = win32com.client.DispatchEx("Word.Application")
        try:
            word.AutomationSecurity = 3
            yield word
        finally:
            word.Quit(False)
    finally:
        pythoncom.CoUninitialize()


def read_document(upload, report=None, word=None):
    if Path(upload.name).suffix.lower() == ".doc":
        if word is None:
            with word_session(report) as session:
                return read_document(upload, report, session)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "letter.doc"
            path.write_bytes(upload.getvalue())
            if report:
                report("文書を開く")
            doc = word.Documents.Open(str(path), ReadOnly=True, AddToRecentFiles=False)
            try:
                if report:
                    report("本文・ヘッダー等の抽出")
                parts = [doc.Content.Text]
                for story in doc.StoryRanges:
                    if story.StoryType in (5, 6, 7, 8, 9, 10, 11):
                        while story is not None:
                            parts.append(story.Text)
                            story = story.NextStoryRange
                return "\n".join(parts)
            finally:
                doc.Close(False)

    from zipfile import ZipFile
    from xml.etree import ElementTree as ET
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    parts = []
    with ZipFile(upload) as archive:
        for name in archive.namelist():
            if re.fullmatch(r"word/(document|header\d*|footer\d*)\.xml", name):
                for _, element in ET.iterparse(archive.open(name)):
                    if element.tag == ns + "t":
                        parts.append(element.text or "")
                    elif element.tag in (ns + "p", ns + "tab", ns + "br"):
                        parts.append("\n")
    return "".join(parts)


def letter_records(text, filename):
    text = unicodedata.normalize("NFKC", text).replace("\x07", " ")
    matches = re.finditer(
        r"お\s*預\s*か\s*り\s*(?:N\s*O\.?|番号)\s*[:#]?\s*"
        r"([0-9A-Za-z_-]*[0-9][0-9A-Za-z_-]*)", text, re.I)
    records = []
    for match in matches:
        name = re.search(r"([^\r\n様]+)様[\s【(「\[]*$", text[:match.start()])
        records.append({NUMBER: normalize_number(match[1]),
                        "氏名": compact(name[1]) if name else "", "位置": filename})
    return records or [{NUMBER: "", "氏名": "", "位置": filename}]


def parse_documents(files, report=None):
    records = []
    with ExitStack() as stack:
        word = None
        for upload in files:
            if word is None and Path(upload.name).suffix.lower() == ".doc":
                word = stack.enter_context(word_session(report))
            text = read_document(upload, report, word)
            if report:
                report("お預かりNOと氏名の抽出")
            records.extend(letter_records(text, upload.name))
    return records


def compare(sources, pages=None):
    ignored = set(filter(None, (os.getenv("DELIVERY_IGNORE_NUMBER", "").strip(),)))
    conditional = os.getenv("DELIVERY_OPTIONAL_LETTER_NUMBER", "").strip()
    if conditional and LETTERS in sources and not any(r[NUMBER] == conditional for r in sources[LETTERS]):
        ignored.add(conditional)
    sources = {label: [r for r in rows if r[NUMBER] not in ignored]
               for label, rows in sources.items()}
    errors = []
    def issue(field, key, values):
        errors.append({"対象項目": field, "照合番号": key, **values})

    if pages is not None and sources.get(HOME_LIST):
        # A PDF may contain several copies of the same label. Compare batch dates.
        dates = set()
        for page, found in pages:
            dates.update(found)
            if not found:
                issue(DATE, "", {YAMATO: f"{page} 受付日を読取不可"})
        home_dates = {r[DATE] for r in sources[HOME_LIST]}
        if not pages or (dates and dates != home_dates) or "" in home_dates:
            issue(DATE, "", {YAMATO: "、".join(sorted(dates)) or "読取不可",
                             HOME_LIST: "、".join(sorted(d or "空欄" for d in home_dates))})

    if len(sources) < 2:
        return errors
    grouped = {}
    for label, rows in sources.items():
        for row in rows:
            key = row[NUMBER]
            if not key:
                issue(NUMBER, "", {label: row["位置"] + " 番号なし"})
                continue
            grouped.setdefault(key, {}).setdefault(label, []).append(row)
    for key, present in grouped.items():
        if len(present) != len(sources):
            issue(NUMBER, key, {label: "あり" if label in present else "該当なし"
                                for label in sources})
        for field in (*EXCEL_FIELDS, "氏名"):
            values = {label: {row[field] for row in rows}
                      for label, rows in present.items() if field in rows[0]}
            if len(values) < 2:
                continue
            distinct = set.union(*values.values())
            if len(distinct) > 1 or ("" in distinct and field != BUILDING):
                issue(field, key, {label: "、".join(sorted(v or "空欄" for v in items))
                                   for label, items in values.items()})
    return errors


class CheckProgress:
    def __init__(self, st, signature):
        self.st = st
        self.total = len(signature)
        self.done = 0
        self.bar = st.progress(0)
        self.path = Path(tempfile.gettempdir()) / "delivery_check.log"
        self.run = uuid4().hex[:8]
        self.task = "相互チェック"
        self.start = monotonic()
        self.report("開始")

    def report(self, message, finished=False):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        status = f"{self.done}/{self.total}件 読込済み ｜ {self.task} ｜ {message}"
        if self.path:
            try:
                with self.path.open("a", encoding="utf-8") as log:
                    log.write(f"{stamp} [{self.run}] {status}\n")
            except OSError:
                self.path = None
                self.st.warning("ログファイルに書き込めませんでした。")
        self.bar.progress(1.0 if finished else self.done / (self.total + 1), text=status)

    def track(self, uploads):
        for upload in uploads:
            self.task = f"{self.done + 1}件目 {upload.name!s}".replace("\n", " ").replace("\r", " ")
            started = monotonic()
            self.report("読み込み開始")
            yield upload
            self.done += 1
            self.report(f"読み込み完了 ({monotonic() - started:.1f}秒)")

    def fail(self, exc):
        self.report(f"エラーで中断 ({type(exc).__name__})")


def render_delivery_check(st):
    st.caption("完了後は「発送日当日」のWチェックにチェックを入れてください。")
    left, right = st.columns(2)
    files = {}
    for label, types, multiple in [
        (YAMATO, ["pdf"], True),
        (LETTERS, ["docx", "doc", "docm"], True),
        (HOME_LIST, ["xlsx", "xls"], False),
        (SHIPPING, ["xlsx", "xls"], False),
    ]:
        column = left if multiple else right
        upload = column.file_uploader(label, type=types, accept_multiple_files=multiple,
                                      key="delivery_check_" + label)
        if upload:
            files[label] = upload

    signature = tuple(f.file_id for group in files.values()
                      for f in (group if isinstance(group, list) else [group]))
    key = "delivery_check_result_v3"
    if st.session_state.get(key, (None,))[0] != signature:
        st.session_state.pop(key, None)
    if st.button("相互チェックを実行", type="primary", disabled=len(files) < 2):
        st.session_state.pop(key, None)
        if YAMATO in files and HOME_LIST not in files:
            st.error("受付日の照合にはご自宅配送リストが必要です。")
            return
        sources = {}
        pages = None
        progress = CheckProgress(st, signature)
        with st.spinner("照合中…"):
            for label, upload in files.items():
                try:
                    if label == YAMATO:
                        pages = parse_yamato(progress.track(upload))
                        continue
                    if label == LETTERS:
                        started = monotonic()
                        sources[LETTERS] = parse_documents(progress.track(upload), progress.report)
                        progress.task = "お手紙の読み込み"
                        progress.report(f"{len(upload)}ファイル完了 ({monotonic() - started:.1f}秒)")
                        continue
                    for book in progress.track([upload]):
                        sources[label] = parse_excel(book, home_list=label == HOME_LIST)
                except ImportError as exc:
                    progress.fail(exc)
                    st.error(
                        f"{label} の読み込みに必要なライブラリを利用できません。"
                        "アプリを終了し、AI配送アプリ(モック).bat から起動し直してください。"
                        "解消しない場合は setup_delivery_check.bat を実行してエラーを確認してください。"
                        f"（{exc}）"
                    )
                    return
                except Exception as exc:
                    progress.fail(exc)
                    st.error(f"{label} を読み込めませんでした。{exc}")
                    return
            counts = "　".join(f"{name} {len(rows)}件" for name, rows in sources.items())
            try:
                progress.task = "指定項目の照合"
                progress.report("開始")
                if pages is not None:
                    counts += f"　{YAMATO} {len(pages)}ページ"
                errors = compare(sources, pages)
            except Exception as exc:
                progress.fail(exc)
                st.error(f"{progress.task}に失敗しました。{exc}")
                return
            st.session_state[key] = signature, counts, errors
            progress.task = "相互チェック"
            progress.report(f"完了 要確認 {len(errors)}件 ({monotonic() - progress.start:.1f}秒)", finished=True)

    if key in st.session_state:
        _, counts, errors = st.session_state[key]
        st.caption(counts)
        if errors:
            st.error(f"差分・不足・要確認が {len(errors)} 件あります。")
            frame = pd.DataFrame(errors)
            st.dataframe(frame, hide_index=True, use_container_width=True)
            st.download_button("エラー結果をCSVでダウンロード",
                               frame.to_csv(index=False).encode("utf-8-sig"),
                               "check_errors.csv", "text/csv")
        else:
            st.success("読み取ったデータに差分・不足はありません。")


GOOGLE_SHEETS_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
]
MOCK_OPERATOR = "mock-user"

CASE_HEADERS = [
    "case_id",
    "shipping_date",
    "case_status",
    "created_at",
    "updated_at",
    "closed_at",
]

ITEMS = {
    "day_before": [
        "社内修理BOXを見て、依頼シートと実際の修理品の一致を確認",
        "BOX2修理品のメールをRe:lationで確認し、担当案件へ返信",
        "BOX3修理品の配送日時を確認",
    ],
    "shipping_day": [
        "イレギュラー対応の確認（同梱・新品交換・同時回収など）",
        "ご自宅配送リストの情報に抜け漏れがないか確認",
        "倉庫会社との共有シートにヤマト送り状No.を入力",
        "送り状発行データにお届け予定日時を入力",
        "送り状発行データをヤマトのシステムへインポートし、エラーを確認",
        "ERPの共有欄とERPの合計金額が一致しているか確認",
        "StreamlitでWチェック（発行用データ・配送リスト・お手紙・ヤマト送り状）",
        "イレギュラー対応はチームリーダーまたは上司に確認",
        "修理IDと一致した修理品が段ボール箱に詰められているか確認",
        "お手紙をクリアファイルに人数分入れる",
        "発送日当日に倉庫会社宛ての発送完了連絡を送信",
    ],
    "relation": [
        "配送伝票番号を修理アプリに入力し、作業ステータスを「完了」に変更",
        "BOX管理表で連絡方法が「電話」または「メール」か確認",
        "Re:lationでやり取りをメールアドレスから検索",
        "メール送信前にお客様名・送り状番号を確認",
    ],
    "smaregi": [
        "登録時に代引きで「金券（釣りなし）」を選択",
        "銀行振込では「現金預り」を選択",
        "翌月1日以降に到着する修理品は、1日以降にスマレジ登録を行う",
        "倉庫会社担当者からのメールに返信し作業完了",
        "同時回収品が発送日から2週間以内に届いているか確認",
    ],
}

PHASE_COUNTS = {
    phase: len(labels)
    for phase, labels in ITEMS.items()
}

PHASE_NAMES = {
    "day_before": "発送日前日",
    "shipping_day": "発送日当日",
    "relation": "Re:lation連絡（2営業日後）",
    "smaregi": "スマレジ登録（2営業日後）",
}

def are_phase_checks_complete(phase: str, total_checks: int) -> bool:
    """指定フェーズの全項目がチェック済みかを返す。"""
    return all(
        st.session_state.get(f"{phase}_check_{i}", False)
        for i in range(1, total_checks + 1)
    )

def get_worksheet(sheet_name: str):
    """既存のローカルOAuth設定で接続する。"""
    spreadsheet_id = os.getenv("MOCK_HISTORY_SPREADSHEET_ID")
    oauth_client_file = os.getenv("GOOGLE_OAUTH_CLIENT_FILE")

    if not spreadsheet_id or not oauth_client_file:
        raise RuntimeError("Google Sheetsのローカル設定が未完了です。")

    client_path = Path(oauth_client_file)

    if not client_path.exists():
        raise RuntimeError(
            "Google OAuthクライアント設定ファイルが見つかりません。"
        )

    token_dir = (
        Path(os.getenv("LOCALAPPDATA", Path.home()))
        / "ai_delivery_support_app"
    )
    token_dir.mkdir(parents=True, exist_ok=True)
    token_path = token_dir / "google_token.json"

    credentials = None

    if token_path.exists():
        credentials = Credentials.from_authorized_user_file(
            str(token_path),
            GOOGLE_SHEETS_SCOPES,
        )

    if credentials and credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())

    if not credentials or not credentials.valid:
        flow = InstalledAppFlow.from_client_secrets_file(
            str(client_path),
            GOOGLE_SHEETS_SCOPES,
        )
        credentials = flow.run_local_server(port=0)

        token_path.write_text(
            credentials.to_json(),
            encoding="utf-8",
        )

    client = gspread.authorize(credentials)
    spreadsheet = client.open_by_key(spreadsheet_id)
    return spreadsheet.worksheet(sheet_name)


def get_history_worksheet():
    return get_worksheet("作業履歴")


def get_cases_worksheet():
    return get_worksheet("案件一覧")


def checked_rows(worksheet, headers):
    """見出しを確認してからデータ行を返す。"""
    rows = worksheet.get_all_values()

    if not rows or rows[0][:len(headers)] != headers:
        raise ValueError("シートの見出しが想定と異なります。")

    return rows[1:]

def visible_cases(cases):
    """未クローズ全件と、最新のクローズ済み10件を返す。"""
    def closed_timestamp(case):
        try:
            value = datetime.fromisoformat(
                case.get("closed_at") or ""
            )
            if value.tzinfo is None:
                value = value.replace(
                    tzinfo=ZoneInfo("Asia/Tokyo")
                )
            return value.timestamp()
        except (ValueError, TypeError, OverflowError, OSError):
            # 日時が空欄・不正な案件は最後に並べる
            return float("-inf")

    active = [
        case for case in cases
        if case["case_status"] != "クローズ"
    ]
    closed = [
        case for case in cases
        if case["case_status"] == "クローズ"
    ]

    closed.sort(key=closed_timestamp, reverse=True)
    return active + closed[:10]

def load_cases():
    rows = checked_rows(get_cases_worksheet(), CASE_HEADERS)
    return [
        dict(zip(CASE_HEADERS, row + [""] * (6 - len(row))))
        for row in rows
        if row and row[0]
    ]


def save_case(case_id: str, shipping_date: str) -> bool:
    """案件を保存する。同じIDでの再試行は再追加しない。"""
    try:
        worksheet = get_cases_worksheet()
        checked_rows(worksheet, CASE_HEADERS)

        if case_id in worksheet.col_values(1):
            return True

        now = datetime.now(
            ZoneInfo("Asia/Tokyo")
        ).isoformat(timespec="seconds")

        worksheet.append_row(
            [case_id, shipping_date, "未着手", now, now, ""],
            value_input_option="RAW",
        )
        return True

    except Exception:
        try:
            worksheet = get_cases_worksheet()
            return case_id in worksheet.col_values(1)
        except Exception:
            return False


def update_case_status(case_id, status):
    """対象案件の状態と日時だけを更新する。"""
    worksheet = get_cases_worksheet()
    rows = checked_rows(worksheet, CASE_HEADERS)

    matches = [
        (i, row)
        for i, row in enumerate(rows, 2)
        if row and row[0] == case_id
    ]

    if len(matches) != 1:
        raise ValueError("案件IDが存在しないか、重複しています。")

    index, row = matches[0]
    row = row + [""] * (6 - len(row))

    if row[2] == "クローズ":
        if status != "クローズ":
            raise ValueError("クローズ済み案件は変更できません。")
        return

    now = datetime.now(
        ZoneInfo("Asia/Tokyo")
    ).isoformat(timespec="seconds")

    worksheet.update(
        range_name=f"C{index}:F{index}",
        values=[
            [
                status,
                row[3],
                now,
                now if status == "クローズ" else "",
            ]
        ],
        value_input_option="RAW",
    )

def progress(case_id, item=None, checked=False):
    folder = Path(os.getenv("LOCALAPPDATA", Path.home())) / "AI-Delivery-Mock"
    folder.mkdir(parents=True, exist_ok=True)
    sheet = os.getenv("MOCK_HISTORY_SPREADSHEET_ID", "")
    with closing(sqlite3.connect(folder / "checks.sqlite3")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS checks (sheet TEXT, cid TEXT, item TEXT, PRIMARY KEY(sheet,cid,item))")
        if item is None:
            return {row[0] for row in db.execute(
                "SELECT item FROM checks WHERE sheet=? AND cid=?", (sheet, case_id)
            )}
        db.execute(
            "INSERT OR IGNORE INTO checks VALUES (?,?,?)" if checked else
            "DELETE FROM checks WHERE sheet=? AND cid=? AND item=?",
            (sheet, case_id, item),
        )


def save_check(case_id, key, item):
    try:
        progress(case_id, item, st.session_state[key])
    except (OSError, sqlite3.Error):
        st.session_state[key] = not st.session_state[key]
        st.error("チェックを保存できなかったため、変更を戻しました。")


def open_case(case):
    """新形式の作業履歴から、確認済みフェーズを復元する。"""
    history_store.case_number(case["case_id"])
    records = history_store.load_history(
        get_history_worksheet()
    )

    completed_phases = {
        phase
        for phase, name in PHASE_NAMES.items()
        if any(
            record["案件ID"] == case["case_id"]
            and record["対象フェーズ"] == name
            and record["状態"] == "完了"
            for record in records
        )
    }


    saved = progress(case["case_id"])
    # 前の案件の一時状態を消す
    for key in list(st.session_state):
        if key.startswith(
            tuple(PHASE_COUNTS) + ("history_event_id_", "delivery_check_")
        ) or key in (
            "case_closed",
            "classification_result",
            "reply_draft",
            "email_body",
            "save_error",
            "progress_dirty",
            "progress_notice",
        ):
            del st.session_state[key]

    closed = case["case_status"] == "クローズ"

    for phase, count in PHASE_COUNTS.items():
        complete = closed or phase in completed_phases
        st.session_state[f"{phase}_confirmed"] = complete

        for i in range(1, count + 1):
            item = phase + ":" + ITEMS[phase][i - 1]
            st.session_state[f"{phase}_check_{i}"] = complete or item in saved

    st.session_state["active_case_id"] = case["case_id"]
    st.session_state["active_shipping_date"] = case["shipping_date"]
    st.session_state["case_closed"] = closed
    if st.query_params.get("case") != case["case_id"]:
        st.query_params["case"] = case["case_id"]

def append_history(
    phase_name: str,
    status: str,
    note: str = "",
) -> bool:
    """新形式で履歴を保存する。失敗時は画面から再試行する。"""
    try:
        return history_store.save_history(
            worksheet=get_history_worksheet(),
            case_id=st.session_state["active_case_id"],
            phase_name=phase_name,
            status=status,
            operator=MOCK_OPERATOR,
            note=note,
        )
    except ValueError as error:
        st.error(str(error))
        return False
    except Exception as error:
        st.error(
            f"履歴の保存を確認できません"
            f"（{type(error).__name__}）。"
        )
        return False


def create_reply_draft(
    preferred_date: str | None,
    preferred_time: str | None,
) -> str:
    weekdays = ["月", "火", "水", "木", "金", "土", "日"]

    if preferred_date:
        try:
            date_obj = datetime.strptime(
                preferred_date,
                "%Y-%m-%d",
            )
            delivery_date = (
                f"{date_obj.month}月{date_obj.day}日"
                f"（{weekdays[date_obj.weekday()]}）"
            )
        except ValueError:
            delivery_date = preferred_date
    else:
        delivery_date = ""

    if preferred_date and preferred_time:
        preference_text = (
            "受取希望日時につきまして、\n"
            f"【{delivery_date} {preferred_time}】を"
            "ご希望として伺っております。"
        )
    elif preferred_date:
        preference_text = (
            "受取希望日につきまして、\n"
            f"【{delivery_date}】をご希望として伺っております。"
        )
    elif preferred_time:
        preference_text = (
            "受取希望時間帯につきまして、\n"
            f"【{preferred_time}】をご希望として伺っております。"
        )
    else:
        preference_text = (
            "受取希望日時につきまして、\n"
            "内容を確認しております。"
        )

    return f"""●●様

ご返信いただきありがとうございます。
修理担当の五味でございます。

{preference_text}

配送可否を確認のうえ、発送時には改めてご案内いたします。
お品物のご到着まで今しばらくお待ちいただけますと幸いです。

引き続き何卒よろしくお願い申し上げます。

○○株式会社
五味

※土日祝日は休業日のため、ご連絡が遅くなる可能性がございます。あらかじめご了承ください。"""


@st.dialog("作業完了の確認")
def confirm_phase(phase):
    st.write(
        f"「{PHASE_NAMES[phase]}」の全項目を"
        "確認済みとして記録しますか？"
    )

    if st.button("確認して記録", key="confirm_phase_ok"):
        all_checked = are_phase_checks_complete(
            phase,
            PHASE_COUNTS[phase],
        )

        if not all_checked:
            st.error("すべての項目をチェックしてください。")
            return

        recorded = append_history(
            PHASE_NAMES[phase],
            "完了",
        )

        if not recorded:
            st.error(
                "作業履歴の保存を確認できません。"
                "時間をおいて再試行してください。"
            )
            return

        try:
            update_case_status(
                st.session_state["active_case_id"],
                "作業中",
            )
        except Exception as error:
            st.error(
                "作業履歴は記録済みですが、"
                "案件一覧の更新を確認できません"
                f"（{type(error).__name__}）。"
                "もう一度「確認して記録」を押してください。"
            )
            return

        st.session_state[f"{phase}_confirmed"] = True
        st.rerun()

@st.dialog("案件クローズの確認")
def confirm_close():
    st.write("この案件をクローズしますか？")

    if st.button("案件をクローズする", key="confirm_close_ok"):
        if st.session_state.get("save_error") or not all(
            st.session_state.get(f"{phase}_confirmed")
            for phase in ITEMS
        ):
            st.error("全フェーズの確認と保存を完了してください。")
            return

        case_id = st.session_state["active_case_id"]

        recorded = append_history(
            "スマレジ登録完了後",
            "クローズ",
        )

        if not recorded:
            st.error("履歴の保存を確認できません。再試行してください。")
            return

        try:
            update_case_status(case_id, "クローズ")
        except Exception as error:
            st.error(
                "履歴は記録済みですが、"
                "案件一覧の更新を確認できません"
                f"（{type(error).__name__}）。"
                "再試行してください。"
            )
            return

        st.query_params.pop("case", None)
        st.session_state.pop("active_case_id", None)
        st.session_state["case_notice"] = (
            f"{case_id}をクローズしました。"
        )
        st.rerun()


# ---------- アプリ画面 ----------

st.set_page_config(page_title="AI配送業務支援アプリ")

st.markdown("""
<style>
:root {
    --app-font: Meiryo, "メイリオ", sans-serif;
}

.stApp [data-testid="stMain"] {
    min-height: 0;
    overflow-y: auto;
}

/* Keep Streamlit's scroll viewport at its native size. */
@media screen and (max-resolution: 0.5dppx) {
    .stApp [data-testid="stMainBlockContainer"] { zoom: 3.5; }
}

.stApp {
    background-color: #FAF8F5;
    color: #302B27;
    font-family: var(--app-font);
}

.stApp :is(h1, h2, h3, h4, h5, h6, p, label, input, textarea, button, select,
           option, a, li, small, pre, code, th, td, summary),
.stApp input::placeholder, .stApp textarea::placeholder, .stApp input::file-selector-button {
    font-family: var(--app-font) !important;
}

.stApp :is(h1, h2, h3, h4, h5, h6) {
    color: #302B27;
}

.stApp :is(input, textarea) {
    background-color: #EDE6DD;
    color: #302B27;
}

.stApp :is(
    button[kind="primary"],
    a[kind="primary"],
    [data-testid="stBaseButton-primary"],
    [data-testid="stBaseLinkButton-primary"]
) {
    background-color: #805538;
    border-color: #805538;
    color: white;
}

.stApp :is(
    button[kind="primary"],
    a[kind="primary"],
    [data-testid="stBaseButton-primary"],
    [data-testid="stBaseLinkButton-primary"]
):not(:disabled):hover {
    background-color: #67432C;
    border-color: #67432C;
    color: white;
}
</style>
""", unsafe_allow_html=True)

# ---------- 案件一覧画面 ----------

if "active_case_id" not in st.session_state:
    st.subheader("案件一覧")

    if "case_notice" in st.session_state:
        st.success(st.session_state.pop("case_notice"))

    try:
        cases = visible_cases(load_cases())
    except Exception as error:
        response = getattr(error, "response", None)
        status_code = getattr(response, "status_code", None)

        detail = type(error).__name__

        if status_code is not None:
            detail += f" / HTTP {status_code}"

        st.error(
            f"案件一覧を読めません（{detail}）。"
            "接続設定と見出しを確認してください。"
        )
        st.stop()

    if cases:
        mapping = {
            case["case_id"]: case
            for case in cases
        }

        resume = st.query_params.get("case")
        if resume in mapping:
            try:
                open_case(mapping[resume])
            except Exception as error:
                st.error(f"案件を復元できません（{type(error).__name__}）。")
            else:
                st.rerun()

        selected = st.selectbox(
            "再開する案件",
            list(mapping),
            format_func=lambda cid: (
                f"{cid} ｜ "
                f"{mapping[cid]['shipping_date']} ｜ "
                f"{mapping[cid]['case_status']}"
            ),
        )

        if st.button("選択した案件を開く", type="primary"):
            try:
                open_case(mapping[selected])
                st.rerun()
            except Exception as error:
                st.error(
                    f"案件を開けません（{type(error).__name__}）。"
                    "作業履歴シートの見出しと案件IDを確認してください。。"
                )
    else:
        st.info("保存済み案件はありません。")

    with st.expander("新しい案件を作成"):    
        pending = st.session_state.get("pending_new_case")

        default_date = (
            datetime.strptime(
                pending["shipping_date"], "%Y-%m-%d"
            ).date()
            if pending
            else datetime.now(ZoneInfo("Asia/Tokyo")).date()
        )

        with st.form("new_case_form"):
            shipping_date = st.date_input(
                "発送予定日",
                value=default_date,
                disabled=pending is not None,
            )
            submitted = st.form_submit_button("案件を保存")

        if submitted:
            saved = False

            try:
                if pending is None:
                    date_text = shipping_date.isoformat()
                    all_cases = load_cases()

                    pending = {
                        "case_id": history_store.make_case_id(
                            date_text,
                            [case["case_id"] for case in all_cases],
                        ),
                        "shipping_date": date_text,
                    }
                    st.session_state["pending_new_case"] = pending

                saved = save_case(
                    pending["case_id"],
                    pending["shipping_date"],
                )

            except ValueError as error:
                st.error(str(error))
            except Exception as error:
                st.error(
                    f"案件保存の処理を確認できません"
                    f"（{type(error).__name__}）。"
                )

            if saved:
                st.session_state.pop("pending_new_case", None)
                st.session_state["case_notice"] = (
                    "保存しました。"
                    "一覧から案件を選んで開いてください。"
                )
                st.rerun()

            st.error(
                "保存を確認できません。"
                "同じ画面で「案件を保存」を押して再試行してください。"
            )

    st.stop()


# ---------- 選択した案件の作業画面 ----------

closed = st.session_state.get("case_closed", False)

st.markdown(
"""
    <div style="color:#5A514B; font-size:0.75rem; line-height:1.5;
    margin-bottom:1rem;
    ">
    保存するのはフェーズ完了と案件クローズです。<br>
    フェーズ途中のチェックは、案件を開き直すとリセットされます。
    </div>
""",
    unsafe_allow_html=True,
)

history_url = os.getenv(
    "MOCK_HISTORY_SPREADSHEET_URL", ""
).strip()

cases_column, history_column, _ = st.columns([1, 1, 4])

with cases_column:
    if st.button("案件一覧を開く", type="primary"):
        st.query_params.pop("case", None)
        st.session_state.pop("active_case_id", None)
        st.rerun()

with history_column:
    if history_url.startswith(
        "https://docs.google.com/spreadsheets/"
    ):
        st.link_button("作業履歴を開く", history_url)

completed = sum(
    bool(st.session_state.get(f"{phase}_confirmed"))
    for phase in ITEMS
)

with st.container(border=True):
    st.write(
        f"**配送案件：** {st.session_state['active_case_id']}"
    )
    st.write(
        f"**発送日：** {st.session_state['active_shipping_date']}"
    )

    if closed:
        status = "クローズ済み"
    elif completed == 4:
        status = "全作業完了・クローズ待ち"
    else:
        status = "作業受付中"

    st.write(
        f"**状態：** {status}　／　"
        f"確認済み：{completed}/4フェーズ"
    )


# ---------- BERT分類と返信下書き ----------

with st.expander("問い合わせの分類・返信下書き"):
    body = st.text_area(
        "問い合わせメール本文",
        key="email_body",
        height=180,
    )

    if st.button("配送希望を分類する"):
        if not body.strip():
            st.warning("メール本文を入力してください。")
        else:
            try:
                response = requests.post(
                    "http://127.0.0.1:8000/classify",
                    json={"body": body},
                    timeout=30,
                )
                response.raise_for_status()
                result = response.json()

                st.session_state["classification_result"] = result
                st.session_state["reply_draft"] = create_reply_draft(
                    result.get("preferred_date"),
                    result.get("preferred_time"),
                )

            except (
                requests.exceptions.RequestException,
                ValueError,
            ):
                st.error(
                    "分類APIを呼び出せません。"
                    "api.pyの起動と応答を確認してください。"
                )

    if "classification_result" in st.session_state:
        result = st.session_state["classification_result"]

        st.write(
            f"**分類：** {result['label']} ／ "
            f"**確信度：** {result['confidence']:.1%}"
        )

        if result["confidence"] < 0.5:
            st.warning(
                "確信度が低いため、"
                "本文・抽出結果・下書きを確認してください。"
            )

        st.write(
            f"希望日：{result.get('preferred_date') or '指定なし'}"
        )
        st.write(
            f"希望時間帯：{result.get('preferred_time') or '指定なし'}"
        )

        st.text_area(
            "返信メール下書き（編集可能）",
            key="reply_draft",
            height=180,
        )

    st.caption(
        "本文・下書きは保存しません。  \n"
        "自動送信はせず、担当者が確認・修正して送信します。"
    )


# ---------- チェックリスト ----------

st.header("発送業務チェックリスト")
st.caption("途中のチェックはこのPCに案件ごとに自動保存されます。")

for phase, labels in ITEMS.items():
    if phase == "relation":
        with st.expander("ご自宅配送Wチェック"):
            render_delivery_check(st)

    confirmed = st.session_state.get(
        f"{phase}_confirmed",
        False,
    )
    title = PHASE_NAMES[phase] + (
        " ✓確認済み" if confirmed else ""
    )

    with st.expander(title, expanded=not confirmed and any(
        st.session_state.get(f"{phase}_check_{i}") for i in range(1, len(labels) + 1)
    )):
        for i, label in enumerate(labels, 1):
            if phase == "shipping_day" and i in (1, 7):
                st.subheader(
                    "配送準備" if i == 1 else "梱包"
                )

            st.checkbox(
                label,
                key=f"{phase}_check_{i}",
                on_change=save_check,
                args=(st.session_state["active_case_id"], f"{phase}_check_{i}", phase + ":" + label),
                disabled=closed or confirmed,
            )

        all_checked = are_phase_checks_complete(
            phase,
            len(labels),
        )

        if confirmed:
            st.success("確認済みです。")
        elif all_checked and not closed:
            if st.button(
                "このフェーズの完了を確認",
                key=f"confirm_{phase}",
            ):
                confirm_phase(phase)


# ---------- クローズ ----------

if closed:
    st.success("この案件はクローズ済みです。")
elif completed == 4:
    if st.button(
        "この案件をクローズする",
        type="primary",
        disabled=bool(st.session_state.get("save_error")),
    ):
        confirm_close()
