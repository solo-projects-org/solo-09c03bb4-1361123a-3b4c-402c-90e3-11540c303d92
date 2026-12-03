"""Flask 路由：页面、上传合并、快照制表、样例与 API。

清单只通过“制表”产出：每次制表冻结开始时刻的依据，成品 CSV 落盘保存，
可按制表编号反复下载（服务重启后仍可用）；不再提供按当前数据即时拼装的清单。
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    url_for,
)

from .analysis import analyze_rows
from .csv_format import CHECKLIST_HEADERS
from .db import get_db
from .importer import BatchRejected, import_csv_text, reset_all
from .reports import PREVIEW_LIMIT, get_report, list_reports, preview_records, report_csv_path, start_report

bp = Blueprint("web", __name__)

# 允许通过网页一键载入的内置样例（白名单，防路径穿越）
SAMPLE_CHOICES = {
    "sample_basis.csv": "首批样例：5 张照片，覆盖独立证据链、共用原件、年份不相交、单依据、多引用",
    "sample_second_batch.csv": "第二批样例：对 ZP-004 做补录与同号替换，演示合并后清单变化",
    "bad_missing_ref.csv": "退回样例：引用了不存在的依据号（缺失引用）",
    "bad_cycle.csv": "退回样例：两条依据互相引用形成循环",
}


def _all_basis_rows(db):
    return [
        dict(row)
        for row in db.execute(
            """
            SELECT photo_no, basis_no, year_start, year_end, refs_json
            FROM basis ORDER BY photo_no, basis_no
            """
        )
    ]


def _csv_response(csv_text: str, filename: str) -> Response:
    # 加 UTF-8 BOM，方便 Excel 直接打开中文不乱码
    response = Response("\ufeff" + csv_text, mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = (
        f"attachment; filename=checklist.csv; filename*=UTF-8''{quote(filename)}"
    )
    return response


def _stamp() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _extract_csv_input() -> tuple[bytes | str | None, str | None]:
    """从 multipart 文件、表单文本、JSON 或原始请求体中取 CSV。"""
    upload = request.files.get("file")
    if upload is not None:
        return upload.read(), upload.filename or "上传.csv"

    pasted = request.form.get("csv_text")
    if pasted and pasted.strip():
        return pasted, request.form.get("filename") or "粘贴CSV.csv"

    if request.is_json:
        payload = request.get_json(silent=True) or {}
        csv_value = payload.get("csv") or payload.get("content")
        if csv_value:
            return str(csv_value), payload.get("filename") or "api-upload.csv"

    raw = request.get_data(as_text=True)
    if raw and raw.strip():
        return raw, "raw-upload.csv"
    return None, None


def _state_payload(db) -> dict:
    analysis = analyze_rows(_all_basis_rows(db))
    return {
        "totals": {
            "photo_count": analysis["photo_count"],
            "basis_count": analysis["basis_count"],
            "pair_count": analysis["pair_count"],
            "pending_count": analysis["pending_count"],
        },
        "pairs": analysis["pairs"],
        "pending": analysis["pending"],
        "photos": analysis["photos"],
    }


# ---- 健康检查与首页 ---------------------------------------------------------

@bp.get("/healthz")
def healthz():
    db = get_db()
    try:
        db.execute("SELECT 1").fetchone()
        return jsonify(ok=True, service="photo-evidence-checker")
    except Exception as exc:  # pragma: no cover
        return jsonify(ok=False, error=str(exc)), 503


@bp.get("/")
def index():
    db = get_db()
    analysis = analyze_rows(_all_basis_rows(db))
    batches = db.execute(
        "SELECT * FROM batches ORDER BY id DESC LIMIT 12"
    ).fetchall()
    reports = list_reports(db, limit=6)
    return render_template(
        "index.html",
        a=analysis,
        batches=batches,
        reports=reports,
        sample_choices=SAMPLE_CHOICES,
    )


# ---- 上传合并（网页表单） ---------------------------------------------------

@bp.post("/upload")
def upload():
    db = get_db()
    csv_data, filename = _extract_csv_input()
    if csv_data is None:
        flash("未收到 CSV 文件或文本内容，请选择文件或粘贴 CSV 后再上传。", "error")
        return redirect(url_for("web.index"))
    try:
        summary = import_csv_text(db, csv_data, filename=filename or "上传.csv", kind="upload")
    except BatchRejected as rejected:
        flash(
            {
                "title": "整批退回：合并后校验未通过，原有依据全部保留、未作改动",
                "errors": rejected.errors,
            },
            "error",
        )
        return redirect(url_for("web.index"))
    flash(
        f"批次《{summary['filename']}》已合并：新增 {summary['inserted']} 条、"
        f"替换同号依据 {summary['replaced']} 条；"
        f"库内现有 {summary['photo_count']} 张照片、{summary['basis_count']} 条依据。",
        "success",
    )
    return redirect(url_for("web.index"))


# ---- JSON API ---------------------------------------------------------------

@bp.get("/api/state")
def api_state():
    return jsonify(_state_payload(get_db()))


@bp.post("/api/upload")
def api_upload():
    db = get_db()
    csv_data, filename = _extract_csv_input()
    if csv_data is None:
        return jsonify(ok=False, errors=["未收到 CSV 内容（multipart file / form csv_text / JSON csv / 原始体）"]), 400
    try:
        summary = import_csv_text(db, csv_data, filename=filename or "api-upload.csv", kind="api")
    except BatchRejected as rejected:
        return jsonify(ok=False, errors=rejected.errors), 400
    return jsonify(ok=True, summary=summary, state=_state_payload(db))


# ---- 快照制表 ---------------------------------------------------------------

@bp.post("/tabulate")
def tabulate():
    db = get_db()
    result = start_report(db, current_app.config["REPORTS_DIR"])
    report_id = result["id"]
    wants_download = request.form.get("download") or request.args.get("download") == "1"

    if result["status"] != "ready":
        # 生成或写盘失败：记录已置 failed，跳到详情页展示失败原因，不提供下载
        flash(
            f"制表 #{report_id} 生成失败，已在制表记录中标注原因；"
            f"库内依据未受影响，可修正后重新制表。",
            "error",
        )
        return redirect(url_for("web.report_detail", report_id=report_id))

    if wants_download:
        report = get_report(db, report_id)
        return _send_report_file(report)

    flash(
        f"已完成制表（记录 #{report_id}）：清单已锁定「开始制表」时刻的依据快照，"
        f"共 {result['pair_count']} 个依据对、{result['pending_count']} 张待补证照片；"
        f"成品已保存，随时可按制表编号下载。",
        "success",
    )
    return redirect(url_for("web.report_detail", report_id=report_id))


def _send_report_file(report) -> Response:
    """下载完整清单：新版从成品文件发送，旧版回退到内嵌 csv_text。"""
    path = report_csv_path(report, current_app.config["REPORTS_DIR"])
    filename = f"整册核查清单-制表{report['id']}-{_stamp()}.csv"
    if path is not None:
        if not path.is_file():
            abort(404)
        response = send_file(
            str(path),
            mimetype="text/csv",
            as_attachment=True,
            download_name=filename,
        )
    else:
        # 旧库记录：成品文本内嵌在数据库，按原内容提供下载
        response = _csv_response(report["csv_text"], filename)
    # 文件名同时给 ASCII 回退与 RFC 5987 中文名
    response.headers["Content-Disposition"] = (
        f"attachment; filename=checklist-{report['id']}.csv; "
        f"filename*=UTF-8''{quote(filename)}"
    )
    return response


@bp.get("/reports")
def report_list():
    return render_template("reports.html", reports=list_reports(get_db()))


@bp.get("/reports/<int:report_id>")
def report_detail(report_id: int):
    report = get_report(get_db(), report_id)
    if report is None:
        abort(404)
    records, has_more = preview_records(report, current_app.config["REPORTS_DIR"])
    return render_template(
        "report_detail.html",
        report=report,
        records=records,
        has_more=has_more,
        preview_limit=PREVIEW_LIMIT,
        headers=CHECKLIST_HEADERS,
    )


@bp.get("/reports/<int:report_id>/download")
def report_download(report_id: int):
    report = get_report(get_db(), report_id)
    if report is None:
        abort(404)
    if report["status"] != "ready":
        abort(404)
    return _send_report_file(report)


# ---- 样例文件与一键载入 / 重置 ----------------------------------------------

@bp.get("/sample-files/<path:name>")
def sample_file(name: str):
    if name not in SAMPLE_CHOICES:
        abort(404)
    return send_from_directory(current_app.config["SAMPLES_DIR"], name, as_attachment=True)


@bp.post("/seed-sample/<name>")
def seed_sample(name: str):
    if name not in SAMPLE_CHOICES:
        abort(404)
    path = Path(current_app.config["SAMPLES_DIR"]) / name
    try:
        summary = import_csv_text(
            get_db(),
            path.read_bytes(),
            filename=name,
            kind="sample",
        )
    except BatchRejected as rejected:
        flash(
            {"title": f"内置样例《{name}》未通过校验（不应发生）", "errors": rejected.errors},
            "error",
        )
        return redirect(url_for("web.index"))
    flash(
        f"已载入内置样例《{name}》：新增 {summary['inserted']} 条、"
        f"替换 {summary['replaced']} 条。可下载整册核查 CSV 查看判定结果。",
        "success",
    )
    return redirect(url_for("web.index"))


@bp.post("/reset")
def reset():
    reset_all(get_db(), current_app.config["REPORTS_DIR"])
    flash("已清空全部依据、批次记录、制表记录与成品文件，可重新载入样例或上传 CSV。", "success")
    return redirect(url_for("web.index"))


# ---- 错误页 -----------------------------------------------------------------

@bp.errorhandler(413)
def too_large(_error):
    if request.path.startswith("/api/"):
        return jsonify(ok=False, errors=["上传内容超过 16MB 上限"]), 413
    flash("上传文件超过 16MB 上限，请拆分批次后再传。", "error")
    return redirect(url_for("web.index"))
