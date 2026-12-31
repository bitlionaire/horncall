"""Command line: python -m approver <command>."""

from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.parse

from . import __version__, agents as agent_registry, crypto, phones, protocol
from .config import Config, State, config_path, forget_serve, home_dir, write_secret
from .link import Link
from .transport import Ntfy

RETIRED_AGENTS = ("crush",)  # no longer supported; their old hooks may still be installed (install.RETIRED)

PAIR_SCHEME = "horncall://pair"


def pairing_uri(config: Config) -> str:
    # ':' and '/' left as they are: a smaller QR, and every app version decodes it the same (URLDecoder).
    query = urllib.parse.urlencode({"v": 1, "s": config.server, "k": config.key, "d": config.device_name}, safe=":/")
    return f"{PAIR_SCHEME}?{query}"


def print_qr(uri: str, say=print) -> bool:
    """The pairing QR drawn in the terminal (works over SSH). False when qrcode isn't installed."""
    try:
        import io
        import qrcode
    except ImportError:
        say("(install 'qrcode' to see a QR code here)")
        return False
    qr = qrcode.QRCode(border=1)
    qr.add_data(uri)
    out = io.StringIO()
    qr.print_ascii(out=out, invert=True)
    say(out.getvalue().rstrip("\n"))
    return True


def open_qr_page(uri: str, device: str) -> str | None:
    """Writes ~/.horncall/pair-qr.html (the QR, the link, a warning) and opens it in the browser.
    The path, or None when there is no screen (SSH, a Linux box without a desktop) or qrcode is missing."""
    import html
    import os
    import webbrowser
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return None  # a remote machine: the page would open on a screen nobody looks at
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None  # webbrowser would pick a text browser here and hang the AI's tool call
    try:
        import qrcode
        from qrcode.image.svg import SvgPathImage
        svg = qrcode.make(uri, image_factory=SvgPathImage, box_size=14).to_string(encoding="unicode")
    except ImportError:
        return None
    page = home_dir() / "pair-qr.html"
    write_secret(page,
        "<!doctype html><meta charset='utf-8'><title>Horncall pairing</title>"
        "<body style='font-family:sans-serif;background:#101214;color:#F1F3F5;text-align:center;padding:24px'>"
        f"<h2>Pair {html.escape(device)} with your phone</h2>"
        "<p>In the Horncall app: <b>Add computer</b> &rsaquo; <b>Scan QR</b></p>"
        f"<div style='background:#fff;display:inline-block;padding:16px;border-radius:12px'>{svg}</div>"
        f"<p style='word-break:break-all;color:#A7AFBA;font-size:13px'>{html.escape(uri)}</p>"
        "<p style='color:#E8BD62'>Keep it to yourself: it holds this computer's key. Close this page when done.</p>")
    try:
        opened = webbrowser.open(page.as_uri())
    except Exception:
        opened = False
    return str(page) if opened else None


def command() -> str:
    """How the user runs us: `horncall` (pip/pipx) or `approver` (plugin folder, also /horncall:approver)."""
    from . import install
    return "horncall" if install.packaged() else "approver"


def _require_config() -> Config:
    config = Config.load()
    if config is None:
        sys.exit(f"Not paired yet. Run: {command()} pair")
    return config


def cmd_pair(args) -> None:
    existing = Config.load()
    if existing and not args.new:
        config = existing
        if not getattr(args, "open", False):
            print("Already paired — showing the existing code (use --new for a fresh key).")
    else:
        forget_serve()  # a new key starts with nothing allowed
        config = Config(key=crypto.new_key())
    if args.server:
        config.server = args.server
    if args.name:
        config.device_name = args.name
    phones.open_pairing(config)  # a new phone may join with its first signed answer
    config.save()

    uri = pairing_uri(config)
    if getattr(args, "open", False):
        # Run by the AI (/horncall:approver pair): the QR opens on the screen and the model gets one line, never the
        # key (it would be sent to the AI's servers) nor the QR (thousands of tokens) - owner 2026-11-13.
        page = open_qr_page(uri, config.device_name)
        if page:
            print(f"The pairing QR is open in your browser ({page}). Scan it in the Horncall app: Add computer. "
                  f"A new phone can join for the next {phones.PAIRING_WINDOW_S // 60} min.")
        else:
            print(f"Could not show the QR on this screen. Run `{command()} pair` in a terminal to see it.")
        return
    if print_qr(uri):
        try:
            import qrcode
            from qrcode.image.svg import SvgPathImage
            svg = home_dir() / "pair-qr.svg"
            write_secret(svg, qrcode.make(uri, image_factory=SvgPathImage).to_string(encoding="unicode"))
            print(f"QR also saved to: {svg}")
        except (ImportError, OSError):
            pass
    print("\nScan it in the Horncall app, or paste this code:\n")
    print(uri)
    print("\nKeep it to yourself: it holds this PC's key (whoever has it can read your requests). Don't share screenshots of it.")
    print(f"\nDevice: {config.device_name}   Server: {config.server}")
    print(f"For the next {phones.PAIRING_WINDOW_S // 60} min a new phone joins with its first answer "
          "(answer one request or send a test).")
    from . import autoupdate
    if autoupdate.describe() == "off":
        print(f"\nTip: let new Horncall versions install themselves: {command()} autoupdate on")


def cmd_unpair(args) -> None:
    forget_serve()
    config_path().unlink(missing_ok=True)
    State().save()
    print("Unpaired. The key has been deleted.")


PC_OFF = -1  # pc_state value for "this PC is switched off" (0 = sends, a unix time = paused until then)


def _was_paused() -> bool:
    return (State.load().paused_until or 0) > time.time()


def _announce_pc_state(config: Config, paused_until: float) -> None:
    """Tells the phone whether this PC sends to it: 0 = sends, PC_OFF = off, else paused until that unix time.
    Apps 0.8.0+ show it next to the PC; older apps ignore the message."""
    try:
        Link(config.key, config.server).send_pc_state(config.device_name, int(paused_until))
    except Exception as exc:  # the phone just won't show it: nothing else depends on this
        print(f"(The phone could not be told: {exc.__class__.__name__}.)")


def _pause_pc(hours: float) -> None:
    """`off --hours N` and its alias `pause [N]`: this PC sends nothing for N hours, then sends again."""
    config = _require_config()
    state = State.load()
    if state.mode != "on" or (state.on_until is not None and time.time() >= state.on_until):
        # Also when `on --hours N` has run out: pausing it would tell the phone "sends again at HH:MM" in vain.
        sys.exit(f"Already off — nothing goes to the phone (start with: {command()} on).")
    if not 0 < hours <= 24:
        sys.exit(f"Give more than 0 and at most 24 hours (to stop for longer: {command()} off).")
    state.paused_until = time.time() + hours * 3600
    state.save()
    _announce_pc_state(config, state.paused_until)
    print(f"This PC sends nothing to the phone until {time.strftime('%H:%M', time.localtime(state.paused_until))}: "
          f"the AI asks here. Send again now: {command()} on")


def cmd_pause(args) -> None:
    _pause_pc(args.hours)


def cmd_resume(args) -> None:
    config = _require_config()
    state = State.load()
    was = _was_paused()
    state.paused_until = None
    state.save()
    if was:
        _announce_pc_state(config, 0)
    print("This PC sends to the phone again." if state.mode == "on" else f"Switched off: {command()} on")


def cmd_on(args) -> None:
    config = _require_config()
    until = time.time() + args.hours * 3600 if args.hours else None
    State(mode="on", on_until=until, on_since=time.time()).save()
    _announce_pc_state(config, 0)
    suffix = f" for {args.hours:g} h" if args.hours else ""
    print(f"Approver ON{suffix} — permission requests go to your phone.")
    from . import pcdialog
    if not pcdialog.can_show():
        config = Config.load()
        wait = f"{config.noscreen_wait_s} s, then they ask here in the terminal" if config.noscreen_wait_s else \
            "up to the full timeout (phone only)"
        print(f"No screen here (SSH?): Codex, Gemini, Copilot and CodeBuddy wait for the phone {wait}. "
              f"Change: {command()} noscreen <seconds>|off")


def cmd_off(args) -> None:
    if args.hours is not None:
        _pause_pc(args.hours)
        return
    State(mode="off").save()
    config = Config.load()
    if config is not None:
        _announce_pc_state(config, PC_OFF)
    print("Approver OFF — the AI asks here, as usual.")


def cmd_replies(args) -> None:
    config = _require_config()
    config.send_replies = args.switch == "on"
    config.save()
    if config.send_replies:
        print("Replies ON — when a task ends, the phone shows the first lines of the AI's answer "
              "(plain text, encrypted, at most 1500 characters).")
    else:
        print("Replies OFF — the phone only hears that the task is done.")


def cmd_codex_review(args) -> None:
    config = _require_config()
    if args.mode is None:
        print(f"codex auto-review: {config.codex_auto_review}")
        return
    config.codex_auto_review = args.mode
    config.save()
    if args.mode == "follow":
        print("Codex \"Approve for me\": its own reviewer decides, no card on the phone (risky commands still come). "
              "Detected from Codex's session file: best effort.")
    else:
        print("Codex: every permission question goes to the phone, also in \"Approve for me\".")


def cmd_deny_stops(args) -> None:
    config = _require_config()
    if args.switch is not None:
        config.deny_stops = args.switch == "on"
        config.save()
    if config.deny_stops:
        print("deny-stops: on - a deny from the phone also stops Claude Code and Copilot until you write to them again.")
    else:
        print("deny-stops: off - after a deny the AI does not retry or work around it, and goes on with the rest "
              "of the task if it can.")


REMOTE_MAX_MIN = 120


def remote_line(config) -> str:
    if not config.remote:
        return "remote: off - a finished task only reports to the phone"
    return (f"remote: on - a finished task waits up to {config.remote_wait_min} min for the next instruction "
            "from the phone (only while approvals go to the phone) and sends the start of the AI's answer "
            "(encrypted, max 1500 characters)")


def cmd_remote(args) -> None:
    config = _require_config()
    if args.action in ("on", "off"):
        config.remote = args.action == "on"
    elif args.action == "wait":
        if args.minutes is None or not args.minutes.isdigit() or not 1 <= int(args.minutes) <= REMOTE_MAX_MIN:
            print(f"Give minutes from 1 to {REMOTE_MAX_MIN}, e.g. {command()} remote wait 30")
            sys.exit(1)
        config.remote_wait_min = int(args.minutes)
    if args.action is not None:
        config.save()
    print(remote_line(config))


def cmd_pcdialog(args) -> None:
    config = _require_config()
    config.pc_dialog = args.switch == "on"
    config.save()
    if config.pc_dialog:
        print("PC window ON — requests from Codex, Gemini and Copilot also open a small window here; the first answer counts.")
    else:
        print("PC window OFF — while requests go to the phone, those from Codex, Gemini and Copilot go to the phone only.")


def cmd_noscreen(args) -> None:
    config = _require_config()
    value = args.value.lower()
    if value == "off":
        config.noscreen_wait_s = 0
    elif value.isdigit() and int(value) >= 10:
        config.noscreen_wait_s = int(value)
    else:
        print("Give seconds (10 or more), or off.")
        sys.exit(1)
    config.save()
    if config.noscreen_wait_s:
        print(f"Without a screen (SSH): the phone gets {config.noscreen_wait_s} s, then the AI asks in the terminal.")
    else:
        print("Without a screen (SSH): phone only, up to the full timeout.")


def cmd_phones(args) -> None:
    config = _require_config()
    from . import phones
    if args.action == "forget":
        hits = phones.find(config, args.key or "")
        if len(hits) != 1:
            print(f"{'No' if not hits else len(hits)} trusted phone(s) match '{args.key}'. Give more of the key, as listed by: "
                  f"{command()} phones")
            sys.exit(1)
        if len(config.phones) == 1:
            print(f"That is the only trusted phone: answers would stop counting. Pair a new phone first ({command()} pair).")
            sys.exit(1)
        config.phones.remove(hits[0])
        config.save()
        print(f"Forgotten: {crypto.fingerprint(hits[0]['pub'])} — its answers no longer count.")
        return
    if not config.phones:
        print("No phone trusted yet: the first phone that answers with Horncall 0.5.5+ becomes trusted.")
        return
    day = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "—"  # noqa: E731
    print("Trusted phones (only their signed answers count):")
    for p in config.phones:
        print(f"  {crypto.fingerprint(p['pub'])}   added {day(p.get('added'))}   last answer {day(p.get('last'))}")
    print(f"Remove one (e.g. an old phone or reinstall): {command()} phones forget <start of its key>")


def cmd_serve_task(args) -> None:
    """`serve --install-task` / `--uninstall-task` (+ `--dry-run`): start at logon, see autostart.py."""
    from pathlib import Path
    from . import autostart
    if args.install_task and args.uninstall_task:
        sys.exit("Choose one: --install-task or --uninstall-task.")
    if args.action is not None:
        sys.exit("--install-task and --uninstall-task cannot be combined with a serve sub-command.")
    if not (args.install_task or args.uninstall_task):
        sys.exit("--dry-run needs --install-task or --uninstall-task (plain `serve --dry-run` changes nothing and is refused).")
    where = f"HKCU\\{autostart.RUN_KEY}, value '{autostart.VALUE_NAME}'"
    try:
        autostart.require_windows()
        if args.uninstall_task:
            if args.dry_run:
                print(f"Dry run, nothing changed. This would remove {where} and {autostart.launcher_path()}")
                return
            removed = autostart.uninstall()
            print("Removed: serve no longer starts at your logon." if removed else "serve was not set to start at logon.")
            return
        config = _require_config()
        if not config.serve["projects"]:
            sys.exit(f"Not installed: no folder is allowed yet. Add one first: {command()} serve allow-dir <path>")
        # This interpreter, not the hooks' base one: serve needs the packages of the private venv (or pip's).
        python = Path(sys.executable)
        if not python.with_name("pythonw.exe").is_file():
            sys.exit(f"Not installed: no pythonw.exe next to {python}; serve would open a console window.")
        plugin_dir = Path(__file__).resolve().parent.parent
        if args.dry_run:
            print(f"Dry run, nothing changed. This would set {where} to:")
            print(autostart.run_command(str(python), str(autostart.launcher_path())))
            return
        autostart.install(str(python), str(plugin_dir))
    except ValueError as exc:
        print(f"Not allowed: {exc}")
        sys.exit(1)
    except OSError as exc:
        print(f"Autostart not changed (Windows refused it: {exc}).")
        sys.exit(1)
    print("Installed: serve starts at your logon, without a console window (no administrator needed).")
    print(f"Remove it: {command()} serve --uninstall-task")


def cmd_serve(args) -> None:
    if args.install_task or args.uninstall_task or args.dry_run:
        return cmd_serve_task(args)
    if args.action is None:  # plain `serve`: run the loop
        from . import serve
        sys.exit(serve.main())
    config = _require_config()
    from . import catalog
    try:
        if args.action == "allow-dir":
            ais = [a.strip() for a in args.ai.split(",") if a.strip()] if args.ai is not None else catalog.supported_ais()
            project = catalog.add_dir(config, args.path, ais, args.name, args.auto)
            config.save_serve()
            print(f"Allowed for the phone: {project.name}  ({', '.join(project.ais)})  id {project.pid}")
            if project.auto:
                print("AUTO: tasks from the phone in this folder run without questions. Only this PC can set that.")
            return
        if args.action == "allow-ai":
            catalog.allow_ai(config, args.name)
            config.save_serve()
            print(f"The phone may now see {args.name}. Each folder still needs it: {command()} serve allow-dir <path> --ai ...")
            return
        if args.action == "remove":
            entry = catalog.remove(config, args.key)
            config.save_serve()
            print(f"Removed from the phone's list: {entry['name']}")
            return
    except ValueError as exc:
        print(f"Not allowed: {exc}")
        sys.exit(1)
    if not config.serve["projects"]:
        print(f"Nothing is allowed: the phone can start no task. Add a folder: {command()} serve allow-dir <path>")
        return
    print(f"AIs the phone may see: {', '.join(config.serve['ais']) or 'none'}")
    print("Folders the phone may start tasks in:")
    for entry in config.serve["projects"]:
        pid = protocol.project_id(entry["path"])
        missing = "  (folder missing: not offered)" if not os.path.isdir(entry["path"]) else ""
        mode = "  AUTO (no questions asked)" if entry.get("auto") else ""
        print(f"  {pid}  {entry['name']}  [{', '.join(entry['ais'])}]{mode}{missing}")
    print(f"Remove one: {command()} serve remove <name or id>")


def cmd_status(args) -> None:
    if getattr(args, "json", False):
        import json
        from . import statusjson
        print(json.dumps(statusjson.build(args.folder)))  # ASCII escapes: safe in any console code page
        return
    config = Config.load()
    state = State.load()
    if config is None:
        print(f"Horncall {__version__} · not paired yet — run: {command()} pair")
        print(f"home:   {home_dir()}")
        return
    reachable = Ntfy(config.server).ping()
    for line in status_summary(config, state, reachable):
        print(line)
    print("\nDetails:")
    print(f"home:   {home_dir()}")
    print(f"paired: yes  device={config.device_name}")
    print(f"server: {config.server}  reachable={'yes' if reachable else 'NO'}")
    print(f"timeout: {config.timeout_s}s, on timeout: {config.on_timeout}")
    print(f"replies: {'on — a finished task sends the start of the answer' if config.send_replies else 'off'}"
          f"  (change: {command()} replies on|off)")
    window = "on — Codex/Gemini/Copilot/CodeBuddy requests also open a window here" if config.pc_dialog else         "off (back on: the phone app's switch, or pcdialog on)"
    print(f"pc window: {window}"
          f"  (change: {command()} pcdialog on|off)")
    review = ("follow — in \"Approve for me\" Codex's reviewer decides, risky commands still ask the phone"
              if config.codex_auto_review == "follow" else "always-ask — every Codex permission question asks the phone")
    print(f"codex auto-review: {review}  (change: {command()} codex-review follow|always-ask)")
    print(f"{remote_line(config)}  (change: {command()} remote on|off|wait N)")
    from . import pcdialog
    no_screen = f"{config.noscreen_wait_s} s on the phone, then the terminal" if config.noscreen_wait_s else "phone only"
    here = "" if pcdialog.can_show() else "  <- this machine has no screen"
    print(f"no screen: {no_screen}{here}  (change: {command()} noscreen <s>|off)")
    if config.phones:
        keys = ", ".join(crypto.fingerprint(p["pub"]) for p in config.phones)
        print(f"phones: {len(config.phones)} trusted (key {keys}) — only their signed answers count"
              + (f"  (list / forget: {command()} phones)" if len(config.phones) > 1 else ""))
    else:
        print("phones: none signed yet — the first phone with Horncall 0.5.5+ that answers becomes trusted")
    from . import install, setup
    claude = [how for how, has in (("plugin", setup.claude_plugin_installed()), ("settings.json", install.claude_installed()),
                                   ("status line for HP", install.claude_statusline_installed())) if has]
    agents = ([f"claude ({' + '.join(claude)})"] if claude else []) + [
        name for name, (_, _, has) in install.INSTALLERS.items() if has() and name not in ("claude", "claude-statusline")]
    print(f"agents: {', '.join(agents) or 'none — run setup'}")
    from . import compat
    for warning in compat.floor_warnings([a.split(" ")[0] for a in agents]):
        print(f"warning: {warning}")
    for name in (a.split(" ")[0] for a in agents):
        if install.outdated(name):
            print(f"warning: {name} hooks are from an older version (the phone cannot send it instructions) — run: "
                  f"{command()} setup")
    if "plugin" in claude:
        # The hooks.json Claude really runs: its cached copy of a ZIP install, else this install's own file.
        root = install.zip_install_root()
        copy = install.claude_plugin_copy(root) if root else None
        from . import update
        used = (copy / "hooks" / "hooks.json") if copy else (root or update.INSTALL_ROOT) / "plugin" / "hooks" / "hooks.json"
        direct = install.direct_hooks_python(used)
        if direct is not None and not direct.is_file():
            print(f"warning: Claude's hooks start {direct}, which is gone — run: {command()} setup")
        elif direct is None and not setup.git_bash_found():  # direct hooks need no Git Bash
            print("warning: Claude Code runs the plugin's hooks with Git Bash, which is missing here — install Git for "
                  f"Windows (git-scm.com), or use hooks in settings.json instead: {command()} install claude")
    from . import autoupdate
    auto = autoupdate.describe()
    print(f"auto-update: {auto}" + (f"  (turn on: {command()} autoupdate on)" if auto == "off" else ""))
    latest =(Ntfy(config.server).latest_versions() or {}).get("plugin", {})
    if _newer(latest.get("version", ""), __version__):
        print(f"update: plugin {latest['version']} is available — run: {command()} update")


def status_summary(config: Config, state: State, reachable: bool, now: float | None = None) -> list[str]:
    """The three plain lines on top of `status`: version and phone, where requests go, the server."""
    now = time.time() if now is None else now
    clock = lambda t: time.strftime("%H:%M", time.localtime(t))  # noqa: E731
    if state.mode != "on" or (state.on_until and state.on_until <= now):
        where = f"Off — the AI asks here on the PC. To the phone: {command()} on"
    elif (state.paused_until or 0) > now:
        where = f"This PC sends nothing to the phone until {clock(state.paused_until)}. Send again now: {command()} on"
    else:
        where = "Requests go to the phone" + (f" until {clock(state.on_until)}" if state.on_until else "") + \
            f". Back to the PC: {command()} off"
    server = "Server reachable." if reachable else f"Server NOT reachable ({config.server}): requests cannot reach the phone."
    return [f"Horncall {__version__} · paired with the phone (this PC: {config.device_name})", where, server]


def _newer(candidate: str, current: str) -> bool:
    """'0.3.0' > '0.2.1'; anything unparsable counts as not newer."""
    try:
        return tuple(map(int, candidate.split("."))) > tuple(map(int, current.split(".")))
    except ValueError:
        return False


def cmd_test(args) -> None:
    config = _require_config()
    link = Link(config.key, config.server)
    request = protocol.build_request(
        {"tool_name": "Test", "tool_input": {"description": "Test from approver CLI",
                                              "message": "Ready for requests?"}, "cwd": None},
        config.device_name, args.timeout, config.max_preview_chars)
    request["label"] = "Test"  # without a chat behind it the phone showed it as "Unknown unit"
    print(f"Sending test request {request['id']} — answer it on the phone (waiting {args.timeout}s)…")
    response = link.request_and_wait(request, time.time() + args.timeout)
    if response is None:
        print("No answer (timeout).")
        sys.exit(1)
    print(f"Answer: {response['decision'].upper()} via {response.get('via')}")


def cmd_sim(args) -> None:
    """Pretend to be the phone: receive requests in this terminal and answer them."""
    config = _require_config()
    link = Link(config.key, config.server)
    print(f"Phone simulator listening on {config.server} … (Ctrl+C to stop)")
    deadline = time.time() + 365 * 24 * 3600
    try:
        for message in link.listen_requests(int(time.time()), deadline):
            if message.get("type") == "cancel":
                print(f"\n[cancelled {message.get('id')}: {message.get('reason')}]")
                continue
            if message.get("type") != "request":
                continue
            danger = " !!! DANGER !!!" if message.get("risk") == "danger" else ""
            print("\n" + "=" * 60)
            who = " · ".join(x for x in (message.get("label"), message.get("session")) if x)
            print(f"«Awaiting orders»  {who + ' — ' if who else ''}{message.get('device')} / {message.get('project')}{danger}")
            print(f"{message.get('title')}")
            if message.get("description"):
                print(f"  ({message['description']})")
            print("-" * 60)
            print(message.get("preview", ""))
            print("-" * 60)
            if args.auto:
                decision = args.auto
            else:
                answer = input("Allow? [y]es / [n]o: ").strip().lower()
                decision = "allow" if answer in ("y", "t", "yes", "tak") else "deny"
            link.send_response(message["id"], decision, "button")
            print("→ «Moving out!»" if decision == "allow" else "→ «Negative.»")
    except KeyboardInterrupt:
        print()


def cmd_name(args) -> None:
    """Label a project folder; every Claude session working there signs its orders with it."""
    config = _require_config()
    key = protocol.path_key(args.path or os.environ.get("HORNCALL_CWD") or os.getcwd())
    if args.clear:
        config.labels.pop(key, None)
        config.save()
        print(f"Label removed for {key}")
    elif args.label:
        config.labels[key] = " ".join(args.label).strip()
        config.save()
        print(f"Requests from {key} will be signed: «{config.labels[key]}»")
    else:
        print(f"{key}: «{config.labels[key]}»" if key in config.labels else f"No label for {key}")
        for other, label in sorted(config.labels.items()):
            if other != key:
                print(f"  {other}: «{label}»")


def cmd_hook(args) -> None:
    from .hook import main
    sys.exit(main(args.agent))


def cmd_posttool(args) -> None:
    from .hook import main_posttool
    sys.exit(main_posttool(args.agent))


def cmd_event(args) -> None:
    from .hook import main_event
    sys.exit(main_event(args.agent, args.state))


def cmd_install(args) -> None:
    from . import install
    if args.print:
        # Show, don't touch: exactly what would be added or replaced, and where.
        for path, part in install.preview(args.agent):
            print(f"# {path}  (merged in; your other settings stay; one-time backup: {path.name}.horncall-backup)")
            print(part)
        return
    if args.agent == "claude":
        from . import setup
        if setup.claude_plugin_installed():
            sys.exit("Claude Code already has the Horncall plugin (it brings these hooks). "
                     "Remove it first (/plugin uninstall horncall@horncall) to use settings.json hooks instead.")
    do, _, _ = install.INSTALLERS[args.agent]
    path = do()
    if args.agent == "claude-statusline":
        print(f"Claude Code status line set in {path} — Claude's plan limits now reach the phone's HP bar.")
        print("It shows from Claude's next reply (a status line you had before keeps showing).")
        return
    print(f"{args.agent}: Horncall hook added to {path}")
    print(f"Restart that tool. Its permission questions go to the phone while `{command()} on` is set.")
    if args.agent in ("codex", "codebuddy"):
        print(install.REAPPROVE_NOTE)


def cmd_update(args) -> None:
    from . import update
    from .config import DEFAULT_SERVER
    config = Config.load()
    if args.auto:
        # Started in the background by the launcher (autoupdate.py): only a ZIP install with the switch on, and
        # whatever happens goes to hook.log, never to a terminal.
        from . import autoupdate
        from .hook import log
        if autoupdate.kind() != "zip" or not autoupdate.is_on():
            return
        said: list[str] = []
        try:
            code = update.run(config.server if config else DEFAULT_SERVER, say=said.append)
        except (update.UpdateError, OSError) as exc:
            code, said = 1, [f"failed, nothing installed: {exc}"]
        log("auto-update", code=code, said=" / ".join(said)[:300])
        return
    try:
        sys.exit(update.run(config.server if config else DEFAULT_SERVER))
    except (update.UpdateError, OSError) as exc:
        sys.exit(f"Update failed, nothing installed: {exc}")


def cmd_autoupdate(args) -> None:
    from . import autoupdate
    if args.switch is None:
        print(f"automatic updates: {autoupdate.describe()}")
        return
    print(autoupdate.switch(args.switch == "on"))


def cmd_setup(args) -> None:
    from . import setup
    sys.exit(setup.run())


def cmd_uninstall(args) -> None:
    from . import install
    if args.agent != "all":
        undo = install.RETIRED.get(args.agent) or install.INSTALLERS[args.agent][1]
        print(f"{args.agent}: hook removed" if undo() else f"{args.agent}: no Horncall hook found")
        return
    # Everything this installation added: hooks of every AI, the Claude plugin, the program folder.
    from . import setup, vscode_ext
    for name, (_, undo, _) in install.INSTALLERS.items():
        print(f"{name}: removed" if undo() else f"{name}: nothing to remove")
    for name, undo in install.RETIRED.items():
        if undo():
            print(f"{name}: removed")
    print(setup.uninstall_claude_plugin())
    try:
        print("VS Code extension: removed" if vscode_ext.remove() else "VS Code extension: nothing to remove")
    except OSError as exc:
        print(f"VS Code extension: not removed ({exc}) - close VS Code and delete it from {vscode_ext.extensions_dir()}")
    print(setup.remove_app_dir())
    print(f"Your pairing and settings stay in {home_dir()} — delete that folder too to remove everything "
          "(or run: approver unpair).")


def build_parser(prog: str = "approver") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description="Horncall")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("pair", help="create a key and show the pairing QR code")
    p.add_argument("--new", action="store_true", help="generate a new key even if already paired")
    p.add_argument("--server", help="ntfy server URL (default: the Horncall relay)")
    p.add_argument("--name", help="device name shown on the phone")
    p.add_argument("--open", action="store_true",
                   help="show the QR in the browser and print one line (used by /horncall:approver: no key in the chat)")
    p.set_defaults(func=cmd_pair)

    sub.add_parser("setup", help="guided setup: hook up the AI tools, pair the phone, send a test")\
        .set_defaults(func=cmd_setup)
    p = sub.add_parser("update", help="install the newest signed plugin release from the relay")
    p.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)  # the launcher's daily background run
    p.set_defaults(func=cmd_update)
    p = sub.add_parser("autoupdate", help="new plugin versions install themselves (on/off; no argument: show)")
    p.add_argument("switch", nargs="?", choices=["on", "off"])
    p.set_defaults(func=cmd_autoupdate)
    sub.add_parser("unpair", help="delete the key").set_defaults(func=cmd_unpair)

    p = sub.add_parser("on", help="forward permission requests to the phone")
    p.add_argument("--hours", type=float, help="switch back off automatically after N hours")
    p.set_defaults(func=cmd_on)

    p = sub.add_parser("off", help="use the normal dialog on this PC")
    p.add_argument("--hours", type=float, help="only for N hours (at most 24), then requests go to the phone again")
    p.set_defaults(func=cmd_off)
    p = sub.add_parser("status", help="show pairing and mode")
    p.add_argument("--json", action="store_true", help="one JSON object for other tools (no secrets)")
    p.add_argument("--folder", help="with --json: also tell whether the phone may use this folder")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("replies", help="send the start of the AI's answer with the task-done note (off by default)")
    p.add_argument("switch", choices=["on", "off"])
    p.set_defaults(func=cmd_replies)
    p = sub.add_parser("pcdialog", help="Codex/Gemini/Copilot requests also open a window on this PC (on by default)")
    p.add_argument("switch", choices=["on", "off"])
    p.set_defaults(func=cmd_pcdialog)
    p = sub.add_parser("pause", help="same as off --hours N (default 2): this PC sends nothing for a while")
    p.add_argument("hours", nargs="?", type=float, default=2)
    p.set_defaults(func=cmd_pause)
    sub.add_parser("resume", help="end a pause of this PC").set_defaults(func=cmd_resume)
    p = sub.add_parser("codex-review", help="Codex \"Approve for me\": follow its reviewer (no cards) or always ask the phone")
    p.add_argument("mode", nargs="?", choices=["follow", "always-ask"])
    p.set_defaults(func=cmd_codex_review)
    p = sub.add_parser("deny-stops", help="a deny from the phone stops Claude Code's and Copilot's turn (on, default) or lets it go on without that step (off)")
    p.add_argument("switch", nargs="?", choices=["on", "off"])
    p.set_defaults(func=cmd_deny_stops)
    p = sub.add_parser("remote", help="a finished task waits for the next instruction from the phone (on, default), "
                                      "off, or wait N = minutes to wait")
    p.add_argument("action", nargs="?", choices=["on", "off", "wait"])
    p.add_argument("minutes", nargs="?")
    p.set_defaults(func=cmd_remote)
    p = sub.add_parser("noscreen", help="where no PC window can open (SSH): seconds for the phone before the terminal asks")
    p.add_argument("value", help="seconds (default 120), or off = phone only")
    p.set_defaults(func=cmd_noscreen)
    p = sub.add_parser("phones", help="list trusted phones, or forget one (old phone, reinstalled app)")
    p.add_argument("action", nargs="?", choices=["list", "forget"], default="list")
    p.add_argument("key", nargs="?", help="start of the key fingerprint to forget, e.g. EA:85")
    p.set_defaults(func=cmd_phones)
    p = sub.add_parser("serve", help="run the loop that starts tasks from the phone; sub-commands set which folders and AIs it may use "
                                      "(empty = nothing)")
    p.add_argument("--install-task", action="store_true", help="start serve at your logon (Windows, current user, no administrator needed)")
    p.add_argument("--uninstall-task", action="store_true", help="stop starting serve at logon")
    p.add_argument("--dry-run", action="store_true", help="with --install-task/--uninstall-task: print what would change, change nothing")
    p.set_defaults(func=cmd_serve)
    serve_sub = p.add_subparsers(dest="action", required=False)
    q = serve_sub.add_parser("allow-dir", help="allow a project folder for the phone")
    q.add_argument("path", help="project folder (must exist)")
    q.add_argument("--ai", help="comma list of AIs for this folder (default: all supported)")
    q.add_argument("--name", help="name the phone shows (default: the folder name)")
    q.add_argument("--auto", action="store_true", help="AUTO: tasks from the phone here run without questions (PC only)")
    q.set_defaults(func=cmd_serve)
    q = serve_sub.add_parser("allow-ai", help="let the phone see an AI (each folder still needs it)")
    q.add_argument("name")
    q.set_defaults(func=cmd_serve)
    serve_sub.add_parser("list", help="show what the phone may start").set_defaults(func=cmd_serve)
    q = serve_sub.add_parser("remove", help="forget a folder by name or id")
    q.add_argument("key")
    q.set_defaults(func=cmd_serve)

    p = sub.add_parser("test", help="send a test request to the phone")
    p.add_argument("--timeout", type=int, default=60)
    p.set_defaults(func=cmd_test)

    p = sub.add_parser("sim", help="phone simulator in the terminal")
    p.add_argument("--auto", choices=["allow", "deny"], help="answer automatically")
    p.set_defaults(func=cmd_sim)

    p = sub.add_parser("name", help="sign requests from a project folder with a label")
    p.add_argument("label", nargs="*", help="label text; empty = show current label")
    p.add_argument("--clear", action="store_true", help="remove the label")
    p.add_argument("--path", help="project folder (default: current directory)")
    p.set_defaults(func=cmd_name)

    p = sub.add_parser("hook", help="permission hook entry point (called by the AI agent)")
    p.add_argument("agent", nargs="?", default="claude", choices=list(agent_registry.AGENTS))
    p.set_defaults(func=cmd_hook)

    p = sub.add_parser("event", help="task start/end hook entry point (called by the AI agent)")
    p.add_argument("agent", choices=list(agent_registry.AGENTS))
    p.add_argument("state", choices=["working", "idle"])
    p.set_defaults(func=cmd_event)

    p = sub.add_parser("posttool", help="after-tool hook: drop the phone card of a question answered on the PC")
    p.add_argument("agent", nargs="?", default="claude", choices=list(agent_registry.AGENTS))
    p.set_defaults(func=cmd_posttool)

    agents = list(agent_registry.AGENTS) + ["claude-statusline"]
    p = sub.add_parser("install", help="connect an AI agent to the phone")
    p.add_argument("agent", choices=agents, help="claude: hooks in Claude's settings.json (instead of the plugin); "
                                                 "claude-statusline: Claude's plan limits for the phone's HP bar")
    p.add_argument("--print", action="store_true", help="only show what would be written, change nothing")
    p.set_defaults(func=cmd_install)
    p = sub.add_parser("uninstall", help="disconnect an AI agent, or 'all' to remove everything Horncall added")
    # RETIRED agents stay removable (a hook an older version added) but are not listed in the help.
    p.add_argument("agent", choices=agents + list(RETIRED_AGENTS) + ["all"], metavar="{%s}" % ",".join(agents + ["all"]))
    p.set_defaults(func=cmd_uninstall)

    def cmd_help(_args) -> None:
        """Everyday commands first, then the rest with their one-line help (the skill points here: SKILL.md stays short)."""
        everyday = ("pair", "on", "off", "status")
        internal = {"hook", "event", "posttool", "sim"}
        helps = {a.dest: a.help for a in sub._choices_actions}
        print("Everyday:")
        for name in everyday:
            print(f"  {name:13} {helps.get(name, '')}")
        print("Advanced:")
        for name, text in helps.items():
            if name not in everyday and name not in internal and name != "help":
                print(f"  {name:13} {text}")
        print(f"Details of one command: {prog} <command> --help")

    sub.add_parser("help", help="list the commands").set_defaults(func=cmd_help)
    return parser


def main(argv: list[str] | None = None, prog: str = "approver") -> None:
    given = sys.argv[1:] if argv is None else argv
    if len(given) > 1 and given[0] in ("hook", "event", "posttool") and given[1] in RETIRED_AGENTS:
        return  # a hook an older version installed: no opinion (an argparse error, exit 2, would mean "deny")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    args = build_parser(prog).parse_args(argv)
    args.func(args)
