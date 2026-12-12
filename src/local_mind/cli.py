from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(prog="localmind", description="LocalMind — local LLM assistant")
    sub = parser.add_subparsers(dest="command")

    srv = sub.add_parser("serve", help="Start the web server + UI")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8766)

    dev = sub.add_parser("dev", help="Run the backend + Vite UI (hot reload) together with one command")
    dev.add_argument("--host", default="127.0.0.1")
    dev.add_argument("--port", type=int, default=8766, help="Backend API port (default 8766)")
    dev.add_argument("--ui-port", type=int, default=5174, help="Vite dev server port (default 5174)")
    dev.add_argument("--open", action="store_true", help="Open the UI in your browser once it's up")
    dev.add_argument("--no-install", action="store_true", help="Don't auto-run npm install")

    dl = sub.add_parser("download", help="Pre-download a model by name")
    dl.add_argument("model", help="Model name (e.g. tinyllama-1.1b, phi-3-mini, qwen2.5-1.5b)")

    sub.add_parser("models", help="List available models")

    trans = sub.add_parser("transcribe", help="Transcribe an audio file to text using Whisper")
    trans.add_argument("path", help="Path to audio file (.wav, .mp3, .m4a, .ogg, .webm, …)")
    trans.add_argument(
        "--language", "-l",
        default=None,
        help="ISO language code (e.g. 'en'). Auto-detect if omitted.",
    )
    trans.add_argument(
        "--model", "-m",
        default=None,
        help="Whisper model size (tiny, base, small, medium, large-v3, …). Defaults to config.",
    )
    trans.add_argument(
        "--output", "-o",
        default=None,
        help="Write final transcript to file instead of stdout.",
    )
    trans.add_argument(
        "--format", "-f",
        choices=["text", "srt"],
        default="text",
        help="Output format (default: text).",
    )
    trans.add_argument(
        "--quiet", "-q",
        action="store_true",
        help="Don't stream segments to stderr while transcribing.",
    )

    assist = sub.add_parser(
        "assistant",
        help="Run the JARVIS-style voice assistant in the foreground (headless).",
    )
    assist.add_argument("--no-confirm", action="store_true", help="Skip confirmation for sensitive commands.")
    assist.add_argument("--command", "-c", default=None, help="Run one command and exit (no voice loop).")
    assist.add_argument("--no-speak", action="store_true", help="Don't speak results (with --command).")

    sc = sub.add_parser("scrape", help="Fetch a URL and print its extracted text (or JSON)")
    sc.add_argument("url")
    sc.add_argument("--js", choices=["auto", "never", "always"], default="auto",
                    help="JavaScript rendering via Playwright (default: auto)")
    sc.add_argument("--json", action="store_true", help="Output JSON with metadata + links")
    sc.add_argument("--no-cache", action="store_true")
    sc.add_argument("--learn", action="store_true", help="Also store it in the knowledge base")
    sc.add_argument("--output", "-o", default=None, help="Write result to a file")

    cr = sub.add_parser("crawl", help="Crawl a website (BFS + sitemap) and optionally learn it")
    cr.add_argument("url")
    cr.add_argument("--max-pages", "-n", type=int, default=None)
    cr.add_argument("--depth", "-d", type=int, default=None)
    cr.add_argument("--concurrency", "-c", type=int, default=None)
    cr.add_argument("--include", default=None, help="Regex: only follow URLs matching this")
    cr.add_argument("--exclude", default=None, help="Regex: skip URLs matching this")
    cr.add_argument("--under-path", action="store_true", help="Stay under the start URL's path")
    cr.add_argument("--host-only", action="store_true", help="Don't follow links to subdomains")
    cr.add_argument("--no-sitemap", action="store_true")
    cr.add_argument("--ignore-robots", action="store_true")
    cr.add_argument("--js", choices=["auto", "never", "always"], default="auto")
    cr.add_argument("--no-learn", action="store_true", help="Only crawl; don't store in knowledge base")
    cr.add_argument("--output", "-o", default=None, help="Write pages as JSON Lines to this file")

    se = sub.add_parser("search", help="Web search (multi-engine) and print results")
    se.add_argument("query", nargs="+")
    se.add_argument("--results", "-n", type=int, default=8)
    se.add_argument("--engine", "-e", action="append", default=None,
                    help="Engine(s) to use: google, duckduckgo, duckduckgo-lite, bing, brave")
    se.add_argument("--learn", action="store_true", help="Fetch results and store them in the knowledge base")

    args = parser.parse_args()

    if args.command == "serve":
        from local_mind.server import run_server

        run_server(host=args.host, port=args.port)
    elif args.command == "dev":
        _run_dev(args)
    elif args.command == "download":
        from local_mind.models import ensure_model

        path = ensure_model(args.model)
        print(f"Model ready: {path}")
    elif args.command == "models":
        from local_mind.models import model_manager

        for entry in model_manager.list_available():
            dl = "downloaded" if entry["downloaded"] else "not downloaded"
            sz = f" ({entry['size_mb']} MB)" if entry["size_mb"] else ""
            print(f"  {entry['name']:20s}  {dl}{sz}")
    elif args.command == "transcribe":
        _run_transcribe(args)
    elif args.command == "assistant":
        _run_assistant(args)
    elif args.command == "scrape":
        _run_scrape(args)
    elif args.command == "crawl":
        _run_crawl(args)
    elif args.command == "search":
        _run_search(args)
    else:
        parser.print_help()
        sys.exit(1)


def _kill_tree(proc) -> None:
    """Stop a child process and everything it spawned (npm → node on Windows)."""
    import signal
    import subprocess

    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            import os

            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _run_dev(args: argparse.Namespace) -> None:
    import os
    import shutil
    import subprocess
    import time

    ui_dir = Path(__file__).resolve().parents[2] / "web-ui"
    if not (ui_dir / "package.json").is_file():
        print(f"error: web-ui not found at {ui_dir}", file=sys.stderr)
        sys.exit(2)
    npm = shutil.which("npm")
    if not npm:
        print("error: npm not found on PATH. Install Node.js 18+ from https://nodejs.org", file=sys.stderr)
        sys.exit(2)

    if not (ui_dir / "node_modules").is_dir() and not args.no_install:
        print(">> Installing UI dependencies (first run) ...", flush=True)
        lock = (ui_dir / "package-lock.json").is_file()
        rc = subprocess.call([npm, "ci" if lock else "install"], cwd=ui_dir)
        if rc != 0:
            print("error: npm install failed", file=sys.stderr)
            sys.exit(rc)

    env = os.environ.copy()
    env["LOCALMIND_API"] = f"http://127.0.0.1:{args.port}"  # read by vite.config.ts proxy
    env.setdefault("PYTHONUNBUFFERED", "1")
    popen_kw: dict = {}
    if sys.platform != "win32":
        popen_kw["start_new_session"] = True  # own process group so we can kill the tree

    print(f">> Backend  http://{args.host}:{args.port}", flush=True)
    backend = subprocess.Popen(
        [sys.executable, "-m", "local_mind", "serve", "--host", args.host, "--port", str(args.port)],
        env=env, **popen_kw,
    )
    vite_cmd = [npm, "run", "dev", "--", "--host", "127.0.0.1", "--port", str(args.ui_port), "--strictPort"]
    if args.open:
        vite_cmd.append("--open")
    print(f">> UI       http://127.0.0.1:{args.ui_port}   (Ctrl+C stops both)", flush=True)
    ui = subprocess.Popen(vite_cmd, cwd=ui_dir, env=env, **popen_kw)

    procs = {"backend": backend, "ui": ui}
    exit_code = 0
    try:
        while True:
            for name, p in procs.items():
                rc = p.poll()
                if rc is not None:
                    print(f"\n>> {name} exited with code {rc}; stopping the rest.", flush=True)
                    exit_code = rc or 0
                    raise StopIteration
            time.sleep(0.5)
    except (KeyboardInterrupt, StopIteration):
        pass
    finally:
        print(">> Shutting down ...", flush=True)
        for p in procs.values():
            _kill_tree(p)
    sys.exit(exit_code)


def _configure_logging() -> None:
    import logging

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")


def _run_scrape(args: argparse.Namespace) -> None:
    import json

    from local_mind.scraper import ScrapeError, default_fetcher, scrape

    _configure_logging()
    try:
        page = scrape(args.url, default_fetcher(), js=args.js, use_cache=not args.no_cache, allow_private=True)
    except ScrapeError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    if args.json:
        d = page.summary(with_text=True)
        d["links"] = page.links
        out = json.dumps(d, indent=2, ensure_ascii=False)
    else:
        out = f"# {page.title}\n{page.final_url}\n\n{page.text}\n"
    if args.output:
        Path(args.output).write_text(out, encoding="utf-8")
        print(f"wrote {len(out)} chars to {args.output}", file=sys.stderr)
    else:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print(out)
    print(
        f"[{page.word_count} words, {len(page.links)} links, {page.content_type}"
        f"{', JS-rendered' if page.rendered else ''}{', cached' if page.from_cache else ''}]",
        file=sys.stderr,
    )
    if args.learn:
        from local_mind.knowledge import knowledge

        res = knowledge.learn_page(page)
        print(f"learned: {res}", file=sys.stderr)


def _run_crawl(args: argparse.Namespace) -> None:
    import json

    from local_mind.config import settings

    _configure_logging()
    opts = dict(
        max_pages=args.max_pages or settings.crawl_max_pages,
        max_depth=args.depth if args.depth is not None else settings.crawl_max_depth,
        concurrency=args.concurrency or settings.crawl_concurrency,
        include=args.include,
        exclude=args.exclude,
        stay_under_path=args.under_path,
        same_domain=not args.host_only,
        use_sitemap=not args.no_sitemap,
        respect_robots=not args.ignore_robots,
        js=args.js,
        allow_private=True,
    )
    out = open(args.output, "w", encoding="utf-8") if args.output else None
    try:
        if args.no_learn:
            from local_mind.scraper import CrawlOptions, default_fetcher, iter_crawl

            events = iter_crawl(args.url, default_fetcher(), CrawlOptions(**opts))
        else:
            from local_mind.knowledge import knowledge

            events = _tee_pages(knowledge, args.url, opts, out)
            out = None  # written by _tee_pages
        for evt in events:
            t = evt["type"]
            if t == "start":
                print(f"crawling {evt['url']}  ({evt['queued']} queued incl. sitemap)", file=sys.stderr)
            elif t == "page":
                if "page" in evt:  # raw crawl
                    p = evt["page"]
                    print(f"  [d{evt['depth']}] {p.word_count:>6}w  {p.url}", file=sys.stderr)
                    if out:
                        d = p.summary(with_text=True)
                        d["links"] = p.links
                        out.write(json.dumps(d, ensure_ascii=False) + "\n")
                else:
                    print(f"  [d{evt['depth']}] {evt.get('status','?'):8s} {evt.get('chunks',0):>4} chunks  {evt.get('url')}",
                          file=sys.stderr)
            elif t == "error":
                print(f"  ERR {evt['url']}: {evt['reason']}", file=sys.stderr)
            elif t == "done":
                extra = f", {evt['chunks']} chunks learned" if "chunks" in evt else ""
                print(f"done: {evt['pages']} pages, {evt['errors']} errors in {evt['elapsed']}s{extra}", file=sys.stderr)
    finally:
        if out:
            out.close()


def _tee_pages(knowledge, url, opts, out):
    """Crawl + learn, optionally also dumping pages to JSONL."""
    import json

    from local_mind.scraper import CrawlOptions, default_fetcher, iter_crawl

    total = 0
    try:
        for evt in iter_crawl(url, default_fetcher(), CrawlOptions(**opts)):
            if evt["type"] == "page":
                p = evt["page"]
                if out:
                    d = p.summary(with_text=True)
                    d["links"] = p.links
                    out.write(json.dumps(d, ensure_ascii=False) + "\n")
                try:
                    res = knowledge.learn_page(p)
                except Exception as e:
                    res = {"url": p.url, "status": "error", "reason": str(e)}
                total += int(res.get("chunks", 0) or 0)
                yield {"type": "page", "depth": evt["depth"], **res}
            elif evt["type"] == "done":
                yield {**evt, "chunks": total}
            else:
                yield evt
    finally:
        if out:
            out.close()


def _run_search(args: argparse.Namespace) -> None:
    from local_mind.web_crawl import crawl_and_learn, engine_status, search

    _configure_logging()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    q = " ".join(args.query)
    if args.learn:
        res = crawl_and_learn(q, max_results=args.results)
        for s in res["sources"]:
            print(f"  {s.get('status','?'):8s} {s.get('chunks',0):>4}  {s['url']}")
        print(f"{res['status']}: {res.get('chunks',0)} chunks")
        return
    hits = search(q, max_results=args.results, engines=args.engine)
    if not hits:
        print("no results. engine status:", engine_status(), file=sys.stderr)
        sys.exit(1)
    for i, h in enumerate(hits, 1):
        print(f"{i:2d}. {h.title}\n    {h.url}  [{h.engine}]")
        if h.snippet:
            print(f"    {h.snippet[:200]}")


def _fmt_ts(seconds: float, srt: bool = False) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds * 1000) % 1000)
    sep = "," if srt else "."
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def _run_transcribe(args: argparse.Namespace) -> None:
    src = Path(args.path)
    if not src.is_file():
        print(f"error: file not found: {src}", file=sys.stderr)
        sys.exit(2)

    try:
        from local_mind.voice import transcribe_stream
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(3)

    audio_bytes = src.read_bytes()

    segments: list[dict] = []
    info: dict | None = None

    try:
        for evt in transcribe_stream(
            audio_bytes,
            language=args.language,
            model_size=args.model,
            filename=src.name,
        ):
            t = evt["type"]
            if t == "info":
                info = evt
                if not args.quiet:
                    print(
                        f"[lang={evt['language']} "
                        f"prob={evt['language_probability']:.2f} "
                        f"duration={evt['duration']:.1f}s]",
                        file=sys.stderr,
                        flush=True,
                    )
            elif t == "segment":
                segments.append(evt)
                if not args.quiet:
                    print(
                        f"  {_fmt_ts(evt['start'])} → {_fmt_ts(evt['end'])}  {evt['text']}",
                        file=sys.stderr,
                        flush=True,
                    )
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)

    if args.format == "srt":
        out = ""
        for i, seg in enumerate(segments, 1):
            out += (
                f"{i}\n"
                f"{_fmt_ts(seg['start'], srt=True)} --> {_fmt_ts(seg['end'], srt=True)}\n"
                f"{seg['text']}\n\n"
            )
    else:
        out = " ".join(s["text"] for s in segments).strip() + "\n"

    if args.output:
        Path(args.output).write_text(out, encoding="utf-8")
        if not args.quiet:
            n_chars = len(out.rstrip())
            n_segs = len(segments)
            lang = info["language"] if info else "?"
            print(
                f"\nWrote {n_chars} chars / {n_segs} segments (lang={lang}) to {args.output}",
                file=sys.stderr,
            )
    else:
        sys.stdout.write(out)
        sys.stdout.flush()


def _run_assistant(args: argparse.Namespace) -> None:
    import queue as _queue

    from local_mind.assistant import get_engine
    from local_mind.config import settings

    if args.no_confirm:
        settings.assistant_require_confirmation = False

    engine = get_engine()

    if args.command:
        result = engine.run_command(args.command, speak=not args.no_speak)
        print(result.get("speech", ""))
        if result.get("detail") and result["detail"] != result.get("speech"):
            print(result["detail"])
        sys.exit(0 if result.get("ok") else 1)

    def _print(evt: dict) -> None:
        kind = evt.get("kind", "?")
        if kind == "state":
            print(f"[state] {evt.get('state')}")
        elif kind == "wake":
            print(f"[wake]  {evt.get('model')} ({evt.get('score', 0):.2f})")
        elif kind == "transcript":
            print(f"[you]   {evt.get('text')}")
        elif kind == "action":
            result = evt.get("result", {})
            ok = "ok" if result.get("ok") else "fail"
            print(f"[do]    {evt.get('intent')} [{ok}] — {result.get('speech', '')}")
        elif kind == "speech":
            pass
        elif kind == "error":
            print(f"[err]   {evt.get('message')}", file=sys.stderr)
        elif kind == "info":
            print(f"[info]  {evt.get('message')}")

    q = engine.events.subscribe()
    engine.start()
    status = engine.status()
    print("─────────────────────────────────────────────")
    print(" LocalMind Assistant — press Ctrl+C to stop.")
    print(f"   wake word : {status['wake_word']}   (available: {status['wake_available']})")
    print(f"   hotkey    : {status['hotkey']}")
    print(f"   apps known: {status['app_count']}")
    print("─────────────────────────────────────────────")

    try:
        while True:
            try:
                evt = q.get(timeout=0.5)
            except _queue.Empty:
                continue
            _print(evt)
    except KeyboardInterrupt:
        print("\nStopping…")
    finally:
        engine.stop()


if __name__ == "__main__":
    main()
