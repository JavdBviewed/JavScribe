"""JavScribe command line.

  jav_scribe                      # 无参数 = serve（双击 exe 零操作）
  jav_scribe run FILE|DIR [...]   # one-shot batch (headless)
  jav_scribe watch                # watch BT/PT dirs, process on arrival
  jav_scribe serve [--port 8300]  # watch + progress HTTP API
  jav_scribe version

Config: ~/.jav_scribe/config.json or --config (see config/jav_scribe.example.json).
Profiles: --profile <name>  (one codebase, multiple machine configs, e.g. local/server).

模型全部通过「设置 → 模型」里配置的供应商调用，本程序不做本地推理。
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from .config import config_file_path, ensure_config_file, load_config
from .constants import APP_VERSION, CONFIG_DIR_NAME, DEFAULT_PROGRESS_PORT


def _log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _make_engine(args, cfg: dict[str, Any], profile: str) -> "Engine":
    from .core.engine import Engine

    sub = cfg.get("subtitle", {})
    if getattr(args, "lang", None):
        sub["lang_tag"] = args.lang
    if getattr(args, "formats", None):
        sub["formats"] = [f.strip() for f in args.formats.split(",") if f.strip()]
    if getattr(args, "output_dir", None):
        sub["output_dir"] = args.output_dir
    if args.overwrite:
        sub["overwrite"] = True
        sub["skip_if_exists"] = False
    if args.no_skip:
        sub["skip_if_exists"] = False
    data_dir = os.environ.get("JAVSCRIBE_DATA_DIR")
    if not data_dir:
        cp = config_file_path(args.config)
        data_dir = str(cp.parent) if cp else str(Path.home() / CONFIG_DIR_NAME)
    return Engine(cfg, log=_log, profile=profile, data_dir=Path(data_dir))


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", help="config file path (default: ~/.jav_scribe/config.json)")
    p.add_argument("--profile", help="config profile (e.g. local / server)")
    p.add_argument("--lang", help="subtitle language tag for output naming (zh/ja/en/none)")
    p.add_argument("--formats", help="comma list: srt,vtt,lrc")
    p.add_argument("--output-dir", help="subtitle output dir (default: next to source)")
    p.add_argument("--overwrite", action="store_true", help="overwrite existing subtitles")
    p.add_argument("--no-skip", action="store_true", help="do not skip files that already have subtitles")


def _require_transcription_provider(cfg: dict[str, Any]) -> bool:
    from .core import providers as provider_lib

    if provider_lib.resolve_role(cfg, provider_lib.ROLE_TRANSCRIPTION) is not None:
        return True
    print(
        "错误：未在「设置 → 模型」里配置转写供应商（转写用途的供应商与模型）",
        file=sys.stderr,
    )
    return False


def cmd_run(args) -> int:
    if not args.files:
        print("run 需要至少一个文件或目录", file=sys.stderr)
        return 2
    cfg, profile = load_config(args.config, args.profile)
    if not _require_transcription_provider(cfg):
        return 2
    engine = _make_engine(args, cfg, profile)
    files = engine.expand(args.files)
    if not files:
        print("没有可处理的媒体文件（支持 mkv/mp4/ts/mov/mp3/wav/flac/...）", file=sys.stderr)
        return 2
    print(f"[run] {len(files)} 个文件，profile={profile}")
    job = engine.submit(files, source_kind="local", run_in_thread=False)
    n_ok = sum(1 for t in job.files if t.status.value == "done")
    n_skip = sum(1 for t in job.files if t.status.value == "skipped")
    n_err = sum(1 for t in job.files if t.status.value == "error")
    print(f"[run] 完成：成功 {n_ok}，跳过 {n_skip}，失败 {n_err}（任务 {job.id}）")
    return 0 if n_err == 0 else 1


def cmd_watch(args) -> int:
    cfg, profile = load_config(args.config, args.profile)
    if not _require_transcription_provider(cfg):
        return 2
    engine = _make_engine(args, cfg, profile)
    watch = cfg.get("watch", {})
    dirs = watch.get("dirs") or []
    if args.dirs:
        dirs = args.dirs
    if not dirs:
        print("watch 需要 --dirs 或 config watch.dirs", file=sys.stderr)
        return 2
    from .core.watch import Watcher

    watcher = Watcher(
        dirs,
        interval_s=args.interval or watch.get("interval_s", 10),
        process_existing=not args.no_existing and watch.get("process_existing", True),
        log=_log,
        on_new_files=lambda files: engine.submit(
            engine.expand(files), source_kind="watch", label=str(files[0].parent)
        ),
        sub_cfg=cfg.get("subtitle", {}),
    )
    _log(f"[watch] 监听: {[str(d) for d in watcher.valid_dirs]}（每 {watcher.interval_s}s 扫描）")
    watcher.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[watch] 停止中…")
        engine.stop()
        watcher.stop()
    return 0


def cmd_serve(args) -> int:
    cfg, profile = load_config(args.config, args.profile)
    engine = _make_engine(args, cfg, profile)
    prog = cfg.get("progress", {})
    desired_host = args.host or prog.get("host", "127.0.0.1")
    host = "127.0.0.1"  # 本地核心只监听回环地址，避免局域网/网页直连
    if str(desired_host) != host:
        _log(f"[serve] 绑定地址 {desired_host} 已忽略：本地核心仅监听 127.0.0.1")
    port = args.port or prog.get("port", DEFAULT_PROGRESS_PORT)
    auth_token = (os.environ.get("JAVSCRIBE_LOCAL_TOKEN") or "").strip()
    if not auth_token:
        auth_token = secrets.token_urlsafe(32)
        print(
            "[serve] 未提供 JAVSCRIBE_LOCAL_TOKEN，已生成本次随机访问令牌（仅内存保存）；"
            "需要手动调用接口时请启动前设置该环境变量",
            file=sys.stderr,
            flush=True,
        )
    watch = cfg.get("watch", {})
    dirs = args.dirs or watch.get("dirs") or []
    from .core.watch import Watcher
    from .core.progress_api import ProgressHTTP

    watcher = Watcher(
        dirs,
        interval_s=args.interval or watch.get("interval_s", 10),
        process_existing=not args.no_existing and watch.get("process_existing", True),
        log=_log,
        on_new_files=lambda files: engine.submit(
            engine.expand(files), source_kind="watch", label=str(files[0].parent)
        ),
        sub_cfg=cfg.get("subtitle", {}),
    )
    from pathlib import Path as _Path
    inbox_dir = (
        _Path(args.inbox_dir).expanduser().resolve()
        if getattr(args, "inbox_dir", None)
        else (_Path(os.environ["JAVSCRIBE_INBOX_DIR"]).expanduser().resolve()
              if os.environ.get("JAVSCRIBE_INBOX_DIR")
              else None)
    )
    http = ProgressHTTP(
        engine,
        host=host,
        port=port,
        profile=profile,
        inbox_dir=inbox_dir,
        config_path=ensure_config_file(args.config, profile),
        auth_token=auth_token,
    )
    http.start()
    watcher.start()
    _inbox = http.inbox_dir
    _log(f"[serve] 进度接口: http://{host}:{port}/health | 上传: PUT /upload?source=NAME | 缓存: {_inbox}")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[serve] 停止中…")
        engine.stop()
        watcher.stop()
        http.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="jav_scribe",
        description="JavScribe — JAV 字幕生成与媒体库联动（ASR + 翻译，模型由供应商提供）",
    )
    p.add_argument("--version", action="version", version=f"{APP_VERSION}")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("run", help="一次性批处理（文件或目录）")
    s.add_argument("files", nargs="*", help="媒体文件或目录（目录递归扫描）")
    _add_common(s)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("watch", help="监听目录，新文件自动处理")
    s.add_argument("--dirs", nargs="*", help="监听目录（覆盖 config watch.dirs）")
    s.add_argument("--interval", type=float, help="扫描间隔秒")
    s.add_argument("--no-existing", action="store_true", help="不处理启动时已存在的文件")
    _add_common(s)
    s.set_defaults(func=cmd_watch)

    s = sub.add_parser("serve", help="watch + 进度/配置 HTTP 接口（本地核心用）")
    s.add_argument("--dirs", nargs="*", help="监听目录（覆盖 config watch.dirs）")
    s.add_argument("--interval", type=float, help="扫描间隔秒")
    s.add_argument("--no-existing", action="store_true", help="不处理启动时已存在的文件")
    s.add_argument("--host", help="bind address (default 127.0.0.1)")
    s.add_argument("--port", type=int, help=f"HTTP port (default {DEFAULT_PROGRESS_PORT})")
    s.add_argument("--inbox-dir", help="uploaded-audio/subtitle cache dir "
                                       "(default ~/.jav_scribe/inbox; env JAVSCRIBE_INBOX_DIR)")
    _add_common(s)
    s.set_defaults(func=cmd_serve)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd is None:
        # 无参数默认 serve——双击 JavScribeServe.exe 零操作启动（日志见 ~/.jav_scribe/serve.log）
        args = build_parser().parse_args(["serve"])
    return args.func(args)
