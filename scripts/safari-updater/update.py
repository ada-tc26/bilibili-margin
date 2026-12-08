#!/usr/bin/env python3
"""Local MARGIN Safari updater with periodic release checks."""

import argparse
from contextlib import closing
import ctypes
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import select
import shutil
import subprocess
import tempfile
from time import sleep, time
from threading import Event, Thread
from urllib.request import Request, urlopen

LABEL = "local.margin.safari.update"
LSREGISTER = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
SOURCE = "https://github.com/jiuyang5354/bilibili-margin.git"
RELEASE = "https://api.github.com/repos/jiuyang5354/bilibili-margin/releases/latest"
EXTENSION_ID = "local.margin.safari.Extension"
ADDON = Path("Contents/PlugIns/MARGIN Extension.appex")
HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("MARGIN_UPDATER_ROOT", str(HERE.parent.parent))).resolve()
DELIVERY = ROOT / "delivery/safari"
APP = DELIVERY / "MARGIN.app"
TEMPLATE = DELIVERY / "MARGIN"
STATE = DELIVERY / "updater-state"
PENDING = STATE / "pending"
PENDING_APP = PENDING / "MARGIN.app"
PROJECT = Path("MARGIN.xcodeproj/project.xcproj")
PATCH_PATHS = ("src/content/ui/hero-search.ts", "src/content/ui/command-palette.ts", "tests/search-return.mjs")
CHECK_INTERVAL = 15 * 60
RETRY_INTERVAL = 5 * 60
CHECK_INTERVALS = (5, 15, 30, 60, 360, 1440)


def run(*args, cwd=None):
    subprocess.run(args, check=True, cwd=cwd, timeout=900)


def output(*args, cwd=None):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT, cwd=cwd, timeout=30).strip()


def read_json(path):
    return json.loads(path.read_text())


def write_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value) + "\n")
    temp.replace(path)


def bundle_info(app):
    return plistlib.loads((app / "Contents/Info.plist").read_bytes())


def identity(app):
    run("/usr/bin/codesign", "--verify", "--deep", "--strict", str(app))
    details = output("/usr/bin/codesign", "-dv", "--verbose=4", str(app))
    return tuple(re.search(r"^" + key + r"=(\S+)$", details, re.M)[1] for key in ("Identifier", "TeamIdentifier"))


def registered():
    return [path for _, path in registered_versions()]


def registered_versions():
    result = output("/usr/bin/pluginkit", "-m", "-A", "-D", "-v", "-i", EXTENSION_ID)
    records = []
    for line in result.splitlines():
        fields = line.split("\t")
        match = re.search(re.escape(EXTENSION_ID) + r"\(([^)]+)\)", fields[0])
        if match and len(fields) > 1:
            records.append((match[1], fields[-1]))
    return records


def unregister(app):
    addon = str(app / ADDON)
    if addon in registered():
        run("/usr/bin/pluginkit", "-r", addon)


def version(value):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError("Expected a three-part version")
    return tuple(map(int, value.split(".")))


def latest_release():
    request = Request(RELEASE, headers={"Accept": "application/vnd.github+json", "User-Agent": "MARGIN-Safari-Updater"})
    with urlopen(request, timeout=20) as response:
        if response.geturl() != RELEASE:
            raise ValueError("Unexpected release API URL")
        release = json.load(response)
    tag = release["tag_name"]
    if release["draft"] or release["prerelease"] or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("Expected a stable MARGIN release")
    if release["html_url"] != SOURCE.removesuffix(".git") + "/releases/tag/" + tag:
        raise ValueError("Unexpected release page")
    return tag


def prepare_project(project, dist, config):
    extension = project / "MARGIN Extension"
    resources = extension / "Resources"
    shutil.copytree(dist, resources, dirs_exist_ok=True)
    manifest_path = resources / "manifest.json"
    manifest = read_json(manifest_path)
    manifest["permissions"] = list(dict.fromkeys([*manifest["permissions"], "nativeMessaging"]))
    content_script = next(s for s in manifest["content_scripts"] if "content.js" in s.get("js", []))
    content_script["js"].append("safari-update-visit.js")
    write_json(manifest_path, manifest)
    shutil.copyfile(HERE / "page.js", resources / "safari-update-visit.js")
    shutil.copyfile(HERE / "popup.js", resources / "safari-update-popup.js")
    popup = resources / "popup.html"
    html = popup.read_text()
    marker = '<script src="popup.js"></script>'
    if html.count(marker) != 1:
        raise ValueError("Could not locate Safari popup entry point")
    popup.write_text(html.replace(marker, marker + '\n  <script src="safari-update-popup.js"></script>'))
    with (resources / "background.js").open("ab") as background:
        background.write(b"\n")
        background.write((HERE / "background.js").read_bytes())
    shutil.copyfile(HERE / "SafariWebExtensionHandler.swift", extension / "SafariWebExtensionHandler.swift")

    info_path = extension / "Info.plist"
    info = plistlib.loads(info_path.read_bytes())
    info.update(MarginUpdatePort=config["port"], MarginUpdateToken=config["token"])
    info.setdefault("NSAppTransportSecurity", {})["NSAllowsLocalNetworking"] = True
    info_path.write_bytes(plistlib.dumps(info))

    project_file = project / PROJECT
    text = project_file.read_text()
    group = re.compile(r'("path": "<PROJECT>/MARGIN Extension",\s+"name": "Resources",\s+"children": \[)(.*?)(\n          \],)', re.S)
    entries = "".join(
        '\n            { "path": ' + json.dumps("Resources/" + path.name)
        + ', "target-membership": [ "MARGIN Extension/resources" ] },'
        for path in sorted(resources.iterdir()) if not path.name.startswith(".")
    )
    text, count = group.subn(lambda m: m[1] + entries + m[3], text)
    if count != 1:
        raise ValueError("Could not locate Safari extension resources in Xcode project")
    setting = '        "INFOPLIST_FILE": "MARGIN Extension/Info.plist",'
    if setting not in text:
        raise ValueError("Could not locate Safari native signing settings")
    text = text.replace(setting, '        "ENABLE_OUTGOING_NETWORK_CONNECTIONS": "YES",\n' + setting)
    project_file.write_text(text)
    return resources


def build_app(dist, target, config, destination=PENDING_APP):
    old_id = identity(APP)
    old_addon_id = identity(APP / ADDON)
    with tempfile.TemporaryDirectory(prefix="build-", dir=STATE) as temp:
        root = Path(temp)
        project = root / "MARGIN"
        shutil.copytree(TEMPLATE, project, ignore=shutil.ignore_patterns("Resources", "xcuserdata"))
        # Preserve the host app's template resources as well as the extension payload.
        shutil.copytree(TEMPLATE / "MARGIN/Resources", project / "MARGIN/Resources")
        resources = prepare_project(project, dist, config)
        build_number = int(bundle_info(APP)["CFBundleVersion"]) + 1
        run("/usr/bin/codesign", "-d", "--extract-certificates=" + str(root / "cert-"), str(APP))
        certificate = output("/usr/bin/shasum", "-a", "1", str(root / "cert-0")).split()[0].upper()
        run("/usr/bin/xcodebuild", "-quiet", "-project", str(project / "MARGIN.xcodeproj"), "-scheme", "MARGIN",
            "-configuration", "Release", "-destination", "platform=macOS", "-derivedDataPath", str(root / "DerivedData"),
            "CODE_SIGN_STYLE=Manual", "CODE_SIGN_IDENTITY=" + certificate, "DEVELOPMENT_TEAM=" + old_id[1],
            "MARKETING_VERSION=" + target, "CURRENT_PROJECT_VERSION=" + str(build_number), "build")
        app = root / "DerivedData/Build/Products/Release/MARGIN.app"
        try:
            # Launch Services must be able to inspect the installed bundle. Keep the
            # updater's working directories private, with standard app permissions.
            run("/bin/chmod", "-R", "a+rX", str(app))
            if identity(app) != old_id or identity(app / ADDON) != old_addon_id:
                raise ValueError("Signed app identity changed")
            built = app / ADDON / "Contents/Resources"
            for item in resources.rglob("*"):
                if item.is_file() and (built / item.relative_to(resources)).read_bytes() != item.read_bytes():
                    raise ValueError("Packaged resource mismatch: " + item.name)
            if bundle_info(app)["CFBundleShortVersionString"] != target:
                raise ValueError("Host version does not match requested version")
        finally:
            unregister(app)
        destination.parent.mkdir(exist_ok=True)
        if destination.exists():
            swap_apps(app, destination)
        else:
            app.rename(destination)


def prepare_release(tag, config):
    with tempfile.TemporaryDirectory(prefix="release-", dir=STATE) as temp:
        checkout = Path(temp)
        run("/usr/bin/git", "init", "-q", cwd=checkout)
        run("/usr/bin/git", "fetch", "--depth=1", "--no-tags", SOURCE, "refs/tags/" + tag, cwd=checkout)
        run("/usr/bin/git", "checkout", "--detach", "FETCH_HEAD", cwd=checkout)
        if read_json(checkout / "public/manifest.json")["version"] != tag[1:]:
            raise ValueError("Release tag and manifest version disagree")
        patch = STATE / "ime.patch"
        if patch.exists() and patch.stat().st_size:
            already_fixed = subprocess.run(
                ["/usr/bin/git", "apply", "--reverse", "--check", str(patch)], cwd=checkout, capture_output=True
            ).returncode == 0
            if not already_fixed:
                try:
                    run("/usr/bin/git", "apply", str(patch), cwd=checkout)
                except subprocess.CalledProcessError:
                    raise RuntimeError(
                        f"Safari patch does not apply to {tag}; regenerate it with update.py activate"
                    ) from None
        run(config["npm"], "ci", "--ignore-scripts", "--no-audit", "--no-fund",
            "--registry=https://registry.npmjs.org/", "--replace-registry-host=always", cwd=checkout)
        run(config["npm"], "run", "build", cwd=checkout)
        run(config["npm"], "run", "test:unit", cwd=checkout)
        build_app(checkout / "dist", tag[1:], config)


def safari_open():
    return subprocess.run(["/usr/bin/pgrep", "-x", "Safari"], capture_output=True).returncode == 0


def wait_for_safari_exit():
    result = subprocess.run(["/usr/bin/pgrep", "-x", "Safari"], capture_output=True, text=True)
    if result.returncode != 0:
        return
    pid = int(result.stdout.splitlines()[0])
    with closing(select.kqueue()) as queue:
        event = select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                              fflags=select.KQ_NOTE_EXIT)
        try:
            queue.control([event], 1, 30)
        except ProcessLookupError:
            pass  # Safari quit between pgrep and registering the event.
        except PermissionError:
            pass  # Fall back to the worker's scheduled process check.


def swap_apps(first, second):
    # macOS RENAME_SWAP keeps the installed path valid even if the process stops mid-update.
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(os.fsencode(first), os.fsencode(second), 0x00000002):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def build_version(app):
    info = bundle_info(app)
    return version(info["CFBundleShortVersionString"]), int(info["CFBundleVersion"])


def register_current(retired):
    installed_version = bundle_info(APP / ADDON)["CFBundleShortVersionString"]
    expected = [(installed_version, str(APP / ADDON))]
    run(LSREGISTER, "-f", str(APP))
    # PlugInKit can briefly report the moved bundle or return its previous scan.
    for _ in range(20):
        for path in retired:
            unregister(path)
        run("/usr/bin/pluginkit", "-a", str(APP / ADDON))
        if registered_versions() == expected:
            return
        sleep(0.25)
    raise ValueError(f"Expected {expected!r}; PlugInKit returned {registered_versions()!r}")


def deploy(*, allow_open=False):
    if not PENDING_APP.exists() or (not allow_open and safari_open()):
        return
    run("/bin/chmod", "-R", "a+rX", str(PENDING_APP))
    if identity(PENDING_APP) != identity(APP) or identity(PENDING_APP / ADDON) != identity(APP / ADDON):
        raise ValueError("Pending update has a different signing identity")
    previous = STATE / "MARGIN.previous"
    known = {str(path / ADDON) for path in (APP, PENDING_APP, previous)}
    if not set(registered()) <= known:
        raise ValueError("Found a different installed MARGIN copy")
    if not allow_open and safari_open():
        return
    if previous.exists():
        unregister(previous)
        shutil.rmtree(previous)
    updated = build_version(PENDING_APP) > build_version(APP)
    if updated:
        swap_apps(APP, PENDING_APP)
    # Hide the retired app before rescanning so Launch Services cannot discover a second .app.
    try:
        unregister(PENDING_APP)
        PENDING_APP.rename(previous)
        register_current((PENDING_APP, previous))
    except BaseException:
        if previous.exists() and not PENDING_APP.exists():
            previous.rename(PENDING_APP)
        if updated:
            swap_apps(APP, PENDING_APP)
            register_current((PENDING_APP, previous))
        raise
    print("Installed MARGIN " + bundle_info(APP)["CFBundleShortVersionString"], flush=True)


def check_due(last, now, minutes=CHECK_INTERVAL // 60):
    checked_at = last.get("checked_at")
    interval = minutes * 60 if last.get("state") == "checked" else RETRY_INTERVAL
    return not isinstance(checked_at, (int, float)) or now < checked_at or now - checked_at >= interval


def service(config):
    wake = Event()
    wake.set()
    stamp = STATE / "last-check.json"
    preferences = STATE / "preferences.json"

    def interval():
        value = read_json(preferences).get("minutes") if preferences.exists() else None
        return value if value in CHECK_INTERVALS else CHECK_INTERVAL // 60

    class VisitHandler(BaseHTTPRequestHandler):
        def authorized(self, path):
            return self.path == path and secrets.compare_digest(
                self.headers.get("Authorization", "").encode(), ("Bearer " + config["token"]).encode()
            )

        def do_POST(self):
            setting = re.fullmatch(r"/interval/([0-9]{1,4})", self.path)
            if setting and self.authorized(self.path):
                minutes = int(setting[1])
                if minutes not in CHECK_INTERVALS:
                    self.send_error(400)
                    return
                write_json(preferences, {"minutes": minutes})
                wake.set()
                self.do_GET_status()
                return
            if not self.authorized("/visit"):
                self.send_error(403)
                return
            wake.set()
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            if not self.authorized("/status"):
                self.send_error(403)
                return
            self.do_GET_status()

        def do_GET_status(self):
            last = read_json(stamp) if stamp.exists() else {}
            state = last.get("state")
            body = json.dumps({"ok": True, "state": state, "pending": PENDING_APP.exists(),
                               "minutes": interval(), "intervals": CHECK_INTERVALS}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    def worker():
        while True:
            wake.wait(timeout=1 if PENDING_APP.exists() else 30)
            wake.clear()
            try:
                deploy()
                last = read_json(stamp) if stamp.exists() else {}
                if check_due(last, time(), interval()):
                    write_json(stamp, {"checked_at": time(), "state": "checking"})
                    try:
                        tag = latest_release()
                        print("Checked upstream: " + tag, flush=True)
                        current = build_version(APP)[0]
                        if PENDING_APP.exists():
                            current = max(current, build_version(PENDING_APP)[0])
                        if version(tag[1:]) > current:
                            write_json(stamp, {"checked_at": time(), "state": "building"})
                            prepare_release(tag, config)
                        write_json(stamp, {"checked_at": time(), "state": "checked"})
                    except Exception:
                        write_json(stamp, {"checked_at": time(), "state": "error"})
                        raise
                if PENDING_APP.exists():
                    wait_for_safari_exit()
                    deploy()
            except Exception as error:
                print(f"Update stopped: {error}", flush=True)

    with HTTPServer(("127.0.0.1", config["port"]), VisitHandler) as server:
        Thread(target=worker, daemon=True).start()
        print("MARGIN updater is listening for Safari visits.", flush=True)
        server.serve_forever()


def patch_base():
    """Upstream release HEAD is based on; the Safari patch is the delta on top of it.

    Using a release tag instead of the local main branch keeps the patch small and
    independent of how far main has been fetched.
    """
    try:
        return output("/usr/bin/git", "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", "HEAD", cwd=ROOT)
    except subprocess.CalledProcessError as error:
        raise ValueError("No release tag found for HEAD; tag the Safari base before installing the updater") from error


def install_agent(config):
    base = patch_base()
    patch = output("/usr/bin/git", "diff", "--binary", base, "HEAD", "--", *PATCH_PATHS, cwd=ROOT)
    if patch:
        print(f"Safari patch: {base}..HEAD", flush=True)
    else:
        print(f"No Safari-specific changes since {base}.", flush=True)
    (STATE / "ime.patch").write_text(patch + ("\n" if patch else ""))

    runtime = STATE / "runtime"
    runtime.mkdir(exist_ok=True)
    for name in ("update.py", "page.js", "background.js", "popup.js", "SafariWebExtensionHandler.swift"):
        shutil.copyfile(HERE / name, runtime / name)

    agents = Path.home() / "Library/LaunchAgents"
    agents.mkdir(exist_ok=True)
    plist = agents / (LABEL + ".plist")
    plist.write_bytes(plistlib.dumps({
        "Label": LABEL, "ProgramArguments": [config["python"], str(runtime / "update.py"), "serve"],
        "KeepAlive": True, "RunAtLoad": True, "ThrottleInterval": 30,
        "EnvironmentVariables": {"PATH": str(Path(config["npm"]).parent) + ":/usr/bin:/bin:/usr/sbin:/sbin",
                                 "MARGIN_UPDATER_ROOT": str(ROOT), "GIT_TERMINAL_PROMPT": "0"},
        "StandardOutPath": str(STATE / "update.log"), "StandardErrorPath": str(STATE / "update.log"),
    }))
    scope = f"gui/{os.getuid()}"
    existing = subprocess.run(["/bin/launchctl", "print", scope + "/" + LABEL], capture_output=True)
    if existing.returncode == 0:
        run("/bin/launchctl", "bootout", scope + "/" + LABEL)
    run("/usr/bin/plutil", "-lint", str(plist))
    run("/bin/launchctl", "bootstrap", scope, str(plist))


def install(config):
    source = ROOT / "dist"
    if read_json(source / "manifest.json")["version"] != bundle_info(APP)["CFBundleShortVersionString"]:
        raise ValueError("Build the currently installed MARGIN version before adding the updater")
    if PENDING_APP.exists():
        raise ValueError("An update is already staged")
    build_app(source, read_json(source / "manifest.json")["version"], config)
    install_agent(config)


def stage_verified_dist(config, dist):
    target = read_json(dist / "manifest.json")["version"]
    if version(target) < build_version(APP)[0]:
        raise ValueError("Cannot stage an older release")
    with tempfile.TemporaryDirectory(prefix="candidate-", dir=STATE) as temp:
        candidate = Path(temp) / "MARGIN.app"
        build_app(dist, target, config, destination=candidate)
        service_id = f"gui/{os.getuid()}/{LABEL}"
        run("/bin/launchctl", "bootout", service_id)
        try:
            if PENDING_APP.exists():
                swap_apps(PENDING_APP, candidate)
            else:
                PENDING.mkdir(exist_ok=True)
                candidate.rename(PENDING_APP)
        finally:
            install_agent(config)
    print("Staged MARGIN " + target + " with Safari automatic update status.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "activate", "serve", "stage", "deploy-now"])
    parser.add_argument("--dist", type=Path)
    args = parser.parse_args()
    action = args.action
    if action == "stage" and args.dist is None:
        parser.error("stage requires --dist")
    os.umask(0o077)
    STATE.mkdir(exist_ok=True)
    path = STATE / "config.json"
    if action == "install":
        if not path.exists():
            with HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as reserved:
                port = reserved.server_port
            npm = shutil.which("npm")
            if npm is None:
                raise ValueError("npm is required")
            write_json(path, {"port": port, "token": secrets.token_urlsafe(32), "npm": npm,
                              "python": os.path.realpath(os.sys.executable)})
        install(read_json(path))
    elif action == "activate":
        install_agent(read_json(path))
    elif action == "stage":
        stage_verified_dist(read_json(path), args.dist.resolve())
    elif action == "deploy-now":
        deploy(allow_open=True)
    else:
        service(read_json(path))


if __name__ == "__main__":
    main()
