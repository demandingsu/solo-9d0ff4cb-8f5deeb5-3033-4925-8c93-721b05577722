"""Flask archive application: upload, dual-endian adjudication, download."""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from werkzeug.utils import secure_filename

from .parser import analyze
from .readback import verify_new_package
from .storage import Storage
from .transcode import transcode_to_le


def create_app(data_root: str | None = None) -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("ARCHIVE_SECRET", "dev-secret-change-me")
    app.config["MAX_CONTENT_LENGTH"] = int(
        os.environ.get("MAX_UPLOAD_MB", "512")
    ) * 1024 * 1024

    root = data_root or os.environ.get(
        "ARCHIVE_DATA", os.path.join(os.path.dirname(__file__), "..", "data")
    )
    store = Storage(os.path.abspath(root))
    app.config["STORE"] = store
    metrics_path = os.path.join(store.pkg_dir, "metrics.json")

    def record_metrics(**kw) -> dict:
        metrics = {}
        if os.path.exists(metrics_path):
            try:
                with open(metrics_path, "r", encoding="utf-8") as f:
                    metrics = json.load(f)
            except (json.JSONDecodeError, OSError):
                metrics = {}
        for key, value in kw.items():
            if value is None:
                continue
            if key.endswith("_peak_bytes"):
                metrics[key] = max(int(metrics.get(key, 0)), int(value))
            elif key.endswith("_seconds"):
                metrics[key] = float(value)
                metrics.setdefault("history", []).append(
                    {"event": key.removesuffix("_seconds"), "value": float(value),
                     "at": time.time()}
                )
                metrics["history"] = metrics["history"][-50:]
            else:
                metrics[key] = value
        with open(metrics_path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(metrics, f, ensure_ascii=False, indent=2)
        os.replace(metrics_path + ".tmp", metrics_path)
        return metrics

    def get_metrics() -> dict:
        if os.path.exists(metrics_path):
            try:
                with open(metrics_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError):
                return {}
        return {}

    # ---------------- pages ----------------
    @app.get("/")
    def index():
        return render_template(
            "index.html",
            pending=store.list_pending(),
            current=store.current_meta(),
            metrics=get_metrics(),
        )

    @app.post("/upload")
    def upload():
        f = request.files.get("package")
        if f is None or f.filename == "":
            flash("未选择文件。", "error")
            return redirect(url_for("index"))

        upload_id = store.new_upload_id()
        workdir = store.upload_workdir(workdir_id_safe(upload_id))
        name = secure_filename(f.filename) or "upload.trq"
        src_path = os.path.join(workdir, name)
        f.save(src_path)
        size = os.path.getsize(src_path)

        t0 = time.perf_counter()
        result = analyze(src_path)
        elapsed = time.perf_counter() - t0
        record_metrics(
            last_analysis_seconds=elapsed,
            last_upload_bytes=size,
            temp_disk_peak_bytes=store.temp_peak_bytes(),
        )

        if not result["ok"]:
            flash(f"拒收：{result['reason']}", "error")
            app.logger.warning("rejected upload %s: %s", upload_id, result["reason"])
            record_metrics(temp_disk_peak_bytes=store.temp_peak_bytes())
            shutil.rmtree(workdir, ignore_errors=True)
            return redirect(url_for("index"))

        decision = result["decision"]
        if decision in ("auto_le", "auto_be"):
            return _finalize(src_path, upload_id, result, chosen=result["chosen"],
                             wait_seconds=None)

        if decision == "reject":
            # Structurally sound but neither endian interpretation passes the
            # timestamp/range checks: reject like any other bad package.
            errs = {
                k: v["first_error"]["detail"]
                for k, v in result["interpretations"].items()
                if v["first_error"]
            }
            flash(
                "拒收：两种字节序读法均不合格 — "
                + "；".join(f"{k.upper()}: {d}" for k, d in errs.items()),
                "error",
            )
            record_metrics(temp_disk_peak_bytes=store.temp_peak_bytes())
            shutil.rmtree(workdir, ignore_errors=True)
            return redirect(url_for("index"))

        # Both readings valid but differ -> technician must choose.
        token = uuid.uuid4().hex
        store.add_pending(token, {
            "upload_id": upload_id,
            "src_path": src_path,
            "original_name": name,
            "received_at": time.time(),
            "result": _jsonable(result),
        })
        record_metrics(temp_disk_peak_bytes=store.temp_peak_bytes())
        flash("两种读法均合格但结果不同，等待技师裁定字节序。", "warn")
        return redirect(url_for("pending_detail", token=token))

    @app.get("/pending/<token>")
    def pending_detail(token):
        rec = store.get_pending(token)
        if rec is None:
            abort(404)
        return render_template("pending.html", rec=rec, token=token)

    @app.post("/pending/<token>/decide")
    def decide(token):
        rec = store.get_pending(token)
        if rec is None:
            abort(404)
        chosen = request.form.get("endian")
        if chosen not in ("le", "be"):
            flash("请选择小端或大端读法。", "error")
            return redirect(url_for("pending_detail", token=token))

        wait = time.time() - rec["received_at"]
        result = rec["result"]
        chosen_path, meta = _produce(rec["src_path"], rec["upload_id"], result, chosen)
        store.promote(chosen_path, meta)
        record_metrics(
            last_choice_wait_seconds=wait,
            temp_disk_peak_bytes=store.temp_peak_bytes(),
        )
        _cleanup_staging(chosen_path, os.path.dirname(rec["src_path"]))
        store.remove_pending(token)
        flash(
            f"已按所选 {chosen.upper()} 读法归档，下载包为统一小端；"
            f"裁定等待 {wait:.3f} 秒。",
            "ok",
        )
        return redirect(url_for("index"))

    @app.get("/download/current")
    def download_current():
        path = store.current_package_path()
        if path is None:
            abort(404)
        return send_file(
            path, as_attachment=True, download_name="torque-archive-le.trq"
        )

    @app.get("/pending")
    def pending_list():
        return render_template("pending_list.html", pending=store.list_pending())

    @app.get("/api/metrics")
    def api_metrics():
        m = get_metrics()
        m["temp_disk_current_bytes"] = store.temp_peak_bytes()
        return jsonify(m)

    @app.get("/healthz")
    def healthz():
        return jsonify(ok=True)

    # ---------------- internals ----------------
    def _finalize(src_path, upload_id, result, chosen, wait_seconds):
        produced_path, meta = _produce(src_path, upload_id, result, chosen)
        store.promote(produced_path, meta)
        record_metrics(
            temp_disk_peak_bytes=store.temp_peak_bytes(),
            last_choice_wait_seconds=wait_seconds,
        )
        _cleanup_staging(produced_path, os.path.dirname(src_path))
        flash(
            f"自动判定为 {chosen.upper()} 读法，已归档为统一小端包，可下载。",
            "ok",
        )
        return redirect(url_for("index"))

    def _cleanup_staging(produced_path: str, workdir: str) -> None:
        for p in (produced_path, produced_path + ".part",
                  produced_path[:-4] + ".meta.json" if produced_path.endswith(".trq") else None):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        if os.path.isdir(workdir):
            shutil.rmtree(workdir, ignore_errors=True)

    def _produce(src_path, upload_id, result, chosen):
        """Transcode to canonical LE, read it back, return (path, meta)."""
        out_name = f"{upload_id}.trq"
        dst_path = os.path.join(store.tmp_dir, out_name)
        t0 = time.perf_counter()
        hdr = transcode_to_le(src_path, dst_path, source_endian=chosen)
        transcode_seconds = time.perf_counter() - t0

        t1 = time.perf_counter()
        readback = verify_new_package(dst_path)
        readback_seconds = time.perf_counter() - t1
        record_metrics(
            last_transcode_seconds=transcode_seconds,
            last_readback_seconds=readback_seconds,
            temp_disk_peak_bytes=store.temp_peak_bytes(),
        )

        meta = {
            "upload_id": upload_id,
            "produced_at": time.time(),
            "source_decision": result["decision"],
            "source_endian": chosen,
            "canonical_endian": "LE",
            "total_samples": readback["total_samples"],
            "file_size": readback["file_size"],
            "header": readback["header"],
            "head_samples": readback["head_samples"],
            "tail_samples": readback["tail_samples"],
        }
        meta_path = os.path.join(store.tmp_dir, f"{upload_id}.meta.json")
        with open(meta_path, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=2)
        return dst_path, meta

    return app


def workdir_id_safe(upload_id: str) -> str:
    return secure_filename(upload_id)


def _jsonable(obj):
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, tuple):
        return [_jsonable(v) for v in obj]
    return obj
